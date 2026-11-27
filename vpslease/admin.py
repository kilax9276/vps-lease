"""Read-only operator UI for the VPS Lease deployment."""

import argparse
import hmac
import ipaddress
import json
import os
import sqlite3
from collections import Counter
from contextlib import closing
from decimal import Decimal
from glob import glob
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import catalog, prices
from .admin_period import LEASE_OVERLAP, activity, month_window, resource_estimate
from .common import instant, stamp, utc
from .service import cleanup_pending, group_phase
from .traffic import billing_month

PREFIX = "/lease-admin/"
HEADER = "X-VPS-Lease-Admin-Token"
PER_PAGE = 25
GROUP_MEMBERS = "FROM leases WHERE leases.owner=groups_.owner AND leases.gid=groups_.id"
ASSETS = Path(__file__).with_name("admin_assets")
PRIVATE_V4 = tuple(ipaddress.IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def private_address(value):
    try:
        address = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        raise argparse.ArgumentTypeError("Use an IPv4 loopback or RFC 1918 address") from None
    if not address.is_loopback and not any(address in net for net in PRIVATE_V4):
        raise argparse.ArgumentTypeError("Use an IPv4 loopback or RFC 1918 address")
    return str(address)


def lease_view(db, row):
    request, resource, error = (json.loads(row[key] or "{}") for key in ("request", "resource", "error"))
    return dict(
        id=row["id"], project=row["owner"], group_id=row["gid"], phase=row["phase"],
        updated_at=row["updated"], expires_at=row["deadline"], hourly_usd=row["hourly"],
        purpose=request.get("purpose"), template_id=request.get("template_id"), market=request.get("market"),
        machine_type=request.get("machine_type"), image=row["image"], comment=request.get("comment"),
        archive_bytes=row["archive_bytes"],
        estimate=json.loads(row["estimate"] or "{}"),
        location={key: request.get("geo", {}).get(key) for key in ("country", "region", "zone")},
        network={key: request.get("network", {}).get(key) for key in ("family", "tier")},
        resource=dict(zone=row["actual_zone"] or resource.get("zone"), instance_id=row["vm_id"], disk_id=row["disk_id"],
                      addresses={key: resource.get("addresses", {}).get(key) for key in ("ipv4", "ipv6")}),
        cleanup_pending=cleanup_pending(row["phase"], row["error"]),
        error_code=error.get("code"), error_retryable=error.get("retryable"),
        operations=[dict(item) for item in db.execute(
            "SELECT action,state,operation,request_id FROM operations WHERE owner=? AND lease=? ORDER BY action",
            (row["owner"], row["id"]),
        )],
    )


def lease_rows(db, where, parameters, limit=PER_PAGE, offset=0):
    return [lease_view(db, row) for row in db.execute(
        f"SELECT id,owner,gid,phase,updated,deadline,hourly,request,resource,vm_id,disk_id,error, "
        f"json_extract(spec,'$.zone') AS actual_zone, json_extract(spec,'$.image') AS image, "
        f"json_extract(spec,'$.estimate') AS estimate, json_extract(spec,'$.archive_bytes') AS archive_bytes FROM leases "
        f"WHERE {where} ORDER BY (phase='deleted'),updated DESC,id LIMIT ? OFFSET ?",
        (*parameters, limit, offset),
    )]


def lease_selection(view, month, start, end):
    if view == "current":
        return " AND leases.phase!='deleted'", ()
    if view == "history":
        return (" AND leases.phase='deleted' AND leases.request IS NOT NULL AND leases.updated>=? AND leases.updated<?",
                (stamp(start), stamp(end)))
    if month is not None:
        return LEASE_OVERLAP, (stamp(end), stamp(start))
    return "", ()


def group_selection(view, lease_selection, parameters):
    if not lease_selection:
        return "", ()
    members = "SELECT 1 " + GROUP_MEMBERS
    if view == "history":
        return (" AND EXISTS (" + members + " GROUP BY leases.owner,leases.gid"
                " HAVING SUM(leases.phase!='deleted')=0 AND MAX(leases.updated)>=? AND MAX(leases.updated)<?)", parameters)
    return " AND EXISTS (" + members + lease_selection + ")", parameters


def test_leases_view(patterns, production_ledger, project, period, selection):
    paths = {Path(filename).resolve() for pattern in patterns for filename in glob(pattern)}
    leases, owners, unavailable = [], set(), 0
    active = 0
    where, parameters = ("leases.owner=?", (project,)) if project else ("1", ())
    start, end = period
    overlap = (stamp(end), stamp(start))
    lease_filter, lease_params = selection
    costs = []
    for path in sorted(paths - {production_ledger}):
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
                db.row_factory = sqlite3.Row
                db.execute("BEGIN")
                records = lease_rows(db, where + lease_filter, (*parameters, *lease_params), limit=-1)
                owners.update(row[0] for row in db.execute("SELECT DISTINCT owner FROM leases"))
                costs.append(resource_estimate(db, where + LEASE_OVERLAP, (*parameters, *overlap), start, end))
                active += db.execute(f"SELECT COUNT(*) FROM leases WHERE {where} AND phase!='deleted'", parameters).fetchone()[0]
        except (sqlite3.Error, ValueError, TypeError):
            unavailable += 1
            continue
        leases.extend(dict(row, journal=path.parent.name) for row in records)
    leases.sort(key=lambda row: row["updated_at"], reverse=True)
    leases.sort(key=lambda row: row["phase"] == "deleted")
    return leases, owners, unavailable, costs, active


def group_view(db, row):
    members = db.execute(
        "SELECT phase,updated,json_extract(spec,'$.estimate.period') AS period FROM leases WHERE owner=? AND gid=?",
        (row["owner"], row["id"]),
    ).fetchall()
    counts = Counter(member["phase"] for member in members)
    view = dict(id=row["id"], project=row["owner"], mode=row["mode"], updated_at=row["updated"],
                phase=group_phase(set(counts), row["removing"]), members_by_phase=dict(counts))
    if members and set(counts) == {"deleted"}:
        view["completed_at"] = max(member["updated"] for member in members)
    if members and all(member["period"] for member in members):
        periods = [json.loads(member["period"]) for member in members]
        totals = [period["total_usd"] for period in periods]
        total = sum(Decimal(amount) for amount in totals) if None not in totals else None
        view["period"] = dict(
            duration_hours=periods[0]["duration_hours"], total_usd=format(total, "f") if total is not None else None,
        )
    return view


def traffic_cost_total(rows, field):
    amounts = [row.get(field) for row in rows]
    if amounts and None not in amounts:
        return format(sum(Decimal(amount) for amount in amounts), ".6f")
    return None


def traffic_view(state_path, owners, month):
    try:
        raw = (state_path / "traffic" / (month + ".json")).read_text()
        report = json.loads(raw)
        rows = [row for row in report["leases"] if row["owner"] in owners]
        fields = ("ingress_bytes", "egress_bytes", "estimated_usd", "upper_estimate_usd")
        by_lease = {(row["owner"], row["lease_id"]): {field: row.get(field) for field in fields} for row in rows}
        incoming = [row["ingress_bytes"] for row in rows if type(row["ingress_bytes"]) is int]
        outgoing = [row["egress_bytes"] for row in rows if type(row["egress_bytes"]) is int]
        return dict(
            month=month, measured_through=stamp(instant(report["measured_through"])), leases=len(rows),
            measured_ingress=len(incoming), measured_egress=len(outgoing),
            ingress_bytes=sum(incoming) if incoming else None, egress_bytes=sum(outgoing) if outgoing else None,
            estimated_usd=traffic_cost_total(rows, "estimated_usd"),
            upper_estimate_usd=traffic_cost_total(rows, "upper_estimate_usd"),
            access_denied=any("monitoring-403" in row["errors"].values() for row in rows),
        ), by_lease
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError):
        return dict(month=month), {}


