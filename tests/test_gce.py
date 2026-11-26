import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from vpslease import admin, catalog
from vpslease.common import Problem, load_config, stamp, utc, validate
from vpslease.db import transaction
from vpslease.dry_run import render
from vpslease.gce import DISCOVERY, GoogleCompute, insert_body, INSTANCE
from vpslease.preflight import check as preflight
from vpslease.server import load
from vpslease.service import Service
from vpslease.worker import Worker


class Transport:
    """Only the exact documented zonal paths used by the adapter are served."""

    def __init__(self):
        self.resources = {}
        self.operations = {}
        self.denied = False
        self.read_failure = None
        self.lose_reply = True
        self.root = "projects/replace-lab-stand/zones/europe-west3-a/"

    def __call__(self, method, path, query, body, api="compute"):
        if api == "resource-manager":
            return 200, dict(name="projects/100000000001", projectId="replace-lab-stand", state="ACTIVE")
        if path == "projects/replace-lab-stand/regions/europe-west3/subnetworks/lease-stand":
            return 200, dict(name="lease-stand", region="europe-west3", stackType="IPV4_ONLY")
        assert path.startswith(self.root)
        if method == "GET":
            collection = path[len(self.root) :]
            if collection == "operations":
                rid = query["filter"].split('"')[1]
                return 200, dict(
                    items=[op for op in self.operations.values() if op["clientOperationId"] == rid]
                )
            if collection.startswith("operations/"):
                return 200, self.operations[collection.split("/")[-1]]
            if self.read_failure and collection.startswith(self.read_failure[0] + "/"):
                return self.read_failure[1], {}
            return (200, self.resources[path]) if path in self.resources else (404, {})
        rid = query["requestId"]
        if method == "POST":
            INSTANCE.validate(body)
            path += "/" + body["name"]
            (nic,) = body["networkInterfaces"]
            nic["accessConfigs"][0]["natIP"] = "192.0.2.42"
            vm = dict(
                name=body["name"],
                zone="europe-west3-a",
                labels=body["labels"],
                id="100",
                status="RUNNING",
                networkInterfaces=[nic],
            )
            self.resources[path] = vm
            self.resources[path.replace("/instances/", "/disks/")] = {**vm, "id": "101"}
            target = "100"
        else:
            if self.denied:
                return 403, {}
            target = self.resources.pop(path)["id"]
        op = dict(
            name="operation-" + rid,
            clientOperationId=rid,
            operationType="insert" if method == "POST" else "delete",
            targetLink="https://www.googleapis.com/compute/v1/" + path,
            targetId=target,
            status="DONE",
        )
        self.operations[op["name"]] = op
        if self.lose_reply:
            self.lose_reply = False
            return 503, {}
        return 200, op


