import json
import logging

from .common import instant, stamp
from .db import transaction
from .provider import owned, ProviderError, resource_view


class Worker:
    def __init__(self, service):
        self.service = service
        self.provider = service.provider

    def tick(self):
        with transaction(self.service.path, False) as db:
            keys = db.execute("SELECT owner,id FROM leases WHERE phase!='deleted' ORDER BY rowid").fetchall()
        for owner, key in keys:
            with transaction(self.service.path) as db:
                row = self.service._row(db, owner, key)
                now = self.service.now()
                when = stamp(now)
                if row["phase"] == "deleted":
                    continue
                if row["deadline"] and instant(row["deadline"]) <= now and row["phase"] != "deleting":
                    self.service.change(db, row, "deleting", when)
                    self.service.cascade(db, row, when)
                    continue
                spec = json.loads(row["spec"])
                try:
                    self._step(db, row, spec, when)
                except ProviderError as exc:
                    phase = row["phase"]
                    if phase == "resource_ready":
                        phase = "allocating"
                    if phase != "deleting" and not exc.body["retryable"]:
                        phase = "failed"
                    self.service.change(db, row, phase, when, error=exc.body)
                    if phase == "failed":
                        self.service.cascade(db, row, when)

    def run(self, stop, interval):
        while not stop.is_set():
            try:
                self.tick()
            except Exception:
                logging.exception("Reconciliation pass interrupted")
            stop.wait(interval)

    def _operation(self, db, row, action):
        return db.execute("SELECT * FROM operations WHERE owner=? AND lease=? AND action=?",
                          (row["owner"], row["id"], action)).fetchone()

    def _advance(self, db, spec, op):
        # Commit a sending marker one pass BEFORE crossing the provider boundary.
        rid = op["request_id"]
        if op["state"] == "planned":
            db.execute("UPDATE operations SET state='sending' WHERE request_id=?", (rid,))
        elif op["state"] == "sending":
            name = self.provider.submit(spec, op["action"], rid)
            db.execute("UPDATE operations SET state='pending',operation=? WHERE request_id=?", (name, rid))
        elif op["state"] == "pending":
            result = self.provider.poll(spec, op["operation"], rid)
            if result["done"]:
                state = "error" if result["error"] else "done"
                db.execute("UPDATE operations SET state=?,target_id=? WHERE request_id=?",
                           (state, result.get("target_id"), rid))
                if result["error"]:
                    raise ProviderError("operation-failed", "Provider operation failed: " + result["error"], False)
        return op["state"] in ("done", "error")

    def _inventory(self, db, row, spec, kind, expected=None):
        item = self.provider.get(spec, kind)
        if item is not None:
            column = "vm_id" if kind == "instances" else "disk_id"
            actual = owned(spec, item, row[column] or expected)
            if not row[column]:
                db.execute(f"UPDATE leases SET {column}=? WHERE owner=? AND id=?", (actual, row["owner"], row["id"]))
        return item

    def _step(self, db, row, spec, when):
        phase = row["phase"]
        change = self.service.change
        if phase in ("failed", "preempted"):
            return
        insert = self._operation(db, row, "insert")
        if phase == "requested":
            change(db, row, "allocating", when)
            return
        if phase == "deleting" and insert["state"] == "planned":
            # No submit can have run before the sending marker committed.
            change(db, row, "deleted", when)
            return
        if not self._advance(db, spec, insert):
            return
        if phase == "deleting":
            for kind, action in (("instances", "delete-vm"), ("disks", "delete-disk")):
                op = self._operation(db, row, action)
                if op["state"] == "pending":
                    self._advance(db, spec, op)
                    return
                item = self._inventory(db, row, spec, kind, insert["target_id"] if kind == "instances" else None)
                if item is not None:
                    if op["state"] in ("done", "error"):
                        raise ProviderError("cleanup-unconfirmed", "Provider still reports the recorded resource")
                    self._advance(db, spec, op)
                    return
            change(db, row, "deleted", when)
            return
        if insert["state"] == "error":
            raise ProviderError("insert-failed", "Insert operation ended with an error", False)
        vm = self._inventory(db, row, spec, "instances", insert["target_id"])
        disk = self._inventory(db, row, spec, "disks")
        if vm is None or vm["status"] == "TERMINATED":
            lost = "preempted" if spec["market"] == "spot" else "failed"
            change(db, row, lost, when, error=dict(code="instance-lost", message="VM absent or terminated", retryable=False))
            self.service.cascade(db, row, when)
            return
        view = resource_view(spec, vm) if disk else None
        if view:
            change(db, row, "resource_ready", when, resource=view)
        else:
            change(db, row, "allocating", when, error=dict(code="not-ready", message="Waiting for running VM, disk and requested external network", retryable=True))