def overview(config_path, state_path, project=None, lease_page=1, group_page=1, test_ledgers=(), month=None, view=None):
    config = json.loads(config_path.read_text())
    policies = config["projects"]
    tariffs_file = config_path.parent / config["tariffs_file"] if "tariffs_file" in config else None
    config = prices.with_tariffs(config, tariffs_file)
    now = utc()
    selected_month, start, end = month_window(now, month)
    overlap = (stamp(end), stamp(start))
    lease_filter, lease_params = lease_selection(view, month, start, end)
    group_filter, group_params = group_selection(view, lease_filter, lease_params)
    group_order = f"(SELECT MAX(leases.updated) {GROUP_MEMBERS})" if view == "history" else "updated"
    ledger = (state_path / "leases.sqlite").resolve()
    tests, test_owners, unavailable, test_costs, active_tests = test_leases_view(
        test_ledgers, ledger, project, (start, end), (lease_filter, lease_params))
    source = ledger.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(source, uri=True, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        backend = db.execute("SELECT provider FROM store_identity").fetchone()
        recorded_owners = {row[0] for row in db.execute("SELECT owner FROM leases UNION SELECT owner FROM groups_")}
        projects_available = sorted(recorded_owners | policies.keys() | test_owners)
        if project is not None and project not in projects_available:
            raise ValueError("Unknown project")
        owners = [project] if project else projects_available
        scope = "IN (" + ",".join("?" for _ in owners) + ")"
        where = "owner " + scope
        counts = list(db.execute(
            f"SELECT owner,phase,COUNT(*) AS total, SUM(error IS NOT NULL) AS errors FROM leases "
            f"WHERE {where} GROUP BY owner,phase", owners,
        ))
        groups = db.execute(f"SELECT COUNT(*) FROM groups_ WHERE {where}", owners).fetchone()[0]
        work_activity = activity(db, owners, start, end)
        work_cost = resource_estimate(db, "leases.owner " + scope + LEASE_OVERLAP, (*owners, *overlap), start, end)
        lease_args = (*owners, *lease_params)
        group_args = (*owners, *group_params)
        lease_total = db.execute(f"SELECT COUNT(*) FROM leases WHERE {where}{lease_filter}", lease_args).fetchone()[0]
        group_total = db.execute(f"SELECT COUNT(*) FROM groups_ WHERE {where}{group_filter}", group_args).fetchone()[0]
        leases = lease_rows(db, where + lease_filter, lease_args, offset=(lease_page - 1) * PER_PAGE)
        group_rows = [group_view(db, row) for row in db.execute(
            f"SELECT id,owner,mode,updated,removing FROM groups_ WHERE {where}{group_filter} ORDER BY {group_order} DESC,id LIMIT ? OFFSET ?",
            (*group_args, PER_PAGE, (group_page - 1) * PER_PAGE),
        )]
    total_leases = sum(row["total"] for row in counts)
    in_quota = {owner: 0 for owner in owners}
    for row in counts:
        if row["phase"] != "deleted":
            in_quota[row["owner"]] += row["total"]
    pending = sum((row["errors"] if row["phase"] == "allocating" else row["total"]) for row in counts
                  if cleanup_pending(row["phase"], row["errors"]))
    projects, options = [], []
    for owner in owners:
        policy = policies.get(owner)
        if policy is None:
            continue
        projects.append(dict(id=owner, gcp_project=policy.get("project"), quota=policy["quota"],
                             quota_used=in_quota[owner], max_hours=policy["max_hours"],
                             default_ttl_seconds=policy.get("default_ttl_seconds"),
                             max_hourly_usd=policy["max_hourly_usd"],
                             paid_enabled=config.get("allow_paid") is True and policy.get("allow_paid") is True,
                             regions=policy["regions"], markets=policy["markets"], tiers=policy["tiers"],
                             templates=policy["templates"]))
        for option in catalog.options(config, policy):
            charges = catalog.estimates(config, option, 1, 1, now)
            fixed = [charge for charge in charges if charge["item"] != "traffic"]
            egress = next(charge for charge in charges if charge["item"] == "traffic")
            hourly = catalog.total(fixed)
            template = config["templates"][option["template_id"]]
            region = option["geo"]["region"]
            options.append(dict(option, project=owner, subnet=config["regions"][region]["subnet"],
                                evidence=config.get("deployment_evidence", {}).get(region),
                                image=template["image"], os=template.get("os"),
                                os_label=template.get("os_label", template.get("os")), charges=fixed, egress=egress,
                                archive_bytes=catalog.archive_bytes(config, option["template_id"]),
                                hourly_usd=format(hourly, "f") if hourly is not None else None))
    traffic = None
    if config["provider"] == "gce":
        traffic, by_lease = traffic_view(state_path, owners, selected_month)
        for lease in leases:
            lease["traffic"] = by_lease.get((lease["project"], lease["id"]))
    return dict(
        updated_at=stamp(now), projects_available=projects_available, projects=projects, options=options,
        provider=dict(configured=config["provider"], ledger=backend[0] if backend else None,
                      paid_enabled=config.get("allow_paid") is True,
                      price_max_age_seconds=config.get("price_max_age_seconds")),
        totals=dict(leases=total_leases, reserved=sum(in_quota.values()), cleanup=pending, groups=groups),
        current=dict(ready=sum(row["total"] for row in counts if row["phase"] == "resource_ready"),
                     in_progress=sum(row["total"] for row in counts if row["phase"] in ("requested", "allocating")),
                     quota=sum(policy["quota"] for owner, policy in policies.items() if owner in owners),
                     test_reserved=active_tests),
        period=dict(month=selected_month, current=selected_month == billing_month(now), end_at=stamp(end),
                    activity=work_activity, resources=work_cost, test_resources=dict(
                        usd=traffic_cost_total(test_costs, "usd"),
                        estimated=sum(row["estimated"] for row in test_costs), leases=sum(row["leases"] for row in test_costs))),
        traffic=traffic,
        test_leases=tests, test_ledgers_unavailable=unavailable,
        lease_page=dict(number=lease_page, size=PER_PAGE, total=lease_total, items=leases),
        group_page=dict(number=group_page, size=PER_PAGE, total=group_total, items=group_rows),
    )


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, *_):
        pass

    def send_data(self, status, media, data, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; "
                         "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        if extra:
            self.send_header(*extra)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def json(self, status, data):
        self.send_data(status, "application/json; charset=utf-8", json.dumps(data, ensure_ascii=False).encode())

    def dispatch(self):
        tokens = self.headers.get_all(HEADER, [])
        if len(tokens) != 1 or not hmac.compare_digest(tokens[0].encode("latin-1"), self.server.proxy_token):
            self.json(HTTPStatus.FORBIDDEN, {"error": "admin-auth-required"})
            return
        if self.command not in ("GET", "HEAD"):
            self.send_data(HTTPStatus.METHOD_NOT_ALLOWED, "text/plain; charset=utf-8", b"Read-only admin", ("Allow", "GET, HEAD"))
            return
        url = urlsplit(self.path)
        assets = {PREFIX: ("index.html", "text/html"), PREFIX + "assets/admin.css": ("admin.css", "text/css"),
                  PREFIX + "assets/admin.js": ("admin.js", "text/javascript")}
        if url.path == PREFIX.rstrip("/"):
            self.send_data(HTTPStatus.PERMANENT_REDIRECT, "text/plain", b"", ("Location", PREFIX))
        elif url.path in assets:
            filename, media = assets[url.path]
            self.send_data(HTTPStatus.OK, media + "; charset=utf-8", (ASSETS / filename).read_bytes())
        elif url.path == PREFIX + "api/overview":
            try:
                params = parse_qs(url.query, strict_parsing=True, max_num_fields=5)
                if params.keys() - {"project", "leases", "groups", "month", "view"} or any(len(v) != 1 for v in params.values()):
                    raise ValueError("Invalid query")
                view = params.get("view", [None])[0]
                if view not in (None, "current", "history"):
                    raise ValueError("Invalid lease view")
                page, group = (int(params.get(key, [1])[0]) for key in ("leases", "groups"))
                if not (1 <= page <= 100000 and 1 <= group <= 100000):
                    raise ValueError("Invalid page")
                data = overview(self.server.config_path, self.server.state_path, params.get("project", [None])[0],
                                page, group, getattr(self.server, "test_ledgers", ()), params.get("month", [None])[0], view)
            except (sqlite3.Error, OSError, KeyError, json.JSONDecodeError):
                self.json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "snapshot-unavailable"})
            except ValueError:
                self.json(HTTPStatus.BAD_REQUEST, {"error": "invalid-filter"})
            else:
                self.json(HTTPStatus.OK, data)
        else:
            self.json(HTTPStatus.NOT_FOUND, {"error": "not-found"})

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = dispatch


def main():
    parser = argparse.ArgumentParser(description="VPS Lease read-only admin")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--test-ledger", action="append", default=[], metavar="GLOB",
                        help="Read leases from matching test SQLite ledgers")
    parser.add_argument("--bind", type=private_address, default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8722)
    args = parser.parse_args()
    secret = os.getenv("VPS_LEASE_ADMIN_PROXY_TOKEN", "")
    if not secret or not secret.isascii() or not secret.isprintable() or secret != secret.strip():
        parser.error("VPS_LEASE_ADMIN_PROXY_TOKEN is required")
    with ThreadingHTTPServer((args.bind, args.port), Handler) as server:
        server.proxy_token = secret.encode("ascii")
        server.config_path, server.state_path = args.config, args.state
        server.test_ledgers = args.test_ledger
        server.serve_forever()


if __name__ == "__main__":
    main()
