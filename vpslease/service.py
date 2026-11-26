import json
import re
import uuid
from datetime import timedelta
from decimal import Decimal

from . import catalog, prices
from .common import Problem, canonical, digest, identifier, instant, stamp, utc, validate
from .db import DDL, initialize, transaction


def bootstrap_metadata(template, ref):
    prefix = template.get("bootstrap_prefix")
    metadata_key = template.get("bootstrap_metadata", "")
    if not re.fullmatch(r"[a-z0-9-]+-bootstrap-ref", metadata_key) or not re.fullmatch(
        r"[a-z0-9-]+:", prefix or ""
    ):
        raise Problem(
            422, "bootstrap-unconfigured", "No approved bootstrap reference issuer for this template"
        )
    if not ref.startswith(prefix) or identifier(ref[len(prefix) :]) != ref[len(prefix) :]:
        raise Problem(422, "invalid-bootstrap", "Reference must match the approved template issuer")
    return {metadata_key: ref}


def allocation_spec(config, policy, req, option, key, allocation):
    template = config["templates"][req["template_id"]]
    metadata = bootstrap_metadata(template, req["bootstrap_ref"]) if "bootstrap_ref" in req else {}
    if "startup_script" in template:
        metadata["startup-script"] = template["startup_script"]
    region = option["geo"]["region"]
    return dict(
        project=policy["project"],
        project_number=policy["project_number"],
        lease=key,
        zone=option["geo"]["zone"],
        region=region,
        allocation=allocation,
        name="lease-" + allocation,
        market=req["market"],
        machine=req["machine_type"],
        network=req["network"],
        subnet=config["regions"][region]["subnet"],
        image=template["image"],
        metadata=metadata,
        service_account=template.get("service_account"),
    )


def cleanup_pending(phase, error):
    return phase in ("failed", "preempted", "deleting") or bool(phase == "allocating" and error)


def group_phase(phases, removing):
    if not phases or phases == {"deleted"}:
        return "deleted"
    if removing or phases == {"deleting"}:
        return "deleting"
    if phases == {"resource_ready"}:
        return "ready"
    if phases == {"requested"}:
        return "requested"
    if phases <= {"failed", "preempted", "deleted"}:
        return "failed"
    if phases & {"failed", "preempted", "deleted", "deleting"}:
        return "partial"
    return "allocating"


