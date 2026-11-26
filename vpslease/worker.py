import fcntl
import json
import logging
import sqlite3
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from .common import instant, stamp
from .db import transaction
from .provider import owned, ProviderError, resource_view

# Compute Engine guarantees visibility of completed operations for at least an hour.
OPERATION_RETENTION_SECONDS = 3600
MAX_CONCURRENT_BATCHES = 4


class Worker:
    def __init__(self, service):
        self.service = service
        self.provider = service.provider

    @contextmanager
    def _locked(self):
        ledger = Path(self.service.path).resolve()
        # Only the worker owns operation transitions, including across service processes.
        with ledger.with_name(ledger.name + ".reconcile.lock").open("ab") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True

    def tick(self):
        with self._locked() as acquired:
            if not acquired:
                return
            batches = self._batches()
            if len(batches) <= 1:
                self._reconcile_batch(next(iter(batches.values()), ()))
                return
            with ThreadPoolExecutor(max_workers=MAX_CONCURRENT_BATCHES) as pool:
                list(pool.map(self._reconcile_batch, batches.values()))

    def _batches(self):
        with transaction(self.service.path, False) as db:
            rows = db.execute(
                """SELECT l.owner,l.id,CASE WHEN g.mode='all_or_cleanup' THEN l.gid END
                   FROM leases l LEFT JOIN groups_ g ON l.owner=g.owner AND l.gid=g.id
                   WHERE l.phase!='deleted' ORDER BY l.rowid"""
            ).fetchall()
        batches = {}
        for owner, key, rollback_group in rows:
            # One member can trigger rollback before the next member advances.
            batch_id = (owner, "group", rollback_group) if rollback_group else (owner, "lease", key)
            batches.setdefault(batch_id, []).append((owner, key))
        return batches

    def _reconcile_batch(self, keys, stop=None):
        for owner, key in keys:
            if stop is not None and stop.is_set():
                return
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
                if row["phase"] == "requested":
                    self.service.change(db, row, "allocating", when)
                    row = self.service._row(db, owner, key)
                spec = json.loads(row["spec"])
                try:
                    self._step(db, row, spec, when)
                except ProviderError as exc:
                    phase = row["phase"]
                    if phase == "resource_ready":
                        phase = "allocating"
                    if phase != "deleting" and not exc.body["retryable"]:
                        phase = "failed"
                    changed = self.service.change(db, row, phase, when, error=exc.body)
                    if changed and phase == "failed":
                        self.service.cascade(db, row, when)

    def run(self, stop, interval):
        while not stop.is_set():
            try:
                with self._locked() as acquired:
                    if acquired:
                        self._run_batches(stop, interval)
            except Exception:
                logging.exception("Reconciliation pass interrupted")
            stop.wait(interval)

    def _run_batches(self, stop, interval):
        active = {}
        queue = OrderedDict()
        with ThreadPoolExecutor(max_workers=MAX_CONCURRENT_BATCHES) as pool:
            while not stop.is_set():
                for key, job in tuple(active.items()):
                    if job.done():
                        del active[key]
                        try:
                            job.result()
                        except Exception:
                            logging.exception("Lease reconciliation interrupted")
                try:
                    batches = self._batches()
                except sqlite3.OperationalError:
                    logging.exception("Could not list leases for reconciliation")
                    stop.wait(interval)
                    continue
                for key in tuple(queue):
                    if key not in batches:
                        del queue[key]
                for key in batches:
                    queue.setdefault(key, None)
                for key in tuple(queue):
                    if len(active) >= MAX_CONCURRENT_BATCHES or stop.is_set():
                        break
                    if key not in active:
                        active[key] = pool.submit(self._reconcile_batch, batches[key], stop)
                        queue.move_to_end(key)
                stop.wait(interval)

    def _operation(self, db, row, action):
        return db.execute(
            "SELECT * FROM operations WHERE owner=? AND lease=? AND action=?",
            (row["owner"], row["id"], action),
        ).fetchone()

    @staticmethod
    def _provider_call(db, call, *args):
        # Flush operation evidence before crossing the provider boundary. The worker
        # lock stays held, so API clients can record new intents without starting
        # a second reconciliation. Status writes compare the original revision.
        db.commit()
        try:
            return call(*args)
        finally:
            db.execute("BEGIN IMMEDIATE")

    def _advance(self, db, spec, op):
        rid = op["request_id"]
        if op["state"] == "planned":
            db.execute("INSERT OR REPLACE INTO dispatches VALUES(?,?)", (rid, stamp(self.service.now())))
            db.execute("UPDATE operations SET state='sending' WHERE request_id=?", (rid,))
        if op["state"] in ("planned", "sending"):
            # _provider_call commits the sending marker even on the first attempt.
            name = self._provider_call(db, self.provider.find_operation, spec, op["action"], rid)
            if name is None:
                if op["action"] == "insert":
                    vm = self._provider_call(db, self.provider.get, spec, "instances")
                    if vm:
                        actual = owned(spec, vm, None)
                        db.execute(
                            "UPDATE operations SET state='done',target_id=? WHERE request_id=?", (actual, rid)
                        )
                        return False
                if self.service.config["provider"] == "gce" and op["action"] == "insert":
                    first = db.execute("SELECT started FROM dispatches WHERE request_id=?", (rid,)).fetchone()
                    if (
                        not first
                        or (self.service.now() - instant(first["started"])).total_seconds()
                        >= OPERATION_RETENTION_SECONDS
                    ):
                        raise ProviderError(
                            "uncertain-dispatch", "Old unconfirmed dispatch needs provider reconciliation"
                        )
                try:
                    name = self._provider_call(db, self.provider.submit, spec, op["action"], rid)
                except ProviderError as exc:
                    if op["action"] != "insert" and exc.body["code"] in ("google-401", "google-403"):
                        db.execute("UPDATE operations SET state='planned' WHERE request_id=?", (rid,))
                    elif not exc.body["retryable"]:
                        db.execute("UPDATE operations SET state='error' WHERE request_id=?", (rid,))
                    raise
            db.execute("UPDATE operations SET state='pending',operation=? WHERE request_id=?", (name, rid))
        elif op["state"] == "pending":
            result = self._provider_call(db, self.provider.poll, spec, op["operation"], rid, op["action"])
            if result["done"]:
                state = "error" if result["error"] else "done"
                db.execute(
                    "UPDATE operations SET state=?,target_id=? WHERE request_id=?",
                    (state, result.get("target_id"), rid),
                )
                if result["error"]:
                    raise ProviderError(
                        "operation-failed", "Provider operation failed: " + result["error"], False
                    )
        return op["state"] in ("done", "error")

    def _inventory(self, db, row, spec, kind, expected=None):
        try:
            item = self._provider_call(db, self.provider.get, spec, kind)
        except ProviderError as exc:
            if row["phase"] == "deleting" or not exc.body["retryable"]:
                raise
            raise ProviderError(
                "observation-unavailable", f"Cannot read {kind} from provider ({exc.body['code']})"
            ) from exc
        if item is not None:
            column = "vm_id" if kind == "instances" else "disk_id"
            actual = owned(spec, item, row[column] or expected)
            if not row[column]:
                db.execute(
                    f"UPDATE leases SET {column}=? WHERE owner=? AND id=?", (actual, row["owner"], row["id"])
                )
        return item

    def _step(self, db, row, spec, when):
        phase = row["phase"]
        change = self.service.change
        if phase in ("failed", "preempted"):
            return
        insert = self._operation(db, row, "insert")
        if phase == "deleting" and insert["state"] == "planned":
            # No submit can have run before the sending marker committed.
            change(db, row, "deleted", when)
            return
        if not self._advance(db, spec, insert):
            return
        if phase == "deleting":
            self._release(db, row, spec, insert, when)
            return
        if insert["state"] == "error":
            raise ProviderError("insert-failed", "Insert operation ended with an error", False)
        vm = self._inventory(db, row, spec, "instances", insert["target_id"])
        if vm is None or vm["status"] == "TERMINATED":
            lost = "preempted" if spec["market"] == "spot" else "failed"
            message = "Provider reports VM absent" if vm is None else "Provider reports VM TERMINATED"
            if change(
                db,
                row,
                lost,
                when,
                error=dict(code="instance-lost", message=message, retryable=False),
            ):
                self.service.cascade(db, row, when)
            return
        disk = self._inventory(db, row, spec, "disks")
        view = resource_view(spec, vm) if disk else None
        if view:
            change(db, row, "resource_ready", when, resource=view)
        else:
            change(
                db,
                row,
                "allocating",
                when,
                error=dict(
                    code="not-ready",
                    message="Waiting for running VM, disk and requested external network",
                    retryable=True,
                ),
            )

    def _release(self, db, row, spec, insert, when):
        for kind, action in (("instances", "delete-vm"), ("disks", "delete-disk")):
            op = self._operation(db, row, action)
            if op["state"] == "sending":
                recovered = self._provider_call(db, self.provider.find_operation, spec, action, op["request_id"])
                if recovered:
                    db.execute(
                        "UPDATE operations SET state='pending',operation=? WHERE request_id=?",
                        (recovered, op["request_id"]),
                    )
                    return
            if op["state"] == "pending":
                self._advance(db, spec, op)
                return
            item = self._inventory(db, row, spec, kind, insert["target_id"] if kind == "instances" else None)
            if item is not None:
                if kind == "instances":
                    self._check_attachments(spec, item)
                if op["state"] == "error":
                    db.execute(
                        "INSERT INTO previous_attempts VALUES(?,?,?,?,?,?,?)",
                        (
                            op["request_id"],
                            row["owner"],
                            row["id"],
                            action,
                            op["operation"],
                            op["target_id"],
                            "error",
                        ),
                    )
                    db.execute(
                        """UPDATE operations SET request_id=?,state='planned',operation=NULL,target_id=NULL
                                  WHERE request_id=?""",
                        (str(uuid.uuid4()), op["request_id"]),
                    )
                    return
                if op["state"] == "done":
                    raise ProviderError("cleanup-unconfirmed", "Provider still reports the recorded resource")
                self._advance(db, spec, op)
                return
        self.service.change(db, row, "deleted", when)

    @staticmethod
    def _check_attachments(spec, vm):
        disk = f"projects/{spec['project']}/zones/{spec['zone']}/disks/{spec['name']}"
        for attached in vm.get("disks", []):
            source = attached.get("source", "").split("/compute/v1/")[-1]
            if source != disk or attached.get("autoDelete"):
                raise ProviderError(
                    "unexpected-disk", "VM disk attachments differ from the recorded boot disk"
                )