class GoogleTests(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads(Path("examples/gce-stand.json").read_text())
        self.req = json.loads(Path("examples/gce-lease.json").read_text())
        self.now = utc()
        self.policy = self.cfg["projects"]["lab"]
        self.opt = catalog.exact(self.cfg, self.policy, self.req)

    def tariff(self):
        row = dict(usd_per_unit="0.001", observed_at=stamp(self.now), source="fixture Google SKU")
        self.cfg["tariffs"] = [
            dict(
                option={k: v for k, v in self.opt.items() if k != "capacity"},
                rates={k: row.copy() for k in ("cpu", "ram", "pd", "ipv4", "ipv6", "egress")},
            )
        ]

    def test_read_only_preflight_checks_machine_boot_image_and_price(self):
        self.tariff()
        self.policy["max_hourly_usd"] = "0.001"
        calls = []
        project = self.policy["project"]
        image_family = "projects/ubuntu-os-cloud/global/images/family/ubuntu-2404-lts-amd64"
        image_name = "projects/ubuntu-os-cloud/global/images/ubuntu-2404-revision"
        subnet = f"projects/{project}/regions/europe-west3/subnetworks/lease-stand"
        machine = f"projects/{project}/zones/europe-west3-a/machineTypes/e2-micro"
        resources = {
            "projects/100000000001": dict(name="projects/100000000001", projectId=project, state="ACTIVE"),
            subnet: dict(name="lease-stand", region="europe-west3", stackType="IPV4_ONLY"),
            machine: dict(name="e2-micro", zone="zones/europe-west3-a", guestCpus=2, memoryMb=1024,
                          architecture="X86_64"),
            image_family: dict(name="ubuntu-2404-revision", family="ubuntu-2404-lts-amd64", status="READY", diskSizeGb="10"),
            image_name: dict(name="ubuntu-2404-revision", status="READY", diskSizeGb="11"),
        }

        def transport(method, path, query, body, api):
            self.assertEqual((method, query, body), ("GET", {}, None))
            calls.append((api, path))
            return 200, resources[path]

        result = preflight(self.cfg, "lab", self.req, transport, self.now)
        self.assertEqual(calls, [
            ("resource-manager", "projects/100000000001"), ("compute", subnet), ("compute", machine),
            ("compute", image_family),
        ])
        self.assertEqual(result["image"]["name"], "ubuntu-2404-revision")
        self.assertEqual(result["expected_architecture"], "x86_64")
        self.assertEqual(result["machine"]["architecture"], "x86_64")
        self.assertIsNone(result["image"]["architecture"])
        self.assertEqual(result["option"]["capacity"], "unknown")
        self.assertIsNotNone(result["pricing"]["hourly_usd"])
        self.assertFalse(result["pricing"]["within_policy"])
        standard = preflight(self.cfg, "lab", {**self.req, "market": "standard"}, transport, self.now)
        self.assertIsNone(standard["pricing"]["within_policy"])

        resources[image_family]["architecture"] = "ARM64"
        with self.assertRaisesRegex(Problem, "image architecture differs"):
            preflight(self.cfg, "lab", self.req, transport, self.now)
        resources[image_family]["architecture"] = "X86_64"
        resources[machine]["architecture"] = "ARCHITECTURE_UNSPECIFIED"
        result = preflight(self.cfg, "lab", self.req, transport, self.now)
        self.assertIsNone(result["machine"]["architecture"])
        self.assertEqual(result["image"]["architecture"], "x86_64")
        resources[machine]["architecture"] = "ARM64"
        with self.assertRaisesRegex(Problem, "machine architecture differs"):
            preflight(self.cfg, "lab", self.req, transport, self.now)
        resources[machine]["architecture"] = "X86_64"

        self.cfg["templates"][self.req["template_id"]]["image"] = "https://compute.googleapis.com/compute/v1/" + image_name
        with self.assertRaisesRegex(Problem, "does not fit"):
            preflight(self.cfg, "lab", self.req, transport, self.now)
        self.assertEqual(calls[-1], ("compute", image_name))
        resources[machine]["memoryMb"] = 2048
        with self.assertRaisesRegex(Problem, "machine type differs"):
            preflight(self.cfg, "lab", self.req, transport, self.now)

    def test_price_freshness_and_paid_gates(self):
        with self.assertRaisesRegex(ValueError, "allow-paid"):
            load("examples/gce-stand.json", "unused")
        self.assertIsNone(catalog.total(catalog.estimates(self.cfg, self.opt, 1, 0, self.now)))
        self.tariff()
        self.assertEqual(str(catalog.total(catalog.estimates(self.cfg, self.opt, 1, 0, self.now))), "0.014")
        self.cfg["tariffs"][0]["rates"]["cpu"]["observed_at"] = "2020-01-01T00:00:00Z"
        self.assertIsNone(catalog.total(catalog.estimates(self.cfg, self.opt, 1, 0, self.now)))
        with self.assertRaises(Problem):
            catalog.exact(
                self.cfg, self.policy, {**self.req, "network": {"tier": "premium", "family": "ipv4"}}
            )

    def test_live_tariff_file_applies_without_restart_and_missing_file_allows_release(self):
        self.cfg.update(allow_paid=True, tariffs_file="tariffs.json")
        self.policy.update(allow_paid=True, max_hourly_usd="0.04")
        self.tariff()
        snapshot = self.cfg.pop("tariffs")
        plan_request = dict(
            purpose="test", strategy="exact", count=1, duration_hours=1, egress_gib=0,
            allowed_markets=[self.opt["market"]], allowed_locations=[self.opt["geo"]],
            template_id=self.opt["template_id"], network=self.opt["network"], machine_type=self.opt["machine_type"],
        )
        credentials = {policy["token_env"]: owner for owner, policy in self.cfg["projects"].items()}
        credentials["LEASE_GOOGLE_TOKEN_FILE"] = "unused-test-token-file"
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, credentials):
            root = Path(directory)
            state, config = root / "state", root / "config.json"
            target = root / "tariffs.json"
            config.write_text(json.dumps(self.cfg))
            svc, _ = load(config, state, allow_paid=True)
            self.assertFalse(svc.plan("lab", plan_request)["complete"])
            target.write_text(json.dumps(snapshot))
            quote = svc.plan("lab", plan_request)
            self.assertEqual(quote["candidates"][0]["per_node_total"], "0.014")
            key = str(uuid4())
            transport = Transport()
            svc.provider = GoogleCompute(transport)
            worker = Worker(svc)
            svc.put("lab", key, self.req)
            for _ in range(10):
                worker.tick()
            self.assertEqual(svc.get("lab", key)["phase"], "resource_ready")

            snapshot[0]["rates"]["cpu"]["usd_per_unit"] = "0.02"
            staged = root / "tariffs-new.json"
            staged.write_text(json.dumps(snapshot))
            staged.replace(target)
            revised = svc.plan("lab", plan_request)
            self.assertEqual(revised["candidates"][0]["per_node_total"], "0.052")
            with self.assertRaises(Problem) as error:
                svc.put("lab", str(uuid4()), quote["candidates"][0]["request"])
            self.assertEqual(error.exception.body["code"], "budget")

            target.write_text('{"rates":')
            self.assertFalse(svc.plan("lab", plan_request)["complete"])
            waiting = str(uuid4())
            with self.assertRaises(Problem) as error:
                svc.put("lab", waiting, self.req)
            self.assertEqual(error.exception.status, 503)
            self.assertEqual(error.exception.body["code"], "tariff-unavailable")
            self.assertTrue(error.exception.body["retryable"])
            with self.assertRaises(Problem) as missing:
                svc.get("lab", waiting)
            self.assertEqual(missing.exception.status, 404)
            overview = admin.overview(config, state)
            self.assertEqual(overview["totals"]["leases"], 1)
            self.assertIsNone(overview["options"][0]["hourly_usd"])
            self.assertEqual(svc.get("lab", key)["phase"], "resource_ready")
            self.assertEqual(svc.delete("lab", key)["phase"], "deleting")
            for _ in range(12):
                worker.tick()
            self.assertEqual(svc.get("lab", key)["phase"], "deleted")
            self.assertFalse(transport.resources)

    def test_offline_google_lifecycle(self):
        self.policy["allow_paid"] = True
        self.tariff()
        transport = Transport()
        with tempfile.TemporaryDirectory() as state:
            svc = Service(Path(state) / "lease.db", self.cfg, GoogleCompute(transport), lambda: self.now)
            key = str(uuid4())
            svc.put("lab", key, self.req)
            worker = Worker(svc)
            worker.tick()
            self.assertEqual([op["operationType"] for op in transport.operations.values()], ["insert"])
            self.assertEqual(svc.get("lab", key)["phase"], "allocating")
            for _ in range(9):
                worker.tick()
            result = svc.get("lab", key)
            validate("LeaseStatus", result)
            self.assertEqual(result["resource"]["instance_id"], "100")

            transport.read_failure = ("instances", 503)
            worker.tick()
            paused = svc.get("lab", key)
            validate("LeaseStatus", paused)
            self.assertEqual(paused["phase"], "allocating")
            self.assertEqual(paused["error"]["code"], "observation-unavailable")
            self.assertIn("google-503", paused["error"]["message"])
            self.assertTrue(paused["error"]["retryable"])
            self.assertNotIn("resource", paused)
            self.assertEqual({op["operationType"] for op in transport.operations.values()}, {"insert"})

            transport.read_failure = None
            worker.tick()
            recovered = svc.get("lab", key)
            self.assertEqual(recovered["phase"], "resource_ready")
            self.assertEqual(recovered["resource"], result["resource"])
            self.assertGreater(recovered["revision"], paused["revision"])
            self.assertNotIn("error", recovered)

            vm_path = next(k for k in transport.resources if "/instances/" in k)
            transport.resources[vm_path]["status"] = "TERMINATED"
            transport.read_failure = ("disks", 403)
            worker.tick()
            lost = svc.get("lab", key)
            self.assertEqual(lost["phase"], "preempted")
            self.assertEqual(lost["error"]["message"], "Provider reports VM TERMINATED")
            self.assertTrue(lost["cleanup_pending"])

            svc.delete("lab", key)
            transport.read_failure = None
            transport.denied = True
            worker.tick()
            self.assertEqual(svc.get("lab", key)["error"]["code"], "google-403")
            transport.denied = False
            for _ in range(12):
                worker.tick()
            self.assertEqual(svc.get("lab", key)["phase"], "deleted")
            self.assertFalse(transport.resources)
            self.assertEqual(len(transport.operations), 3)
            with self.assertRaisesRegex(ValueError, "different provider"):
                Service(svc.path, {**self.cfg, "provider": "simulator"}, transport)

    def test_discovery_and_dry_run_matrix(self):
        cfg = json.loads(Path("examples/simulator.json").read_text())
        ids = [str(uuid4()), str(uuid4())]
        for family in ("ipv4", "ipv6", "dual"):
            for market in ("spot", "standard"):
                for tier in ("standard", "premium"):
                    req = {**self.req, "network": dict(family=family, tier=tier), "market": market}
                    dry = render(cfg, "lab", req, *ids)
                    body = dry["calls"][2]["body"]
                    self.assertEqual(dry, render(cfg, "lab", req, *ids))
                    INSTANCE.validate(body)
                    self.assertEqual(body["scheduling"]["provisioningModel"], market.upper())
                    self.assertEqual(body["disks"][0]["autoDelete"], False)
                    self.assertNotIn("startup-script", str(body))
                    self.assertEqual(body["serviceAccounts"], [])
                    self.assertEqual(
                        [c["method"] for c in dry["calls"]], ["GET", "GET", "POST", "DELETE", "DELETE"]
                    )
        self.assertEqual(DISCOVERY["methods"]["instances.insert"]["request"]["$ref"], "Instance")

    def test_bootstrap_projection_and_reuse(self):
        cfg = json.loads(Path("examples/simulator.json").read_text())
        ref = "sb2-v1:" + str(uuid4())
        req = {**self.req, "purpose": "exit", "template_id": "mvpn-exit-v1", "bootstrap_ref": ref}
        ids = [str(uuid4()), str(uuid4())]
        body = render(cfg, "spotbridge2", req, *ids)["calls"][2]["body"]
        self.assertIn(dict(key="spotbridge-bootstrap-ref", value=ref), body["metadata"]["items"])
        with tempfile.TemporaryDirectory() as state:
            svc = Service(Path(state) / "lease.db", cfg, None)
            group = dict(mode="partial", members=[dict(lease_id=ids[0], request=req)])
            view = svc.put("spotbridge2", ids[1], group, True)
            for result in (view, svc.get("spotbridge2", ids[0]), svc.list("spotbridge2", True)):
                self.assertNotIn(ref, json.dumps(result))
            other = copy.deepcopy(group)
            other["members"][0]["lease_id"] = str(uuid4())
            with self.assertRaisesRegex(Problem, "bound"):
                svc.put("spotbridge2", str(uuid4()), other, True)
            self.assertEqual(svc.put("spotbridge2", ids[1], group, True), view)

    def test_operator_template_can_render_startup_script_without_leaking_into_status(self):
        cfg = json.loads(Path("examples/simulator.json").read_text())
        cfg["templates"]["mvpn-exit-v1"]["startup_script_file"] = "receiver.sh"
        ref = "sb2-v1:" + str(uuid4())
        req = {**self.req, "purpose": "exit", "template_id": "mvpn-exit-v1", "bootstrap_ref": ref}
        ids = [str(uuid4()), str(uuid4())]
        with tempfile.TemporaryDirectory() as state:
            state = Path(state)
            script = "#!/bin/sh\narchive=https://bootstrap.test.invalid/bootstrap/v1/receiver/archive\n"
            (state / "receiver.sh").write_text(script)
            config = state / "simulator.json"
            config.write_text(json.dumps(cfg))
            cfg = load_config(config)
            body = render(cfg, "spotbridge2", req, *ids)["calls"][2]["body"]
            self.assertIn(dict(key="startup-script", value=script), body["metadata"]["items"])
            svc = Service(state / "lease.db", cfg, None)
            view = svc.put("spotbridge2", ids[0], req)
            self.assertEqual(view["request"], {k: v for k, v in req.items() if k != "bootstrap_ref"})

            new_script = script.replace("/archive", "/archive/" + "a" * 64)
            (state / "receiver.sh").write_text(new_script)
            reloaded = Service(state / "lease.db", load_config(config), None)
            reloaded.put("spotbridge2", ids[0], req)
            reloaded.put("spotbridge2", ids[1], {**req, "bootstrap_ref": "sb2-v1:" + str(uuid4())})
            with transaction(reloaded.path, False) as db:
                for key, expected in zip(ids, (script, new_script)):
                    spec = json.loads(db.execute("SELECT spec FROM leases WHERE id=?", (key,)).fetchone()[0])
                    body = insert_body(spec)
                    self.assertIn(dict(key="startup-script", value=expected), body["metadata"]["items"])
