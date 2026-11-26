"""Collect measured internet traffic for the leases recorded in a GCE ledger."""

import argparse
import json
import os
import re
import sqlite3
import tempfile
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from .common import instant, stamp, utc
from .gce import ComputeTransport
from .prices import with_tariffs
from .provider import ProviderError

GIB = 1024 ** 3
PACIFIC = ZoneInfo("America/Los_Angeles")


def billing_month(now, month=None):
    local = now.astimezone(PACIFIC)
    if month is None:
        return local.strftime("%Y-%m")
    if not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", month):
        raise ValueError("Use a billing month in YYYY-MM format")
    return month


def measured_bytes(transport, project, zone, instance, start, end, direction):
    metric_type = f"networking.googleapis.com/vm_flow/{direction}_bytes_count"
    query = {
        "filter": f'metric.type = "{metric_type}" AND resource.type = "gce_instance" '
        f'AND resource.labels.project_id = "{project}" AND resource.labels.zone = "{zone}" '
        f'AND resource.labels.instance_id = "{instance}" AND metric.labels.remote_location_type = "EXTERNAL"',
        "interval.startTime": stamp(start), "interval.endTime": stamp(end),
        "aggregation.alignmentPeriod": "3600s", "aggregation.perSeriesAligner": "ALIGN_SUM",
        "view": "FULL", "pageSize": 10000,
    }
    pages, points = set(), {}
    while True:
        status, response = transport("GET", f"projects/{project}/timeSeries", query.copy(), None, "monitoring")
        if status != 200:
            raise ProviderError(f"monitoring-{status}", "Cloud Monitoring internet traffic unavailable")
        if response.get("executionErrors"):
            raise ProviderError("monitoring-incomplete", "Cloud Monitoring returned only part of the interval")
        for series in response.get("timeSeries", ()):
            labels = series["resource"]["labels"]
            metric = series["metric"]
            if (
                (labels.get("project_id"), labels.get("zone"), labels.get("instance_id")) != (project, zone, instance)
                or metric.get("type") != metric_type
                or metric["labels"].get("remote_location_type") != "EXTERNAL"
            ):
                raise ProviderError("monitoring-identity", "Cloud Monitoring returned a different traffic series")
            key = tuple(sorted(metric["labels"].items()))
            for point in series["points"]:
                value = int(point["value"]["int64Value"])
                sample = (key, point["interval"]["endTime"])
                if value < 0 or points.get(sample, value) != value:
                    raise ProviderError("monitoring-value", "Conflicting traffic samples")
                points[sample] = value
        token = response.get("nextPageToken")
        if not token:
            return sum(points.values()) if points else None
        if token in pages:
            raise ProviderError("monitoring-pages", "Cloud Monitoring repeated a page token")
        pages.add(token)
        query["pageToken"] = token


def price_traffic(total_bytes, tiers):
    volume = Decimal(total_bytes) / GIB
    ranges = [(Decimal(tier["start_gib"]), Decimal(tier["usd_per_gib"])) for tier in tiers]
    if not ranges or any(not start.is_finite() or not rate.is_finite() or start < 0 or rate < 0 for start, rate in ranges):
        raise ValueError("Invalid traffic tier")
    if volume < 0 or any(left[0] >= right[0] for left, right in zip(ranges, ranges[1:])):
        raise ValueError("Invalid traffic volume or tier order")
    amount = Decimal(0)
    for index, (start, rate) in enumerate(ranges):
        upper = ranges[index + 1][0] if index + 1 < len(ranges) else volume
        amount += max(Decimal(0), min(upper, volume) - start) * rate
    return amount


