import copy
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from vpslease.common import Problem, canonical, stamp, utc, validate
from vpslease.db import transaction
from vpslease.service import Service
from vpslease.simulator import Simulator
from vpslease.worker import Worker


def uid():
    return str(uuid4())


class Lifecycle(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.cfg = json.loads(Path("examples/simulator.json").read_text())
        self.now = utc()
        self.restart()
        self.key = uid()
        self.req = dict(
            geo=dict(country="DE", region="europe-west3"),
            purpose="test",
            market="spot",
            machine_type="e2-micro",
            template_id="ubuntu-ci-v1",
            network=dict(family="dual", tier="standard"),
        )
        self.put = lambda: self.s.put("lab", self.key, self.req)
        self.get = lambda: self.s.get("lab", self.key)

    def restart(self):
        self.p = Simulator(self.root / "provider.sqlite")
        self.s = Service(self.root / "service.sqlite", self.cfg, self.p, lambda: self.now)
        self.w = Worker(self.s)

    def spec(self, key=None):
        with transaction(self.s.path) as db:
            return json.loads(self.s._row(db, "lab", key or self.key)["spec"])

    def ticks(self, count=15):
        for _ in range(count):
            self.w.tick()

    def wait_for(self, predicate):
        deadline = time.monotonic() + 4
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail("Reconciliation did not reach the expected state")
            time.sleep(0.02)

    def phase(self, phase):
        view = self.get()
        validate("LeaseStatus", view)
        self.assertEqual(view["phase"], phase, view)
        return view

    def test_project_can_bound_exit_without_client_expiry(self):
        self.cfg["projects"]["spotbridge2"]["default_ttl_seconds"] = 30
        request = {**self.req, "purpose": "exit", "template_id": "mvpn-exit-v1"}
        self.s.put("spotbridge2", self.key, request)
        self.ticks()
        self.assertEqual(self.s.get("spotbridge2", self.key)["phase"], "resource_ready")
        self.now += timedelta(seconds=31)
        self.ticks()
        view = self.s.get("spotbridge2", self.key)
        self.assertEqual(view["phase"], "deleted")
        self.assertEqual(view["request"], request)

    def group(self, mode):
        keys = [uid(), uid()]
        req = dict(
            mode=mode,
            members=[
                dict(lease_id=k, request={**self.req, "market": m})
                for k, m in zip(keys, ["spot", "standard"])
            ],
        )
        return keys, req

    def test_concurrent_retries_and_restart_ready(self):
        with ThreadPoolExecutor(8) as pool:
            views = list(pool.map(lambda _: self.put(), range(16)))
        self.assertTrue(all(v == views[0] for v in views))
        self.p.fault(self.spec(), "timeout")
        self.w.tick()
        self.restart()
        self.ticks()
        view = self.phase("resource_ready")
        self.assertEqual(set(view["resource"]["addresses"]), {"ipv4", "ipv6"})
        self.assertEqual(self.put(), view)
        self.assertEqual(self.s.list("lab")["items"], [view])
        with transaction(self.p.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM ops").fetchone()[0], 1)

    def test_delete_during_provider_submit_preserves_operation_and_serializes_workers(self):
        self.put()
        calls = []
        requested, respond = threading.Event(), threading.Event()
        original = self.p.submit

        def delayed_submit(spec, action, request_id):
            with transaction(self.s.path, False) as db:
                evidence = db.execute(
                    "SELECT state,started FROM operations JOIN dispatches USING(request_id) WHERE request_id=?",
                    (request_id,),
                ).fetchone()
            self.assertEqual(evidence["state"], "sending")
            self.assertTrue(evidence["started"])
            calls.append((action, request_id))
            requested.set()
            self.assertTrue(respond.wait(6))
            return original(spec, action, request_id)

        with patch.object(self.p, "submit", side_effect=delayed_submit), ThreadPoolExecutor(3) as pool:
            in_flight = pool.submit(self.w.tick)
            try:
                self.assertTrue(requested.wait(2))
                second_worker = Worker(self.s)
                pool.submit(second_worker.tick).result(timeout=2)
                self.assertEqual(len(calls), 1)
                cancelled = pool.submit(self.s.delete, "lab", self.key).result(timeout=2)
                self.assertEqual(cancelled["phase"], "deleting")
            finally:
                respond.set()
            in_flight.result(timeout=2)
        with transaction(self.s.path, False) as db:
            op = db.execute("SELECT * FROM operations WHERE lease=? AND action='insert'", (self.key,)).fetchone()
        self.assertEqual(op["state"], "pending")
        self.assertTrue(op["operation"])
        self.assertEqual(calls, [("insert", op["request_id"])])
        self.restart()
        self.ticks()
        self.phase("deleted")
        spec = self.spec()
        self.assertIsNone(self.p.get(spec, "instances"))
        self.assertIsNone(self.p.get(spec, "disks"))

    def test_slow_inventory_allows_independent_insert_and_delete_in_same_pass(self):
        self.put()
        request = {**self.req, "purpose": "exit", "template_id": "mvpn-exit-v1"}
        remove, create = uid(), uid()
        self.s.put("spotbridge2", remove, request)
        self.ticks()
        self.s.delete("spotbridge2", remove)
        self.s.put("spotbridge2", create, request)

        requested, respond = threading.Event(), threading.Event()
        dispatched = {"insert": threading.Event(), "delete-vm": threading.Event()}
        original_get, original_submit = self.p.get, self.p.submit

        def delayed_get(spec, kind):
            if spec["lease"] == self.key:
                requested.set()
                self.assertTrue(respond.wait(8))
            return original_get(spec, kind)

        def record_submit(spec, action, request_id):
            operation = original_submit(spec, action, request_id)
            if (spec["lease"], action) in ((remove, "delete-vm"), (create, "insert")):
                dispatched[action].set()
            return operation

        with (
            patch.object(self.p, "get", side_effect=delayed_get),
            patch.object(self.p, "submit", side_effect=record_submit),
            ThreadPoolExecutor(1) as pool,
        ):
            in_flight = pool.submit(self.w.tick)
            try:
                self.assertTrue(requested.wait(2))
                for action, accepted in dispatched.items():
                    self.assertTrue(accepted.wait(2), action)
                self.assertFalse(in_flight.done())
            finally:
                respond.set()
            in_flight.result(timeout=2)
        self.ticks()
        self.phase("resource_ready")
        self.assertEqual(self.s.get("spotbridge2", create)["phase"], "resource_ready")
        released = self.s.get("spotbridge2", remove)
        self.assertEqual(released["phase"], "deleted")
        self.assertFalse(released["cleanup_pending"])

    def test_run_confirms_other_leases_before_slow_read_and_holds_lock_during_shutdown(self):
        self.put()
        request = {**self.req, "purpose": "exit", "template_id": "mvpn-exit-v1"}
        remove, create, after_stop = uid(), uid(), uid()
        self.s.put("spotbridge2", remove, request)
        self.ticks()

        started, respond, stop = threading.Event(), threading.Event(), threading.Event()
        fail_scan, scan_failed = threading.Event(), threading.Event()
        original_get = self.p.get
        original_batches = self.w._batches

        def delayed_get(spec, kind):
            if spec["lease"] == self.key:
                started.set()
                self.assertTrue(respond.wait(8))
            return original_get(spec, kind)

        def scan():
            if fail_scan.is_set() and not scan_failed.is_set():
                scan_failed.set()
                raise sqlite3.OperationalError("database is locked")
            return original_batches()

        with (
            patch.object(self.p, "get", side_effect=delayed_get),
            patch.object(self.w, "_batches", side_effect=scan),
            patch("vpslease.worker.logging.exception") as errors,
            ThreadPoolExecutor(2) as pool,
        ):
            worker = pool.submit(self.w.run, stop, 0.025)
            try:
                self.assertTrue(started.wait(2))
                fail_scan.set()
                self.assertTrue(scan_failed.wait(2))
                self.s.delete("spotbridge2", remove)
                self.s.delete("spotbridge2", remove)
                self.s.put("spotbridge2", create, request)
                self.wait_for(lambda: self.s.get("spotbridge2", remove)["phase"] == "deleted")
                self.wait_for(lambda: self.s.get("spotbridge2", create)["phase"] == "resource_ready")
                with transaction(self.s.path, False) as db:
                    spec = json.loads(self.s._row(db, "spotbridge2", remove)["spec"])
                for kind in ("instances", "disks"):
                    self.assertIsNone(self.p.get(spec, kind))
                with transaction(self.p.path, False) as db:
                    actions = db.execute(
                        "SELECT action FROM ops WHERE json_extract(spec,'$.lease')=? ORDER BY action", (remove,),
                    ).fetchall()
                self.assertEqual([row[0] for row in actions], ["delete-disk", "delete-vm", "insert"])
                self.assertFalse(self.s.get("spotbridge2", remove)["cleanup_pending"])
                self.assertFalse(respond.is_set())

                stop.set()
                self.s.put("spotbridge2", after_stop, request)
                pool.submit(Worker(self.s).tick).result(timeout=2)
                self.assertFalse(worker.done())
                self.assertEqual(self.s.get("spotbridge2", after_stop)["phase"], "requested")
            finally:
                stop.set()
                respond.set()
            worker.result(timeout=2)
            errors.assert_called_once_with("Could not list leases for reconciliation")
        self.restart()
        self.ticks()
        self.assertEqual(self.s.get("spotbridge2", after_stop)["phase"], "resource_ready")

    def test_run_visits_all_leases_when_there_are_more_than_four_batches(self):
        keys = [uid() for _ in range(6)]
        for key in keys:
            self.s.put("lab", key, self.req)
        stop = threading.Event()
        with ThreadPoolExecutor(1) as pool:
            worker = pool.submit(self.w.run, stop, 0.025)
            try:
                self.wait_for(lambda: all(self.s.get("lab", key)["phase"] == "resource_ready" for key in keys))
            finally:
                stop.set()
            worker.result(timeout=2)

    def test_delete_during_ambiguous_insert(self):
        self.put()
        spec = self.spec()
        self.p.fault(spec, "timeout")
        self.w.tick()
        self.assertIsNone(self.p.get(spec, "instances"))
        self.s.delete("lab", self.key)
        self.restart()
        self.ticks()
        final = self.phase("deleted")
        self.assertEqual(self.s.delete("lab", self.key), final)
        self.assertEqual(self.put(), final)
        self.assertIsNone(self.p.get(spec, "instances"))
        self.assertIsNone(self.p.get(spec, "disks"))
        with transaction(self.s.path) as db:
            rows = list(db.execute("SELECT * FROM operations"))
        self.assertEqual(len({r["operation"] for r in rows}), 3)
        self.assertTrue(all(r["state"] == "done" for r in rows))

    def test_forbidden_quota_expiry_and_restart(self):
        self.cfg["projects"]["lab"]["quota"] = 1
        self.req["market"] = "standard"
        self.req["expires_at"] = stamp(self.now + timedelta(seconds=2))
        self.put()
        self.ticks()
        self.phase("resource_ready")
        self.now += timedelta(seconds=3)
        spec = self.spec()
        self.p.fault(spec, "forbidden")
        self.ticks(5)
        self.assertEqual(self.phase("deleting")["error"]["code"], "forbidden")
        with self.assertRaises(Problem):
            self.s.put("lab", uid(), self.req)
        self.restart()
        self.p.fault(spec, "forbidden", False)
        self.ticks()
        self.assertFalse(self.phase("deleted")["cleanup_pending"])

    def test_ownership_and_same_name_in_other_zone(self):
        self.put()
        self.ticks()
        spec = self.spec()
        foreign = self.p.get(spec, "instances")
        old = copy.deepcopy(foreign)
        foreign["id"] = str(int(foreign["id"]) + 1)
        key = self.p.key(spec)
        with transaction(self.p.path) as db:
            db.execute("UPDATE inventory SET body=? WHERE kind='instances'", (canonical(foreign),))
            db.execute(
                "INSERT INTO inventory VALUES(?,?,?,?,?)",
                (key[0], "europe-west3-b", key[2], "instances", canonical(old)),
            )
            db.execute("INSERT INTO inventory VALUES(?,?,?,?,?)", (*key, "firewall", "{}"))
        self.s.delete("lab", self.key)
        self.ticks()
        self.assertEqual(self.phase("deleting")["error"]["code"], "ownership-mismatch")
        self.assertEqual(self.p.get(spec, "instances"), foreign)
        with transaction(self.p.path) as db:
            db.execute(
                "UPDATE inventory SET body=? WHERE zone=? AND kind='instances'", (canonical(old), key[1])
            )
        self.ticks()
        self.phase("deleted")
        self.assertEqual(self.p.get({**spec, "zone": "europe-west3-b"}, "instances"), old)
        self.assertEqual(self.p.get(spec, "firewall"), {})

    def test_partial_group_preemption_and_foreign_tenant(self):
        keys, req = self.group("partial")
        self.s.put("lab", self.key, req, True)
        self.p.fault(self.spec(keys[1]), "capacity")
        self.ticks()
        view = self.s.get("lab", self.key, True)
        validate("GroupStatus", view)
        self.assertEqual([v["phase"] for v in view["members"]], ["resource_ready", "failed"])
        self.assertEqual(view["phase"], "partial")
        spec = self.spec(keys[0])
        with transaction(self.p.path) as db:
            db.execute(
                "DELETE FROM inventory WHERE project=? AND zone=? AND name=? AND kind='instances'",
                self.p.key(spec),
            )
        self.w.tick()
        self.assertEqual(self.s.get("lab", keys[0])["phase"], "preempted")
        with self.assertRaises(Problem):
            self.s.get("spotbridge2", keys[0])
        foreign = self.s.put(
            "spotbridge2", keys[0], {**self.req, "purpose": "exit", "template_id": "mvpn-exit-v1"}
        )
        self.s.delete("lab", self.key, True)
        self.ticks()
        self.assertEqual(self.s.get("lab", self.key, True)["phase"], "deleted")
        self.assertEqual(self.s.get("spotbridge2", foreign["lease_id"])["phase"], "resource_ready")

    def test_all_or_cleanup_rollback_and_atomic_membership(self):
        keys, req = self.group("all_or_cleanup")
        self.s.put("lab", keys[1], self.req)
        with self.assertRaises(Problem):
            self.s.put("lab", self.key, req, True)
        self.assertEqual(len(self.s.list("lab")["items"]), 1)
        self.assertFalse(self.s.list("lab", True)["items"])
        req["members"][1]["lease_id"] = uid()
        self.s.put("lab", self.key, req, True)
        self.p.fault(self.spec(keys[0]), "capacity")
        self.ticks(25)
        self.assertEqual(self.s.get("lab", self.key, True)["phase"], "deleted")
        self.assertEqual(self.s.get("lab", keys[1])["phase"], "resource_ready")
        with transaction(self.s.path, False) as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM lease_history WHERE owner=? AND lease=? AND phase='resource_ready'",
                ("lab", req["members"][1]["lease_id"]),
            ).fetchone())

    def test_tombstone_and_changed_intent(self):
        view = self.s.delete("lab", self.key)
        self.assertEqual(self.put(), view)
        clean = self.s.delete("lab", uid(), True)
        validate("GroupStatus", clean)
        self.key = uid()
        self.put()
        self.req["market"] = "standard"
        with self.assertRaises(Problem) as cm:
            self.put()
        self.assertEqual(cm.exception.status, 409)

    def test_readiness_requires_tier_addresses_and_running(self):
        self.put()
        self.ticks()
        spec = self.spec()
        vm = self.p.get(spec, "instances")
        for changed in (
            {"status": "PROVISIONING"},
            {"networkInterfaces": []},
            {
                "networkInterfaces": [
                    {"stackType": "IPV4_IPV6", "ipv6AccessConfigs": [{"networkTier": "PREMIUM"}]}
                ]
            },
        ):
            with transaction(self.p.path) as db:
                db.execute(
                    "UPDATE inventory SET body=? WHERE kind='instances'", (canonical({**vm, **changed}),)
                )
            self.w.tick()
            self.phase("allocating")

    def test_catalog_plans_budget_and_binding(self):
        query = dict(
            purpose="test",
            strategy="lowest_cost",
            count=2,
            allowed_markets=["standard", "spot"],
            network=self.req["network"],
            allowed_locations=[self.req["geo"]],
            template_id=self.req["template_id"],
            min_ram_mib=2048,
            architecture="x86_64",
            duration_hours=2,
            egress_gib=1,
        )
        view = self.s.plan("lab", query)
        validate("PlanView", view)
        self.assertTrue(view["complete"])
        self.assertEqual(view["candidates"][0]["request"]["market"], "spot")
        self.assertEqual(view["candidates"][0]["request"]["machine_type"], "e2-small")
        req = view["candidates"][0]["request"]
        with self.assertRaises(Problem):
            self.s.put("lab", uid(), req)
        keys, group = self.group("partial")
        for m in group["members"]:
            m["request"] = req
        gid = uid()
        self.s.put("lab", gid, group, True)
        self.now += timedelta(hours=1)
        self.s.put("lab", gid, group, True)
        with self.assertRaisesRegex(Problem, "Plan expired"):
            self.s.put(
                "lab", uid(), {**group, "members": [{**m, "lease_id": uid()} for m in group["members"]]}, True
            )
        del query["egress_gib"]
        incomplete = self.s.plan("lab", query)
        self.assertFalse(incomplete["complete"])
        self.assertNotIn("group_total", incomplete["candidates"][0])
        for m in group["members"]:
            m.update(lease_id=uid(), request=incomplete["candidates"][0]["request"])
        self.s.put("lab", uid(), group, True)
        for m in group["members"]:
            period = self.spec(m["lease_id"])["estimate"]["period"]
            self.assertIsNone(period["egress_gib"])
            self.assertIsNone(period["total_usd"])
        with transaction(self.s.path) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM plan_usage WHERE id=?", (view["plan_id"],)).fetchone())
            # A plan created by the previous server version has no usage row.
            db.execute("DELETE FROM plan_usage WHERE id=?", (incomplete["plan_id"],))
        for m in group["members"]:
            m.update(lease_id=uid(), request=incomplete["candidates"][0]["request"])
        self.s.put("lab", uid(), group, True)
        for m in group["members"]:
            self.assertNotIn("period", self.spec(m["lease_id"])["estimate"])
        self.cfg["projects"]["lab"]["max_hourly_usd"] = "0.001"
        with self.assertRaisesRegex(Problem, "Hourly"):
            self.put()
        self.assertFalse(self.s.options("spotbridge2", {"purpose": "test"})["options"])

    def test_validation_and_policy(self):
        for change in (
            {"startup_script": "bad"},
            {"network": {"tier": "PREMIUM", "family": "ipv4"}},
            {"expires_at": "today"},
            {"geo": {"country": "US", "region": "europe-west3"}},
            {"template_id": "mvpn-exit-v1"},
            {"bootstrap_ref": "echo hello"},
        ):
            with self.assertRaises(Problem):
                self.s.put("lab", self.key, {**self.req, **change})

    def test_concurrent_quota(self):
        self.cfg["projects"]["lab"]["quota"] = 2

        def create(_):
            try:
                self.s.put("lab", uid(), self.req)
                return True
            except Problem as e:
                self.assertEqual(e.body["code"], "quota-exceeded")
                return False

        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(sum(pool.map(create, range(12))), 2)

    def test_external_disk_blocks_vm_deletion(self):
        self.put()
        self.ticks()
        spec = self.spec()
        vm = self.p.get(spec, "instances")
        vm["disks"] = [dict(source="projects/other/zones/europe-west3-a/disks/shared", autoDelete=True)]
        with transaction(self.p.path) as db:
            db.execute("UPDATE inventory SET body=? WHERE kind='instances'", (canonical(vm),))
        self.s.delete("lab", self.key)
        self.ticks()
        self.assertEqual(self.phase("deleting")["error"]["code"], "unexpected-disk")
        self.assertEqual(self.p.get(spec, "instances"), vm)
        self.assertIsNotNone(self.p.get(spec, "disks"))

    def test_group_unknown_delete_and_owner_cursor(self):
        _, group = self.group("partial")
        deleted = self.s.delete("lab", self.key, True)
        self.assertEqual(self.s.put("lab", self.key, group, True), deleted)
        self.assertEqual(self.s.list("lab")["items"], [])
        self.s.put("lab", uid(), group, True)
        first = self.s.list("lab", limit=1)
        second = self.s.list("lab", cursor=first["next_cursor"], limit=1)
        self.assertNotEqual(first["items"][0]["lease_id"], second["items"][0]["lease_id"])
        self.assertIsNone(second["next_cursor"])
        self.assertEqual(self.s.list("spotbridge2", cursor=first["next_cursor"])["items"], [])

    def test_post_ready_preemption_cleans_all_or_cleanup(self):
        keys, group = self.group("all_or_cleanup")
        self.s.put("lab", self.key, group, True)
        self.ticks()
        self.assertEqual(self.s.get("lab", self.key, True)["phase"], "ready")
        with transaction(self.p.path) as db:
            db.execute(
                "DELETE FROM inventory WHERE project=? AND zone=? AND name=? AND kind='instances'",
                self.p.key(self.spec(keys[0])),
            )
        self.ticks(22)
        self.assertEqual(self.s.get("lab", self.key, True)["phase"], "deleted")
        for key in keys:
            self.assertIsNone(self.p.get(self.spec(key), "disks"))

    def test_plan_adds_one_image_transfer_per_vm_and_uses_hourly_quota_separately(self):
        template = self.cfg["templates"]["ubuntu-ci-v1"]
        plan = json.loads(Path("examples/plan.json").read_text())
        plan.update(count=2, duration_hours=6, egress_gib=2, allowed_markets=["spot"])
        original = self.s.plan("lab", plan)["candidates"][0]
        template["image_transfer"] = dict(size_bytes=512*1024**2, usd_per_gib="0.2",
                                          observed_at=stamp(self.now), source="Artifact fixture")
        result = self.s.plan("lab", plan)
        validate("PlanView", result)
        candidate = result["candidates"][0]
        self.assertTrue(result["complete"])
        self.assertEqual(Decimal(candidate["group_total"]) - Decimal(original["group_total"]), Decimal("0.2"))
        traffic = [part for part in candidate["estimates"] if part["item"] == "traffic"]
        self.assertEqual([part["amount"] for part in traffic], ["0.16", "0.10"])

        self.cfg["projects"]["lab"]["max_hourly_usd"] = "0.02"
        self.s.put("lab", self.key, self.req)
        self.cfg["projects"]["lab"]["max_hourly_usd"] = "1"

        keys, group = self.group("partial")
        for member in group["members"]:
            member["request"] = candidate["request"]
        template["image_transfer"]["usd_per_gib"] = "0.4"
        self.s.put("lab", uid(), group, True)
        for key in keys:
            snapshot = self.spec(key)["estimate"]
            self.assertEqual(snapshot["image_transfer"]["amount"], "0.20")
            self.assertEqual(Decimal(snapshot["period"]["total_usd"]), Decimal(candidate["per_node_total"]) + Decimal("0.10"))

        template["image_transfer"]["observed_at"] = "2020-01-01T00:00:00Z"
        result = self.s.plan("lab", plan)
        self.assertFalse(result["complete"])
        self.assertIn("source rate stale", result["candidates"][0]["reasons"][-1])
        for member in group["members"]:
            member.update(lease_id=uid(), request=result["candidates"][0]["request"])
        self.s.put("lab", uid(), group, True)
        for member in group["members"]:
            snapshot = self.spec(member["lease_id"])["estimate"]
            self.assertNotIn("amount", snapshot["image_transfer"])
            self.assertIsNone(snapshot["period"]["total_usd"])