class Service:
    def __init__(self, db_path, config, provider, now=utc, *, tariffs_file=None):
        self.path, self.config, self.provider, self.now = db_path, config, provider, now
        self.tariffs_file = tariffs_file
        initialize(db_path, DDL)
        with transaction(db_path) as db:
            previous = db.execute("SELECT provider FROM store_identity").fetchone()
            if not previous:
                populated = db.execute("SELECT 1 FROM leases LIMIT 1").fetchone()
                backend = "simulator" if populated else config["provider"]
                db.execute("INSERT INTO store_identity VALUES(?)", (backend,))
            else:
                backend = previous["provider"]
            if config["provider"] != backend:
                raise ValueError("State directory belongs to a different provider")

    def options(self, owner, filters):
        return dict(
            updated_at=stamp(self.now()),
            options=catalog.options(self.config, self.config["projects"][owner], filters),
        )

    def images(self, owner, filters):
        return dict(updated_at=stamp(self.now()),
                    images=catalog.images(self.config, self.config["projects"][owner], filters))

    def plan(self, owner, request):
        validate("PlanCreate", request)
        now = self.now()
        pricing = prices.with_tariffs(self.config, self.tariffs_file)
        result = catalog.plan(pricing, self.config["projects"][owner], request, now)
        selected = [c["request"] for c in result["candidates"]]
        usage = dict(duration_hours=request.get("duration_hours", 1), egress_gib=request.get("egress_gib"))
        with transaction(self.path) as db:
            db.execute("DELETE FROM plans WHERE expires<=?", (stamp(now),))
            db.execute(
                "INSERT INTO plans VALUES(?,?,?,?,?)",
                (owner, result["plan_id"], request["count"], result["valid_until"], canonical(selected)),
            )
            db.execute("INSERT INTO plan_usage VALUES(?,?,?)", (owner, result["plan_id"], canonical(usage)))
        return result

    def put(self, owner, obj_id, body, group=False):
        obj_id = identifier(obj_id)
        validate("GroupCreate" if group else "LeaseCreate", body)
        members = body["members"] if group else [dict(lease_id=obj_id, request=body)]
        keys = [identifier(m["lease_id"]) for m in members]
        if len(set(keys)) != len(keys):
            raise Problem(409, "duplicate-member", "A group must contain distinct lease IDs")
        fingerprint = digest(body)
        with transaction(self.path) as db:
            existing = self._row(db, owner, obj_id, group)
            if existing:
                if existing["fingerprint"] and existing["fingerprint"] != fingerprint:
                    raise Problem(409, "intent-conflict", "ID has a different immutable request")
                if not group and existing["gid"]:
                    raise Problem(409, "group-member", "Lease is already assigned to a group")
                return self._view(db, existing, group)
            now = self.now()
            policy = self.config["projects"][owner]
            if self.config["provider"] == "gce" and policy.get("allow_paid") is not True:
                raise Problem(403, "paid-disabled", "Paid allocations are disabled for this project")
            rows = db.execute(
                "SELECT hourly FROM leases WHERE owner=? AND phase!='deleted'", (owner,)
            ).fetchall()
            if len(rows) + len(keys) > policy["quota"]:
                raise Problem(409, "quota-exceeded", "Active and unconfirmed resources consume project quota")
            hourly = sum(Decimal(r["hourly"]) for r in rows)
            if group:
                db.execute(
                    "INSERT INTO groups_(owner,id,fingerprint,mode,updated) VALUES(?,?,?,?,?)",
                    (owner, obj_id, fingerprint, body["mode"], stamp(now)),
                )
            pricing = prices.with_tariffs(self.config, self.tariffs_file)
            for member, key in zip(members, keys):
                if group and self._row(db, owner, key):
                    raise Problem(409, "member-reserved", "Member ID is already reserved")
                req = member["request"]
                pid = req.get("plan_id")
                usage = None
                if pid:
                    plan = db.execute(
                        "SELECT plans.*, usage FROM plans LEFT JOIN plan_usage USING(owner,id) "
                        "WHERE plans.owner=? AND plans.id=?", (owner, pid),
                    ).fetchone()
                    selection = {k: v for k, v in req.items() if k not in ("expires_at", "bootstrap_ref", "comment")}
                    if (
                        not plan
                        or instant(plan["expires"]) <= now
                        or plan["count"] != len(keys)
                        or selection not in json.loads(plan["selections"])
                        or any(m["request"].get("plan_id") != pid for m in members)
                    ):
                        raise Problem(
                            409, "plan-mismatch", "Plan expired or differs from this project or selection"
                        )
                    if plan["usage"]:
                        usage = json.loads(plan["usage"])
                option = catalog.exact(self.config, policy, req)
                charges = catalog.estimates(pricing, option, 1, None, now)
                fixed = [charge for charge in charges if charge["item"] != "traffic"]
                rate = catalog.total(fixed)
                if rate is None:
                    raise Problem(503, "tariff-unavailable", "A required hourly tariff is unavailable", True)
                if hourly + rate > Decimal(policy["max_hourly_usd"]):
                    raise Problem(409, "budget", "Hourly resource estimate exceeds policy")
                hourly += rate
                estimate = dict(hourly=fixed)
                if usage is not None:
                    charges = catalog.estimates(pricing, option, usage["duration_hours"], usage["egress_gib"], now)
                    amount = catalog.total(charges)
                    estimate["period"] = dict(
                        usage, charges=charges, total_usd=format(amount, "f") if amount is not None else None,
                    )
                self._reserve(db, owner, key, obj_id if group else None, req, option, rate, estimate, policy, now)
            return self._view(db, self._row(db, owner, obj_id, group), group)

    def _reserve(self, db, owner, key, gid, req, option, rate, estimate, policy, now):
        public = req.copy()
        ref = public.pop("bootstrap_ref", None)
        if ref is not None:
            if db.execute(
                "SELECT 1 FROM bootstrap_bindings WHERE owner=? AND ref=?", (owner, ref)
            ).fetchone():
                raise Problem(409, "bound-bootstrap", "Generation is already bound to a lease")
            db.execute("INSERT INTO bootstrap_bindings VALUES(?,?,?)", (owner, ref, key))
        latest = now + timedelta(hours=policy["max_hours"])
        deadline = instant(req["expires_at"]) if "expires_at" in req else None
        if deadline and not now < deadline <= latest:
            raise Problem(422, "invalid-expiry", "Expiry must be in the future within project TTL")
        if deadline is None:
            default_ttl = policy.get("default_ttl_seconds")
            if default_ttl is not None:
                if type(default_ttl) is not int or not 0 < default_ttl <= policy["max_hours"] * 3600:
                    raise ValueError("Project default_ttl_seconds must be positive and within max_hours")
                deadline = now + timedelta(seconds=default_ttl)
            elif req["purpose"] == "test":
                deadline = latest
        spec = allocation_spec(self.config, policy, req, option, key, str(uuid.uuid4()))
        spec["archive_bytes"] = catalog.archive_bytes(self.config, req["template_id"])
        spec["estimate"] = estimate
        db.execute(
            """INSERT INTO leases(owner,id,gid,fingerprint,request,spec,phase,updated,deadline,hourly)
                      VALUES(?,?,?,?,?,?,'requested',?,?,?)""",
            (
                owner,
                key,
                gid,
                digest(req),
                canonical(public),
                canonical(spec),
                stamp(now),
                stamp(deadline) if deadline else None,
                str(rate),
            ),
        )
        for action in ("insert", "delete-vm", "delete-disk"):
            db.execute(
                "INSERT INTO operations(owner,lease,action,request_id) VALUES(?,?,?,?)",
                (owner, key, action, str(uuid.uuid4())),
            )

    @staticmethod
    def _row(db, owner, obj_id, group=False):
        table = "groups_" if group else "leases"
        return db.execute(f"SELECT * FROM {table} WHERE owner=? AND id=?", (owner, obj_id)).fetchone()

    @staticmethod
    def _lease(row):
        view = dict(
            lease_id=row["id"],
            phase=row["phase"],
            revision=row["revision"],
            updated_at=row["updated"],
            cleanup_pending=cleanup_pending(row["phase"], row["error"]),
        )
        for field in ("request", "resource", "error"):
            if row[field]:
                view[field] = json.loads(row[field])
        return view

    def _view(self, db, row, group):
        if row is None:
            raise Problem(404, "not-found", "Unknown ID")
        if not group:
            return self._lease(row)
        members = [
            self._lease(r)
            for r in db.execute(
                "SELECT * FROM leases WHERE owner=? AND gid=? ORDER BY rowid", (row["owner"], row["id"])
            )
        ]
        view = dict(
            group_id=row["id"],
            members=members,
            phase=group_phase({m["phase"] for m in members}, row["removing"]),
            revision=1 + row["removing"] + sum(m["revision"] - 1 for m in members),
            updated_at=max([row["updated"]] + [m["updated_at"] for m in members]),
        )
        if row["mode"]:
            view["mode"] = row["mode"]
        return view

    def get(self, owner, obj_id, group=False):
        with transaction(self.path, False) as db:
            return self._view(db, self._row(db, owner, identifier(obj_id), group), group)

    def list(self, owner, group=False, cursor="", limit=50):
        table = "groups_" if group else "leases"
        if not 1 <= limit <= 100:
            raise Problem(400, "invalid-limit", "Limit must be 1 through 100")
        with transaction(self.path, False) as db:
            rows = db.execute(
                f"SELECT * FROM {table} WHERE owner=? AND id>? ORDER BY id LIMIT ?",
                (owner, identifier(cursor) if cursor else "", limit + 1),
            ).fetchall()
            return dict(
                items=[self._view(db, r, group) for r in rows[:limit]],
                next_cursor=rows[limit - 1]["id"] if len(rows) > limit else None,
            )

    def delete(self, owner, obj_id, group=False):
        obj_id = identifier(obj_id)
        now = stamp(self.now())
        with transaction(self.path) as db:
            row = self._row(db, owner, obj_id, group)
            if row is None:
                if group:
                    db.execute(
                        "INSERT INTO groups_(owner,id,updated,removing) VALUES(?,?,?,1)", (owner, obj_id, now)
                    )
                else:
                    db.execute(
                        "INSERT INTO leases(owner,id,updated,phase) VALUES(?,?,?,'deleted')",
                        (owner, obj_id, now),
                    )
            elif group:
                self.remove_group(db, owner, obj_id, now)
            else:
                if row["phase"] not in ("deleted", "deleting"):
                    self.change(db, row, "deleting", now)
                self.cascade(db, row, now)
            return self._view(db, self._row(db, owner, obj_id, group), group)

    def remove_group(self, db, owner, gid, now):
        db.execute(
            "UPDATE groups_ SET removing=1,updated=? WHERE owner=? AND id=? AND removing=0", (now, owner, gid)
        )
        db.execute(
            """UPDATE leases SET phase='deleting', revision=revision+1, updated=?
                      WHERE owner=? AND gid=? AND phase NOT IN ('deleting','deleted')""",
            (now, owner, gid),
        )

    def cascade(self, db, row, now):
        if row["gid"] and self._row(db, row["owner"], row["gid"], True)["mode"] == "all_or_cleanup":
            self.remove_group(db, row["owner"], row["gid"], now)

    @staticmethod
    def change(db, row, phase, now, *, resource=None, error=None):
        fields = (phase, canonical(resource) if resource else None, canonical(error) if error else None)
        if fields == (row["phase"], row["resource"], row["error"]):
            return False
        updated = db.execute(
            """UPDATE leases SET phase=?,resource=?,error=?,revision=revision+1,updated=?
                      WHERE owner=? AND id=? AND revision=?""",
            (*fields, now, row["owner"], row["id"], row["revision"]),
        )
        return updated.rowcount == 1