def collect(config, database, transport, now, month=None, *, archived_samples=None):
    month = billing_month(now, month)
    start = datetime.fromisoformat(month + "-01").replace(tzinfo=PACIFIC)
    following = (start + timedelta(days=32)).replace(day=1)
    end = max(start.astimezone(timezone.utc), min(following.astimezone(timezone.utc), now - timedelta(minutes=4)))
    with closing(sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        leases = db.execute("""
            SELECT l.owner,l.id,l.phase,l.updated,l.request,l.spec,o.state AS insert_state,
                   COALESCE(l.vm_id,o.target_id) AS instance
            FROM leases l LEFT JOIN operations o ON l.owner=o.owner AND l.id=o.lease AND o.action='insert'
            LEFT JOIN lease_history h ON l.owner=h.owner AND l.id=h.lease AND h.revision=1
            WHERE l.spec IS NOT NULL AND (l.phase!='deleted' OR l.updated>?)
                  AND (h.observed IS NULL OR h.observed<?)
        """, (stamp(start), stamp(end))).fetchall()
    records, pools, project_pools = [], defaultdict(list), defaultdict(list)
    denied_projects = set()
    for pool, policy in config.get("traffic_billing_pools", {}).items():
        for project in policy["projects"]:
            project_pools[project].append(pool)
    for lease in leases:
        spec, instance = json.loads(lease["spec"]), lease["instance"]
        if not instance and lease["insert_state"] in (None, "planned"):
            continue
        deleted_at = instant(lease["updated"]) if lease["phase"] == "deleted" else None
        stop = min(end, deleted_at) if deleted_at else end
        if stop <= start:
            continue
        project, zone = spec["project"], spec["zone"]
        if not re.fullmatch(r"[a-z0-9-]+", project) or not re.fullmatch(r"[a-z0-9-]+", zone) or (instance and not instance.isdigit()):
            raise ValueError("Invalid recorded provider identity")
        record = dict(owner=lease["owner"], lease_id=lease["id"], ingress_bytes=None, egress_bytes=None,
                      estimated_usd=None, upper_estimate_usd=None, errors={})
        finalized = instance and deleted_at and deleted_at <= end
        sample = dict(project=project, zone=zone, instance=instance, through=stamp(stop)) if finalized else None
        cached = (archived_samples or {}).get((lease["owner"], lease["id"]))
        if not sample or not cached or cached.get("archived_sample") != sample:
            cached = None
        for direction in ("ingress", "egress"):
            field = direction + "_bytes"
            if not instance:
                record["errors"][direction] = "instance-unconfirmed"
                continue
            if cached is not None:
                record[field] = cached[field]
                continue
            if project in denied_projects:
                record["errors"][direction] = "monitoring-403"
                continue
            try:
                record[field] = measured_bytes(transport, project, zone, instance, start, stop, direction)
            except ProviderError as exc:
                code = exc.body["code"]
                record["errors"][direction] = code
                if code == "monitoring-403":
                    denied_projects.add(project)
            except (KeyError, TypeError, ValueError):
                record["errors"][direction] = "monitoring-format"
        if sample and not record["errors"]:
            record["archived_sample"] = sample
        records.append(record)
        if spec["network"]["tier"] != "standard":
            continue
        request = json.loads(lease["request"])
        option = dict(geo={**request["geo"], "zone": zone, "region": spec["region"]}, network=spec["network"],
                      market=spec["market"], machine_type=spec["machine"], template_id=request["template_id"])
        rate = next((row["rates"].get("egress", {}) for row in config.get("tariffs", ()) if row["option"] == option), {})
        if rate and not 0 <= (now - instant(rate["observed_at"])).total_seconds() <= config["price_max_age_seconds"]:
            rate = {}
        if record["egress_bytes"] is not None and "usd_per_unit" in rate:
            unit_price = Decimal(rate["usd_per_unit"])
            if unit_price.is_finite() and unit_price >= 0:
                record["upper_estimate_usd"] = format(unit_price * record["egress_bytes"] / GIB, "f")
        tiers = rate.get("tiers")
        for pool in project_pools[project]:
            pools[pool].append((record, tiers if len(project_pools[project]) == 1 else None))

    for pool, members in pools.items():
        if config["traffic_billing_pools"][pool].get("complete") is not True:
            continue
        tiers = members[0][1]
        if not tiers or any(row["egress_bytes"] is None or tariff != tiers for row, tariff in members):
            continue
        total = sum(row["egress_bytes"] for row, _ in members)
        try:
            estimate = price_traffic(total, tiers)
        except (KeyError, InvalidOperation, TypeError, ValueError):
            continue
        for row, _ in members:
            row["estimated_usd"] = format(estimate * row["egress_bytes"] / total if total else Decimal(0), ".6f")
    return dict(month=month, collected_at=stamp(now), measured_through=stamp(end), leases=records)


def read_archived_samples(path, month):
    try:
        report = json.loads(path.read_text())
        if report["month"] == month:
            return {(row["owner"], row["lease_id"]): row for row in report["leases"]
                    if row.get("archived_sample") and not row["errors"] and all(
                        row[field] is None or type(row[field]) is int and row[field] >= 0
                        for field in ("ingress_bytes", "egress_bytes"))}
    except (OSError, AttributeError, KeyError, TypeError, ValueError):
        pass
    return {}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--month")
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    if config["provider"] != "gce":
        parser.error("Cloud Monitoring requires a GCE lease ledger")
    tariff_path = args.config.parent / config["tariffs_file"] if "tariffs_file" in config else None
    now = utc()
    month = billing_month(now, args.month)
    directory = args.state / "traffic"
    output = directory / (month + ".json")
    samples = read_archived_samples(output, month) if args.month is None else None
    report = collect(with_tariffs(config, tariff_path), args.state / "leases.sqlite",
                     ComputeTransport(os.environ["LEASE_GOOGLE_TOKEN_FILE"]), now, month, archived_samples=samples)
    directory.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory, mode="w", delete=False) as temp:
        try:
            json.dump(report, temp)
            temp.flush()
            os.fsync(temp.fileno())
            os.replace(temp.name, output)
        finally:
            Path(temp.name).unlink(missing_ok=True)


if __name__ == "__main__":
    main()
