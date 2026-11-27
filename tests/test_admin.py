import argparse
import json
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from vpslease.admin import HEADER, PREFIX, Handler, private_address
from vpslease.common import utc, stamp
from vpslease.db import transaction
from vpslease.service import Service
from vpslease.simulator import Simulator
from vpslease.traffic import GIB, billing_month
from vpslease.worker import Worker


class AdminTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        path = root / "config.json"
        cfg = json.loads(Path("examples/simulator.json").read_text())
        cfg["projects"]["lab"]["token_env"] = "SYNTHETIC_API_CREDENTIAL"
        cfg["templates"]["ubuntu-ci-v1"]["startup_script"] = "SYNTHETIC_STARTUP_DATA"
        cfg["templates"]["ubuntu-ci-v1"]["image_transfer"] = {
            "size_bytes": 512 * 1024**2,
            "usd_per_gib": "0.20",
            "source": "Artifact delivery fixture",
            "observed_at": stamp(utc()),
        }
        path.write_text(json.dumps(cfg))
        self.service = Service(root / "leases.sqlite", cfg, Simulator(root / "simulator.sqlite"))
        self.group = str(uuid4())
        self.lease = str(uuid4())
        plan_request = json.loads(Path("examples/plan.json").read_text())
        plan_request.update(duration_hours=3.5, egress_gib=2)
        plan = self.service.plan("lab", plan_request)
        self.candidate = plan["candidates"][0]
        order = self.candidate["request"].copy()
        order["comment"] = "Проверка <receiver> для сборки 42"
        self.service.put("lab", self.group, {
            "mode": "all_or_cleanup", "members": [{"lease_id": self.lease, "request": order}],
        }, True)
        for _ in range(9):
            Worker(self.service).tick()
        self.service.delete("lab", self.group, True)
        with transaction(self.service.path) as db:
            db.execute("UPDATE leases SET error=? WHERE id=?", (
                '{"code":"forbidden","message":"PRIVATE_PROVIDER_ERROR","retryable":true}', self.lease,
            ))
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.proxy_token = b"admin-proxy-fixture"
        server.config_path, server.state_path = path, root
        self.server = server
        self.config_path = path
        self.port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def request(self, path, method="GET", headers=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=2)
        try:
            conn.putrequest(method, path)
            for name, value in (headers if headers is not None else [(HEADER, "admin-proxy-fixture")]):
                conn.putheader(name, value)
            conn.endheaders()
            response = conn.getresponse()
            return response.status, dict(response.headers), response.read()
        finally:
            conn.close()

    def test_authentication_and_read_only_scope(self):
        for path in (PREFIX, PREFIX + "assets/admin.css", PREFIX + "api/overview"):
            self.assertEqual(self.request(path, headers=[])[0], 403)
            self.assertEqual(self.request(path, headers=[("Authorization", "Bearer admin-proxy-fixture")])[0], 403)
            self.assertEqual(self.request(path, headers=[(HEADER, "admin-proxy-fixture")] * 2)[0], 403)
        self.assertEqual(self.request(PREFIX + "api/overview", "DELETE")[0], 405)
        self.assertEqual(self.request(PREFIX, "HEAD")[2], b"")
        self.assertEqual(self.request(PREFIX + "api/overview?project=unknown")[0], 400)
        self.assertEqual(self.request(PREFIX + "api/overview?leases=0")[0], 400)
        self.assertEqual(self.request(PREFIX + "unrelated")[0], 404)
        self.assertIn(b"/lease-admin/assets/admin.js", self.request(PREFIX)[2])
        self.assertEqual(self.request(PREFIX + "assets/admin.js")[0], 200)

    def test_traffic_statistics_are_scoped_and_keep_unavailable_usage_unknown(self):
        config = json.loads(self.config_path.read_text())
        config.update(provider="gce", verified_options=[])
        self.config_path.write_text(json.dumps(config))
        root = self.config_path.parent / "traffic"
        root.mkdir()
        now = utc()
        snapshot = root / (billing_month(now) + ".json")
        snapshot.write_text(json.dumps(dict(measured_through=stamp(now), leases=[
            dict(owner="lab", lease_id=self.lease, ingress_bytes=400 * GIB, egress_bytes=210 * GIB,
                 estimated_usd="0.850000", upper_estimate_usd="17.850", errors={}),
            dict(owner="spotbridge2", lease_id="other", ingress_bytes=None, egress_bytes=None,
                 estimated_usd=None, errors={"egress": "monitoring-403"}),
        ])))
        response, _, data = self.request(PREFIX + "api/overview?project=lab")
        self.assertEqual(response, 200)
        view = json.loads(data)
        self.assertEqual(view["traffic"]["ingress_bytes"], 400 * GIB)
        self.assertEqual(view["traffic"]["estimated_usd"], "0.850000")
        self.assertEqual(view["traffic"]["upper_estimate_usd"], "17.850000")
        self.assertEqual(view["lease_page"]["items"][0]["traffic"]["egress_bytes"], 210 * GIB)
        self.assertEqual(view["lease_page"]["items"][0]["traffic"]["upper_estimate_usd"], "17.850")
        overall = json.loads(self.request(PREFIX + "api/overview")[2])["traffic"]
        self.assertTrue(overall["access_denied"])
        self.assertIsNone(overall["estimated_usd"])
        self.assertIsNone(overall["upper_estimate_usd"])
        self.assertEqual(overall["measured_egress"], 1)

    def test_separate_test_ledgers_show_current_leases_in_the_admin(self):
        root = self.config_path.parent
        test_state = root / "trial-standard"
        test_state.mkdir()
        config = json.loads(self.config_path.read_text())
        provider = Simulator(test_state / "simulator.sqlite")
        service = Service(test_state / "leases.sqlite", config, provider)
        request = {k: v for k, v in self.candidate["request"].items() if k != "plan_id"}
        test_id = str(uuid4())
        service.put("lab", test_id, {**request, "comment": "Тестовая аренда"})
        for _ in range(9):
            Worker(service).tick()

        damaged = root / "trial-damaged"
        damaged.mkdir()
        (damaged / "leases.sqlite").write_text("not an SQLite ledger")
        self.server.test_ledgers = [str(root / "trial-*" / "leases.sqlite"), str(root / "leases.sqlite")]

        status, _, body = self.request(PREFIX + "api/overview?project=lab")
        self.assertEqual(status, 200)
        response = json.loads(body)
        self.assertEqual(response["totals"]["leases"], 1)
        self.assertEqual(response["lease_page"]["items"][0]["id"], self.lease)
        self.assertEqual(response["test_ledgers_unavailable"], 1)
        test_row, = response["test_leases"]
        self.assertEqual((test_row["id"], test_row["phase"], test_row["journal"]),
                         (test_id, "resource_ready", "trial-standard"))
        self.assertEqual(test_row["comment"], "Тестовая аренда")
        self.assertEqual(json.loads(self.request(PREFIX + "api/overview?project=spotbridge2")[2])["test_leases"], [])

    def test_month_filters_history_traffic_and_estimate_at_billing_boundary(self):
        history_id = str(uuid4())
        config = json.loads(self.config_path.read_text())
        config.update(provider="gce", verified_options=[])
        self.config_path.write_text(json.dumps(config))
        created = "2026-11-01T06:00:00.000000Z"
        ready = "2026-11-01T06:30:00.000000Z"
        released = "2026-11-01T07:30:00.000000Z"
        with transaction(self.service.path) as db:
            db.execute("INSERT INTO leases(owner,id,phase,updated,request,hourly) VALUES(?,?,?,?,?,?)",
                       ("lab", history_id, "requested", created, '{"comment":"Оплата по месяцам"}', "0.01"))
            db.execute("UPDATE leases SET phase='resource_ready', vm_id='42', updated=?,revision=2 WHERE id=?",
                       (ready, history_id))
            db.execute("UPDATE leases SET phase='deleted',updated=?,revision=3 WHERE id=?", (released, history_id))
        traffic = self.config_path.parent / "traffic"
        traffic.mkdir()
        (traffic / "2026-10.json").write_text(json.dumps(dict(measured_through=created, leases=[
            dict(owner="lab", lease_id=history_id, ingress_bytes=17, egress_bytes=29, estimated_usd=None, errors={}),
        ])))
        with patch("vpslease.admin.utc", return_value=datetime(2026, 11, 2, 12, tzinfo=timezone.utc)):
            status, _, body = self.request(PREFIX + "api/overview?project=lab&month=2026-10")
            self.assertEqual(status, 200)
            october = json.loads(body)
            november = json.loads(self.request(PREFIX + "api/overview?project=lab&month=2026-11")[2])
            current = json.loads(self.request(PREFIX + "api/overview?project=lab&month=2026-10&view=current")[2])
            october_history = json.loads(self.request(PREFIX + "api/overview?project=lab&month=2026-10&view=history")[2])
            november_history = json.loads(self.request(PREFIX + "api/overview?project=lab&month=2026-11&view=history")[2])
            self.assertEqual(self.request(PREFIX + "api/overview?month=2026-12")[0], 400)
            self.assertEqual(self.request(PREFIX + "api/overview?view=unknown")[0], 400)
        self.assertEqual(october["period"]["activity"]["totals"], dict(requested=1, deleted=0))
        self.assertEqual(november["period"]["activity"]["totals"], dict(requested=0, deleted=1))
        self.assertEqual(october["period"]["resources"]["usd"], "0.005000")
        self.assertEqual(november["period"]["resources"]["usd"], "0.005000")
        self.assertEqual(october["totals"], november["totals"])
        self.assertEqual([lease["id"] for lease in october["lease_page"]["items"]], [history_id])
        self.assertEqual(october["lease_page"]["items"][0]["traffic"]["egress_bytes"], 29)
        self.assertEqual(november["traffic"], {"month": "2026-11"})
        self.assertEqual([lease["id"] for lease in current["lease_page"]["items"]], [self.lease])
        self.assertEqual(october_history["lease_page"]["total"], 0)
        self.assertEqual([lease["id"] for lease in november_history["lease_page"]["items"]], [history_id])

    def test_group_enters_history_only_after_its_last_member_is_released(self):
        first_id, second_id = str(uuid4()), str(uuid4())
        first_release = "2026-11-01T06:59:59.000000Z"
        last_release = "2026-11-01T07:00:00.000000Z"
        with transaction(self.service.path) as db:
            db.execute("INSERT INTO leases(owner,id,gid,phase,updated,request) VALUES(?,?,?,?,?,?)",
                       ("lab", first_id, self.group, "deleted", first_release, "{}"))
            db.execute("INSERT INTO leases(owner,id,phase,updated) VALUES(?,?,?,?)",
                       ("lab", second_id, "deleted", last_release))
        with patch("vpslease.admin.utc", return_value=datetime(2026, 11, 2, 12, tzinfo=timezone.utc)):
            def view(query):
                status, _, body = self.request(PREFIX + "api/overview?project=lab&" + query)
                self.assertEqual(status, 200)
                return json.loads(body)

            self.assertEqual(view("view=current")["group_page"]["total"], 1)
            self.assertEqual(view("view=history&month=2026-10")["group_page"]["total"], 0)
            with transaction(self.service.path) as db:
                db.execute("UPDATE leases SET phase='deleted',updated=?,revision=revision+1 WHERE id=?",
                           (last_release, self.lease))
            self.assertEqual(view("view=current")["group_page"]["total"], 0)
            self.assertEqual(view("view=history&month=2026-10")["group_page"]["total"], 0)
            archive = view("view=history&month=2026-11")
            self.assertEqual([lease["id"] for lease in archive["lease_page"]["items"]], [self.lease])
            self.assertEqual(archive["group_page"]["items"][0]["completed_at"], last_release)

    def test_deployed_projection_pagination_and_secrets(self):
        status, headers, data = self.request(PREFIX + "api/overview?project=lab")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        snapshot = json.loads(data)
        self.assertEqual(snapshot["totals"], {"leases": 1, "reserved": 1, "cleanup": 1, "groups": 1})
        self.assertEqual(snapshot["provider"]["ledger"], "simulator")
        lease = snapshot["lease_page"]["items"][0]
        self.assertEqual(lease["id"], self.lease)
        self.assertEqual(lease["comment"], "Проверка <receiver> для сборки 42")
        self.assertEqual(lease["phase"], "deleting")
        self.assertEqual(lease["error_code"], "forbidden")
        self.assertEqual(lease["group_id"], self.group)
        self.assertIsNotNone(lease["expires_at"])
        self.assertEqual(len(lease["operations"]), 3)
        self.assertEqual(lease["image"], self.service.config["templates"]["ubuntu-ci-v1"]["image"])
        self.assertNotIn("image_transfer", lease["estimate"])
        self.assertEqual(lease["archive_bytes"], 512 * 1024**2)
        self.assertEqual([row["item"] for row in lease["estimate"]["hourly"]],
                         ["compute", "compute", "disk", "ipv4", "ipv6"])
        period = lease["estimate"]["period"]
        self.assertEqual(period["duration_hours"], 3.5)
        self.assertEqual(period["egress_gib"], 2)
        self.assertEqual(period["charges"][-1]["amount"], "0.16")
        self.assertEqual(period["total_usd"], self.candidate["per_node_total"])
        group = snapshot["group_page"]["items"][0]
        self.assertEqual(group["members_by_phase"], {"deleting": 1})
        self.assertEqual(group["period"], {"duration_hours": 3.5, "total_usd": self.candidate["group_total"]})
        self.assertTrue(all(item["project"] == "lab" for item in snapshot["options"]))
        self.assertTrue(snapshot["options"])
        self.assertEqual({item["os_label"] for item in snapshot["options"]}, {"Debian 13", "Ubuntu 24.04 LTS"})
        for option in snapshot["options"]:
            self.assertNotIn("traffic", {charge["item"] for charge in option["charges"]})
            expected = "0.08" if option["network"]["tier"] == "standard" else "0.12"
            self.assertEqual(option["egress"]["amount"], expected)
        for secret in (b"PRIVATE_PROVIDER_ERROR", b"SYNTHETIC_STARTUP_DATA", b"SYNTHETIC_API_CREDENTIAL", b"admin-proxy-fixture"):
            self.assertNotIn(secret, data)
        self.assertEqual(json.loads(self.request(PREFIX + "api/overview?leases=2")[2])["lease_page"]["items"], [])
        self.assertEqual(json.loads(self.request(PREFIX + "api/overview?project=spotbridge2")[2])["totals"]["leases"], 0)

        with transaction(self.service.path) as db:
            db.execute("DELETE FROM plans")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM plan_usage").fetchone()[0], 0)
        for _ in range(9):
            Worker(self.service).tick()
        history = json.loads(self.request(PREFIX + "api/overview?project=lab")[2])
        self.assertEqual(history["lease_page"]["items"][0]["phase"], "deleted")
        self.assertEqual(history["lease_page"]["items"][0]["estimate"]["period"], period)
        self.assertEqual(history["group_page"]["items"][0]["period"], group["period"])

    def test_retired_project_history_and_existing_lease_without_cost_snapshot(self):
        config = json.loads(self.config_path.read_text())
        del config["projects"]["lab"]
        self.config_path.write_text(json.dumps(config))
        with transaction(self.service.path) as db:
            db.execute("UPDATE leases SET spec=json_remove(spec,'$.estimate') WHERE id=?", (self.lease,))
        status, _, data = self.request(PREFIX + "api/overview?project=lab")
        self.assertEqual(status, 200)
        snapshot = json.loads(data)
        self.assertIn("lab", snapshot["projects_available"])
        self.assertEqual(snapshot["projects"], [])
        self.assertEqual(snapshot["totals"]["reserved"], 1)
        self.assertEqual(snapshot["lease_page"]["items"][0]["estimate"], {})
        self.assertNotIn("period", snapshot["group_page"]["items"][0])

    def test_existing_lease_keeps_its_saved_archive_estimate(self):
        archive = dict(basis="Image/artifact transfer once per VM, 536870912 bytes",
                       source="Historical fixture", amount="0.10")
        with transaction(self.service.path) as db:
            db.execute("UPDATE leases SET spec=json_set(json_remove(spec,'$.archive_bytes'),"
                       "'$.estimate.image_transfer',json(?)) WHERE id=?", (json.dumps(archive), self.lease))
        status, _, data = self.request(PREFIX + "api/overview?project=lab")
        self.assertEqual(status, 200)
        lease = json.loads(data)["lease_page"]["items"][0]
        self.assertIsNone(lease["archive_bytes"])
        self.assertEqual(lease["estimate"]["image_transfer"], archive)

    def test_mixed_group_cost_sums_chosen_members_and_preserves_unknown_traffic(self):
        request = json.loads(Path("examples/plan.json").read_text())
        request.update(count=2, egress_gib=0)
        for known in (True, False):
            with self.subTest(known_egress=known):
                if not known:
                    del request["egress_gib"]
                plan = self.service.plan("lab", request)
                chosen = [next(c for c in plan["candidates"] if c["request"]["market"] == market)
                          for market in ("spot", "standard")]
                group_id = str(uuid4())
                self.service.put("lab", group_id, {
                    "mode": "partial", "members": [
                        {"lease_id": str(uuid4()), "request": candidate["request"]} for candidate in chosen
                    ],
                }, True)
                status, _, data = self.request(PREFIX + "api/overview?project=lab")
                self.assertEqual(status, 200)
                groups = json.loads(data)["group_page"]["items"]
                group = next(group for group in groups if group["id"] == group_id)
                self.assertEqual(group["period"]["duration_hours"], request["duration_hours"])
                total = group["period"]["total_usd"]
                if known:
                    self.assertEqual(Decimal(total), sum(Decimal(c["per_node_total"]) for c in chosen))
                else:
                    self.assertIsNone(total)

    def test_private_bindings(self):
        for address in ("127.0.0.1", "10.215.62.2", "192.168.1.1", "172.31.1.1"):
            self.assertEqual(private_address(address), address)
        for address in ("0.0.0.0", "8.8.8.8", "localhost", "172.32.0.1"):
            with self.assertRaises(argparse.ArgumentTypeError):
                private_address(address)
