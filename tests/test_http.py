import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from vpslease.common import validate
from vpslease.server import Handler, load
from vpslease.worker import Worker


class HTTP(unittest.TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        tokens = {"LEASE_LAB_TOKEN": "lab-test", "LEASE_SPOTBRIDGE_TOKEN": "exit-test"}
        with patch.dict(os.environ, tokens):
            svc, auth = load("examples/simulator.json", state.name)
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
            with urlopen(req) as r:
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
