import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from vpslease.common import Problem, validate
from vpslease.db import transaction
from vpslease.provider import ProviderError
from vpslease.server import Handler, load
from vpslease.worker import Worker


class HTTP(unittest.TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        config = json.loads(Path("examples/simulator.json").read_text())
        config["projects"]["build"] = {
            **config["projects"]["lab"],
            "token_env": "LEASE_BUILD_TOKEN",
            "project": "lease-build-sim",
            "project_number": "100000000003",
            "quota": 1,
            "markets": ["standard"],
            "templates": ["ubuntu-ci-v1"],
        }
        config_path = Path(state.name) / "config.json"
        config_path.write_text(json.dumps(config))
        tokens = {"LEASE_LAB_TOKEN": "lab-test", "LEASE_SPOTBRIDGE_TOKEN": "exit-test",
                  "LEASE_BUILD_TOKEN": "build-test"}
        with patch.dict(os.environ, tokens):
            svc, auth = load(config_path, Path(state.name) / "lease")
        self.service = svc
        http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{http.server_port}"
        http.service, http.tokens = svc, auth
        stop = threading.Event()
        worker = threading.Thread(target=Worker(svc).run, args=(stop, 0.01))
        thread = threading.Thread(target=http.serve_forever, args=(0.02,))
        worker.start()
        thread.start()
        self.addCleanup(worker.join)
        self.addCleanup(stop.set)
        self.addCleanup(http.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(http.shutdown)

    def request(self, method, path, token="lab-test", body=None):
        req = Request(
            self.url + path,
            method=method,
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
            data=json.dumps(body).encode() if body else None,
        )
        try:
            with urlopen(req, timeout=5) as r:
                return r.status, json.load(r)
        except HTTPError as error:
            return error.code, json.load(error)

    def cli(self, *args):
        result = subprocess.run(
            [sys.executable, "-m", "vpslease.cli", *args],
            capture_output=True,
            text=True,
            env={**os.environ, "VPS_LEASE_TOKEN": "lab-test", "VPS_LEASE_URL": self.url},
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_http_flow(self):
        self.assertEqual(self.request("GET", "/v1/leases", "wrong")[0], 401)
        self.assertEqual(self.request("GET", "/v1/leases?limit=-1")[0], 400)
        key = str(uuid4())
        req = json.loads(Path("examples/lease.json").read_text())
        path = "/v1/leases/" + key
        self.assertEqual(self.request("PUT", path, body=req)[0], 202)
        self.assertEqual(self.request("GET", path, "exit-test")[0], 404)
        self.assertEqual(self.request("DELETE", path, "exit-test")[1]["phase"], "deleted")
        self.assertEqual(self.request("PUT", path, body={**req, "market": "standard"})[0], 409)
        validate("LeaseStatus", self.cli("wait", key))
        self.assertEqual(self.cli("show", key)["lease_id"], key)
        self.assertEqual(self.cli("list")["items"][0]["phase"], "resource_ready")
        self.cli("release", key)
        self.assertEqual(self.cli("wait", key, "--until", "deleted")["phase"], "deleted")

    def test_cli_catalog_plan_group(self):
        cat = self.cli("catalog", "--architecture", "aarch64", "--country", "DE", "--family", "ipv6")
        validate("Catalog", cat)
        self.assertEqual({o["machine_type"] for o in cat["options"]}, {"t2a-standard-1"})
        validate("PlanView", self.cli("plan", "examples/plan.json"))
        gid = str(uuid4())
        self.cli("create", "--group", gid, "examples/group.json")
        validate("GroupStatus", self.cli("wait", "--group", gid))
        self.cli("release", "--group", gid)
        result = self.cli("wait", "--group", gid, "--until", "deleted")
        self.assertTrue(all(m["phase"] == "deleted" for m in result["members"]))

    def test_choose_operating_system_for_test_lease(self):
        listing = self.cli("images", "--purpose", "test")
        validate("LeaseImageCatalog", listing)
        self.assertEqual({item["os"] for item in listing["images"]}, {"debian-13", "ubuntu-24.04"})
        options = self.cli("catalog", "--purpose", "test", "--os", "debian-13")
        validate("Catalog", options)
        self.assertEqual({option["template_id"] for option in options["options"]}, {"debian-ci-v1"})
        self.assertEqual(self.request("GET", "/v1/lease-images?os=debian-13", "build-test")[1]["images"], [])
        self.assertEqual(self.request("GET", "/v1/lease-images?purpose=test", "exit-test")[1]["images"], [])

        proposal = json.loads(Path("examples/plan.json").read_text())
        proposal["template_id"] = options["options"][0]["template_id"]
        _, planned = self.request("POST", "/v1/lease-plans", body=proposal)
        path = "/v1/leases/" + str(uuid4())
        _, result = self.request("PUT", path, body=planned["candidates"][0]["request"])
        self.assertEqual(result["request"]["template_id"], "debian-ci-v1")
        with transaction(self.service.path, False) as db:
            image, = db.execute("SELECT json_extract(spec,'$.image') FROM leases WHERE id=?",
                                (result["lease_id"],)).fetchone()
        self.assertEqual(image, "projects/debian-cloud/global/images/family/debian-13")
        self.request("DELETE", path)
        self.assertEqual(self.wait_for(path, "lab-test", "deleted")["phase"], "deleted")

    def test_cli_wait_retries_status_and_requires_cleanup_confirmation(self):
        key = str(uuid4())
        path = "/v1/leases/" + key
        seen = []
        original = Handler.dispatch

        def dispatch(handler):
            if handler.command != "GET" or handler.path != path:
                return original(handler)
            seen.append(handler.path)
            if len(seen) == 1:
                raise Problem(503, "storage-unavailable", "Journal temporarily busy", True)
            return 200, {"lease_id": key, "phase": "deleted", "cleanup_pending": len(seen) == 2}

        with patch.object(Handler, "dispatch", dispatch):
            status = self.cli("wait", key, "--until", "deleted", "--timeout", "4")
        self.assertEqual(seen, [path] * 3)
        self.assertEqual(status, {"lease_id": key, "phase": "deleted", "cleanup_pending": False})

    def wait_for(self, path, token, phase):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status, view = self.request("GET", path, token)
            self.assertEqual(status, 200, view)
            validate("LeaseStatus", view)
            if view["phase"] == phase:
                return view
            self.assertNotIn(view["phase"], ("failed", "preempted"), view)
            time.sleep(0.025)
        self.fail(f"{path} timed out waiting for {phase}")

    def test_slow_inventory_keeps_api_writable_and_preserves_delete(self):
        lab, build = ("/v1/leases/" + str(uuid4()) for _ in range(2))
        req = json.loads(Path("examples/lease.json").read_text())
        self.assertEqual(self.request("PUT", lab, body=req)[0], 202)
        self.wait_for(lab, "lab-test", "resource_ready")
        requested, respond = threading.Event(), threading.Event()

        def delayed_get(*_args):
            requested.set()
            if not respond.wait(12):
                raise RuntimeError("Test did not release the provider")
            raise ProviderError("google-503", "Delayed inventory is unavailable")

        try:
            with patch.object(self.service.provider, "get", side_effect=delayed_get):
                self.assertTrue(requested.wait(2))
                status, cancelled = self.request("DELETE", lab)
                self.assertEqual((status, cancelled["phase"]), (202, "deleting"))
                status, started = self.request("PUT", build, "build-test", {**req, "market": "standard"})
                self.assertEqual((status, started["phase"]), (202, "requested"))
        finally:
            respond.set()

        self.assertFalse(self.wait_for(lab, "lab-test", "deleted")["cleanup_pending"])
        self.wait_for(build, "build-test", "resource_ready")
        self.assertEqual(self.request("DELETE", build, "build-test")[0], 202)
        self.assertFalse(self.wait_for(build, "build-test", "deleted")["cleanup_pending"])

    def test_product_catalog_allocation_and_confirmed_release(self):
        token = "build-test"
        base = "/v1/leases/"
        key, next_key = str(uuid4()), str(uuid4())
        req = json.loads(Path("examples/lease.json").read_text())

        status, catalog = self.request("GET", "/v1/lease-catalog?purpose=test", token)
        self.assertEqual(status, 200)
        validate("Catalog", catalog)
        self.assertEqual({o["market"] for o in catalog["options"]}, {"standard"})
        self.assertEqual({o["template_id"] for o in catalog["options"]}, {"ubuntu-ci-v1"})
        self.assertEqual(self.request("PUT", base + key, token, req)[1]["code"], "unavailable-option")
        self.assertEqual(self.request("PUT", base + key, "lab-test", req)[0], 202)
        self.assertEqual(self.request("GET", base + key, token)[0], 404)

        plan = json.loads(Path("examples/plan.json").read_text())
        plan["allowed_markets"] = ["standard"]
        status, chosen = self.request("POST", "/v1/lease-plans", token, plan)
        self.assertEqual(status, 200, chosen)
        req = {**chosen["candidates"][0]["request"], "comment": "Сборка релиза <build-42>"}
        self.assertEqual(self.request("PUT", base + key, token, {**req, "comment": ""})[0], 400)
        self.assertEqual(self.request("PUT", base + key, token, {**req, "comment": "x" * 501})[0], 400)
        first = self.request("PUT", base + key, token, req)
        self.assertEqual(first[0], 202, first)
        repeated = self.request("PUT", base + key, token, req)
        self.assertIn(repeated[0], (200, 202), repeated)
        ready = self.wait_for(base + key, token, "resource_ready")
        self.assertEqual(ready["resource"]["project_number"], "100000000003")
        self.assertEqual(ready["request"]["comment"], req["comment"])
        self.assertEqual(self.request("PUT", base + key, token, {**req, "comment": "Другая задача"})[0], 409)
        self.assertEqual(self.request("PUT", base + next_key, token, req)[1]["code"], "quota-exceeded")

        other = self.wait_for(base + key, "lab-test", "resource_ready")
        self.assertNotEqual(other["resource"]["instance_id"], ready["resource"]["instance_id"])
        self.assertNotIn("comment", other["request"])
        self.assertIn(self.request("DELETE", base + key, token)[0], (200, 202))
        released = self.wait_for(base + key, token, "deleted")
        self.assertFalse(released["cleanup_pending"])
        self.assertEqual(released["request"]["comment"], req["comment"])
        self.assertEqual(self.request("DELETE", base + key, token)[1], released)
        self.assertEqual(self.request("PUT", base + key, token, req)[1], released)

        with transaction(self.service.path, False) as db:
            spec = json.loads(db.execute("SELECT spec FROM leases WHERE owner=? AND id=?", ("build", key)).fetchone()[0])
        for kind in ("instances", "disks"):
            self.assertIsNone(self.service.provider.get(spec, kind))
        self.assertEqual(self.request("GET", base + key, "lab-test")[1]["phase"], "resource_ready")
        self.assertEqual(self.request("PUT", base + next_key, token, req)[0], 202)

    def test_temporary_tariff_failure_leaves_no_single_or_group_resources(self):
        price = self.service.config["machines"]["e2-micro"]
        original = price["cpu_hour"]
        price["cpu_hour"] = None
        order = json.loads(Path("examples/lease.json").read_text())
        single = "/v1/leases/" + str(uuid4())
        group = "/v1/lease-groups/" + str(uuid4())
        first, second = str(uuid4()), str(uuid4())
        members = dict(mode="all_or_cleanup", members=[
            dict(lease_id=first, request={**order, "machine_type": "e2-small"}),
            dict(lease_id=second, request=order),
        ])
        for path, body in ((single, order), (group, members)):
            status, error = self.request("PUT", path, body=body)
            self.assertEqual(status, 503, error)
            self.assertEqual(error["code"], "tariff-unavailable")
            self.assertTrue(error["retryable"])
            validate("Error", error)
        for path in (single, group, "/v1/leases/" + first, "/v1/leases/" + second):
            self.assertEqual(self.request("GET", path)[0], 404)
        self.assertEqual(self.request("GET", "/v1/leases")[1]["items"], [])
        with transaction(self.service.path, False) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM operations").fetchone()[0], 0)

        price["cpu_hour"] = original
        self.assertEqual(self.request("PUT", single, body=order)[0], 202)
        self.assertEqual(self.request("PUT", group, body=members)[0], 202)
        self.wait_for(single, "lab-test", "resource_ready")
        self.assertIn(self.request("DELETE", single)[0], (200, 202))
        self.assertIn(self.request("DELETE", group)[0], (200, 202))
        self.wait_for(single, "lab-test", "deleted")
        self.wait_for("/v1/leases/" + first, "lab-test", "deleted")
        self.wait_for("/v1/leases/" + second, "lab-test", "deleted")
        self.assertEqual(self.request("GET", group)[1]["phase"], "deleted")
