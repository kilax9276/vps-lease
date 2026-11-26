"""Separate durable provider inventory. Polling progresses asynchronous zonal operations."""
import json
import uuid

from .common import canonical
from .db import initialize, transaction
from .provider import labels, stack, ProviderError

DDL = """
CREATE TABLE IF NOT EXISTS inventory (
    project TEXT, zone TEXT, name TEXT, kind TEXT, body TEXT NOT NULL,
    PRIMARY KEY(project, zone, name, kind)
);
CREATE TABLE IF NOT EXISTS ops (
    request_id TEXT PRIMARY KEY, name TEXT UNIQUE, action TEXT, spec TEXT, target TEXT, result TEXT
);
CREATE TABLE IF NOT EXISTS faults (
    allocation TEXT, event TEXT, PRIMARY KEY(allocation,event)
);
"""


class Simulator:
    def __init__(self, path):
        self.path = path
        initialize(path, DDL)

    @staticmethod
    def key(spec):
        return spec["project"], spec["zone"], spec["name"]

    def get(self, spec, kind):
        with transaction(self.path, False) as db:
            item = db.execute("SELECT body FROM inventory WHERE project=? AND zone=? AND name=? AND kind=?",
                              (*self.key(spec), kind)).fetchone()
        return json.loads(item[0]) if item else None

    def submit(self, spec, action, request_id):
        with transaction(self.path) as db:
            op = db.execute("SELECT * FROM ops WHERE request_id=?", (request_id,)).fetchone()
            if op:
                return op["name"]
            if action.startswith("delete") and self._fault(db, spec, "forbidden"):
                raise ProviderError("forbidden", "Simulator denied deletion (403)")
            name = "operation-" + str(uuid.uuid4())
            target = None
            if action != "insert":
                kind = "instances" if action == "delete-vm" else "disks"
                found = db.execute("SELECT body FROM inventory WHERE project=? AND zone=? AND name=? AND kind=?",
                                   (*self.key(spec), kind)).fetchone()
                target = json.loads(found[0])["id"] if found else None
            db.execute("INSERT INTO ops VALUES(?,?,?,?,?,NULL)", (request_id, name, action, canonical(spec), target))
            lost = self._fault(db, spec, "timeout")
            if lost:
                db.execute("DELETE FROM faults WHERE allocation=? AND event='timeout'", (spec["allocation"],))
        if lost:
            raise ProviderError("timeout", "Provider accepted operation, response lost")
        return name

    def poll(self, spec, name, request_id):
        with transaction(self.path) as db:
            op = db.execute("SELECT * FROM ops WHERE name=? AND request_id=?", (name, request_id)).fetchone()
            if not op or op["spec"] != canonical(spec):
                raise ProviderError("unknown-operation", "Cannot confirm operation identity")
            if op["result"]:
                return json.loads(op["result"])
            action = op["action"]
            key = self.key(spec)
            target = None
            failure = None
            if action == "insert":
                if self._fault(db, spec, "capacity"):
                    failure = "capacity"
                elif db.execute("SELECT 1 FROM inventory WHERE project=? AND zone=? AND name=?", key).fetchone():
                    failure = "name-conflict"
                else:
                    vm, disk = self._objects(spec)
                    for kind, body in (("instances", vm), ("disks", disk)):
                        db.execute("INSERT INTO inventory VALUES(?,?,?,?,?)", (*key, kind, canonical(body)))
                    target = vm["id"]
            else:
                kind = "instances" if action == "delete-vm" else "disks"
                target = op["target"]
                db.execute("""DELETE FROM inventory WHERE project=? AND zone=? AND name=? AND kind=?
                              AND json_extract(body,'$.id')=?""", (*key, kind, target))
            result = dict(done=True, error=failure, target_id=target)
            db.execute("UPDATE ops SET result=? WHERE name=?", (canonical(result), name))
            return result

    @staticmethod
    def _objects(spec):
        serial = uuid.UUID(spec["allocation"]).int
        base = dict(name=spec["name"], zone=spec["zone"], labels=labels(spec))
        tier = spec["network"]["tier"].upper()
        family = spec["network"]["family"]
        nic = dict(stackType=stack(family))
        if family != "ipv6":
            nic["accessConfigs"] = [dict(networkTier=tier, natIP=f"192.0.2.{1 + serial % 254}")]
        if family != "ipv4":
            nic["ipv6AccessConfigs"] = [dict(networkTier=tier, externalIpv6=f"2001:db8::{1 + serial % 65534:x}")]
        vm = dict(**base, id=str(serial >> 65), status="RUNNING", networkInterfaces=[nic])
        return vm, dict(**base, id=str(serial >> 64))

    def fault(self, spec, event, enabled=True):
        with transaction(self.path) as db:
            if enabled:
                db.execute("INSERT OR IGNORE INTO faults VALUES(?,?)", (spec["allocation"], event))
            else:
                db.execute("DELETE FROM faults WHERE allocation=? AND event=?", (spec["allocation"], event))

    @staticmethod
    def _fault(db, spec, event):
        return db.execute("SELECT 1 FROM faults WHERE allocation=? AND event=?",
                          (spec["allocation"], event)).fetchone()
