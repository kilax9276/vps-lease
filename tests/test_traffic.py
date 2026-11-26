import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from vpslease.common import stamp
from vpslease.db import DDL, initialize, transaction
from vpslease.traffic import GIB, billing_month, collect, price_traffic, read_archived_samples


TIERS = [{"start_gib": str(start), "usd_per_gib": rate} for start, rate in (
    (0, "0"), (200, "0.085"), (10240, "0.065"), (153600, "0.045"),
)]


class TrafficTests(unittest.TestCase):
    def test_tiers_and_pacific_month_boundary(self):
        self.assertEqual(str(price_traffic(199 * GIB, TIERS)), "0.000")
        self.assertEqual(str(price_traffic(250 * GIB, TIERS)), "4.250")
        self.assertEqual(str(price_traffic(10241 * GIB, TIERS)), "853.465")
        self.assertEqual(billing_month(datetime(2026, 12, 1, 7, 59, tzinfo=timezone.utc)), "2026-11")
        self.assertEqual(billing_month(datetime(2026, 12, 1, 8, tzinfo=timezone.utc)), "2026-12")

    def test_collector_counts_both_directions_and_shares_quota_across_projects(self):
        now = datetime(2026, 11, 26, 16, tzinfo=timezone.utc)
        zone = "europe-west3-a"
        region = "europe-west3"
        geo = dict(country="DE", region=region, zone=zone)
        network = dict(family="ipv4", tier="standard")
        option = dict(geo=geo, market="spot", machine_type="e2-micro", template_id="fixture", network=network)
        config = dict(
            traffic_billing_pools={"the-account": {"complete": True, "projects": ["one", "two"]}},
            price_max_age_seconds=86400,
            tariffs=[dict(option=option, rates={"egress": dict(tiers=TIERS, usd_per_unit="0.085", observed_at=stamp(now))})],
        )
        seen, reject = [], []

        def transport(method, path, query, body, api):
            self.assertEqual((method, body, api), ("GET", None, "monitoring"))
            self.assertEqual(query["interval.startTime"], "2026-11-01T07:00:00.000000Z")
            project = path.split("/")[1]
            instance, sent = ("1", 150) if 'instance_id = "1"' in query["filter"] else ("2", 100)
            owner = "one" if instance == "1" else "two"
            field = "egress" if "/egress_bytes_count" in query["filter"] else "ingress"
            self.assertIn(f'resource.labels.instance_id = "{instance}"', query["filter"])
            self.assertIn('metric.labels.remote_location_type = "EXTERNAL"', query["filter"])
            seen.append((owner, field))
            if (owner, field) in reject:
                return 403, {}
            series = dict(
                resource={"labels": dict(project_id=project, zone=zone, instance_id=instance)},
                metric={"type": f"networking.googleapis.com/vm_flow/{field}_bytes_count",
                        "labels": {"remote_location_type": "EXTERNAL"}},
                points=[dict(value=dict(int64Value=str((sent if field == "egress" else 400) * GIB)),
                             interval=dict(endTime="2026-11-26T15:00:00Z"))],
            )
            # A point repeated across pages contributes once.
            return 200, dict(timeSeries=[series], **({} if "pageToken" in query else {"nextPageToken": "next"}))

        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "leases.sqlite"
            initialize(ledger, DDL)
            with transaction(ledger) as db:
                for owner, instance, phase in (("one", "1", "resource_ready"), ("two", "2", "deleted")):
                    spec = dict(project=owner, zone=zone, region=region, network=network, market="spot", machine="e2-micro")
                    db.execute("INSERT INTO leases(owner,id,phase,updated,vm_id,spec,request) VALUES(?,?,?,?,?,?,?)",
                               (owner, instance, phase, stamp(now.replace(hour=14)), instance,
                                json.dumps(spec), json.dumps(option)))
                    if phase == "deleted":
                        db.execute("UPDATE leases SET updated=?,revision=revision+1 WHERE owner=? AND id=?",
                                   (stamp(now), owner, instance))
            report = collect(config, ledger, transport, now)
            self.assertEqual(collect(config, ledger, transport, now, "2026-10")["leases"], [])
            rows = {row["owner"]: row for row in report["leases"]}
            self.assertEqual(len(seen), 8)
            self.assertEqual(rows["one"]["ingress_bytes"], 400 * GIB)
            self.assertEqual(rows["one"]["egress_bytes"], 150 * GIB)
            self.assertEqual(rows["one"]["estimated_usd"], "2.550000")
            self.assertEqual(rows["two"]["estimated_usd"], "1.700000")

            with transaction(ledger) as db:
                db.execute("UPDATE leases SET spec=json_set(spec,'$.project','one') WHERE owner='two'")
            rows = {row["owner"]: row for row in collect(config, ledger, transport, now)["leases"]}
            self.assertEqual(rows["one"]["estimated_usd"], "2.550000")
            self.assertEqual(rows["two"]["estimated_usd"], "1.700000")
            config["traffic_billing_pools"]["the-account"]["complete"] = False
            rate = config["tariffs"][0]["rates"]["egress"]
            del rate["tiers"]
            rows = {row["owner"]: row for row in collect(config, ledger, transport, now)["leases"]}
            self.assertIsNone(rows["one"]["estimated_usd"])
            self.assertEqual(rows["two"]["egress_bytes"], 100 * GIB)
            self.assertEqual(Decimal(rows["one"]["upper_estimate_usd"]), Decimal("12.75"))
            self.assertEqual(Decimal(rows["two"]["upper_estimate_usd"]), Decimal("8.50"))
            rate["tiers"] = TIERS
            config["traffic_billing_pools"]["the-account"]["complete"] = True

            with transaction(ledger) as db:
                db.execute("UPDATE leases SET request=json_set(request,'$.template_id','no-tariff') WHERE owner='two'")
            rows = {row["owner"]: row for row in collect(config, ledger, transport, now)["leases"]}
            self.assertIsNone(rows["one"]["estimated_usd"])
            self.assertIsNone(rows["two"]["upper_estimate_usd"])
            with transaction(ledger) as db:
                db.execute("UPDATE leases SET request=json_set(request,'$.template_id','fixture') WHERE owner='two'")

            reject.append(("two", "egress"))
            rows = {row["owner"]: row for row in collect(config, ledger, transport, now)["leases"]}
            self.assertIsNone(rows["one"]["estimated_usd"])
            self.assertIsNone(rows["two"]["egress_bytes"])
            self.assertIsNone(rows["two"]["upper_estimate_usd"])
            self.assertEqual(rows["two"]["errors"]["egress"], "monitoring-403")

            reject.clear()
            path = Path(directory) / "2026-11.json"
            path.write_text(json.dumps(report))
            self.assertEqual(read_archived_samples(path, "2026-11"), {})
            settled = collect(config, ledger, transport, now + timedelta(minutes=5))
            path.write_text(json.dumps(settled))
            samples = read_archived_samples(path, "2026-11")
            self.assertEqual(set(samples), {("two", "2")})
            self.assertEqual(read_archived_samples(path, "2026-10"), {})
            seen.clear()
            updated = collect(config, ledger, transport, now + timedelta(minutes=20), archived_samples=samples)
            self.assertEqual(seen, [("one", "ingress"), ("one", "ingress"), ("one", "egress"), ("one", "egress")])
            self.assertEqual(updated["leases"], settled["leases"])
            expired = collect(config, ledger, transport, now + timedelta(days=1, minutes=20), archived_samples=samples)
            for row in expired["leases"]:
                self.assertIsNotNone(row["egress_bytes"])
                self.assertIsNone(row["estimated_usd"])
                self.assertIsNone(row["upper_estimate_usd"])

    def test_collector_skips_only_denied_project_for_current_run(self):
        now = datetime(2026, 11, 26, 16, tzinfo=timezone.utc)
        seen = []

        def transport(method, path, query, body, api):
            project = path.split("/")[1]
            seen.append(project)
            return (403 if project == "denied" else 200), {}

        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "leases.sqlite"
            initialize(ledger, DDL)
            with transaction(ledger) as db:
                for lease_id, project in (("1", "denied"), ("2", "denied"), ("3", "allowed")):
                    spec = dict(project=project, zone="europe-west3-a", network={"tier": "premium"})
                    db.execute("INSERT INTO leases(owner,id,phase,updated,vm_id,spec,request) VALUES(?,?,?,?,?,?,?)",
                               ("client", lease_id, "resource_ready", stamp(now.replace(hour=14)), lease_id,
                                json.dumps(spec), "{}"))
            for _ in range(2):
                seen.clear()
                rows = {row["lease_id"]: row for row in collect({}, ledger, transport, now)["leases"]}
                self.assertCountEqual(seen, ["denied", "allowed", "allowed"])
                for lease_id in ("1", "2"):
                    self.assertEqual(rows[lease_id]["errors"], dict(ingress="monitoring-403", egress="monitoring-403"))
                self.assertEqual(rows["3"]["errors"], {})
