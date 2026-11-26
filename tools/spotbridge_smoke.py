"""Run both HTTP servers on loopback with private temporary state and randomized credentials."""

import argparse
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack, closing
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def request(origin, path, token, method="GET", body=None):
    req = Request(
        origin + path,
        data=json.dumps(body).encode() if body else None,
        method=method,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
    )
    with urlopen(req, timeout=2) as response:
        return json.load(response)


def wait(read, predicate, processes):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if any(p.poll() is not None for p in processes):
            raise RuntimeError("A stand server exited")
        try:
            view = read()
            if predicate(view):
                return view
            if view.get("phase") in ("failed", "degraded"):
                raise RuntimeError(view.get("error"))
        except URLError:
            pass
        time.sleep(0.1)
    raise TimeoutError("Stand did not reach the expected phase")


def lease_spec(state, lease_id):
    with closing(sqlite3.connect(state / "leases.sqlite")) as db:
        (spec,) = db.execute(
            "SELECT spec FROM leases WHERE owner=? AND id=?", ("spotbridge2", lease_id)
        ).fetchone()
    return json.loads(spec)


def provider_fault(state, spec, event, enabled):
    with closing(sqlite3.connect(state / "simulator.sqlite")) as db, db:
        if enabled:
            db.execute("INSERT INTO faults VALUES(?,?)", (spec["allocation"], event))
        else:
            db.execute("DELETE FROM faults WHERE allocation=? AND event=?", (spec["allocation"], event))


def resource_kinds(state, spec):
    with closing(sqlite3.connect(state / "simulator.sqlite")) as db:
        return {row[0] for row in db.execute(
            "SELECT kind FROM inventory WHERE project=? AND zone=? AND name=?",
            (spec["project"], spec["zone"], spec["name"]),
        )}


def run(peer, check_observation=False, check_cleanup=False, check_comment=False):
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        temp = Path(tmp)
        lease_port, exit_port = port(), port()
        while exit_port == lease_port:
            exit_port = port()
        lease_url = f"http://127.0.0.1:{lease_port}"
        exit_url = f"http://127.0.0.1:{exit_port}"
        lab, sb, mvpn = [secrets.token_urlsafe() for _ in range(3)]
        env = dict(
            os.environ,
            PYTHONDONTWRITEBYTECODE="1",
            LEASE_LAB_TOKEN=lab,
            LEASE_SPOTBRIDGE_TOKEN=sb,
            STAND_MVPN_TOKEN=mvpn,
        )
        geo = temp / "geo.json"
        geo.write_text(json.dumps(dict(source="loopback", networks={})))
        config = dict(
            state=str(temp / "exit-state"),
            listen="127.0.0.1",
            port=exit_port,
            geo_db=str(geo),
            audience="urn:lease:test",
            worker_accounts=["sim@example.invalid"],
            lease=dict(origin=lease_url, token_env="LEASE_SPOTBRIDGE_TOKEN"),
            ingresses={"45": dict(token_env="STAND_MVPN_TOKEN", quota=2, addresses=["192.0.2.2"])},
        )
        cfg = temp / "sb2.json"
        cfg.write_text(json.dumps(config))
        root = Path(__file__).resolve().parents[1]
        lease_state = temp / "lease-state"
        processes = []
        commands = [
            (
                root,
                [
                    "vpslease.server",
                    "--config",
                    "examples/simulator.json",
                    "--state",
                    str(lease_state),
                    "--port",
                    str(lease_port),
                ],
            ),
            (peer, ["spotbridge2.server", "--config", str(cfg)]),
        ]
        if check_comment:
            admin_port = port()
            while admin_port in (lease_port, exit_port):
                admin_port = port()
            admin_token = secrets.token_urlsafe()
            env["VPS_LEASE_ADMIN_PROXY_TOKEN"] = admin_token
            commands.append((root, [
                "vpslease.admin", "--config", "examples/simulator.json", "--state", str(lease_state),
                "--port", str(admin_port),
            ]))
        for directory, args in commands:
            proc = stack.enter_context(
                subprocess.Popen([sys.executable, "-B", "-m", *args], cwd=directory, env=env)
            )
            stack.callback(proc.terminate)
            processes.append(proc)
        wait(lambda: request(exit_url, "/v1/exit-catalog", mvpn), lambda v: bool(v["options"]), processes)
        for market in ("spot", "standard"):
            payload = dict(
                ingress_id="45",
                route_ref="lease-smoke-" + market,
                geo=dict(country="DE", region="europe-west3"),
                market=market,
                receiver_profile="mvpn-exit-v1",
                machine_type="e2-micro",
                network=dict(tier="standard", family="dual"),
            )
            if check_comment:
                payload["comment"] = f"Проверка <выхода> {market}"
            path = "/v1/exits/" + str(uuid.uuid4())
            request(exit_url, path, mvpn, "PUT", payload)

            def get():
                return request(exit_url, path, mvpn)

            view = wait(get, lambda v: v["phase"] == "bootstrapping", processes)
            lease_path = "/v1/leases/" + view["lease_id"]
            lease = request(lease_url, lease_path, sb)
            assert lease["phase"] == "resource_ready" and "bootstrap_ref" not in lease["request"]
            if check_observation or check_cleanup or check_comment:
                spec = lease_spec(lease_state, view["lease_id"])
            if check_comment:
                assert lease["request"]["comment"] == view["request"]["comment"] == payload["comment"]
                assert payload["comment"] not in json.dumps(spec["metadata"], ensure_ascii=False)
                repeated = request(exit_url, path, mvpn, "PUT", payload)
                assert repeated["generation"] == view["generation"] and repeated["lease_id"] == view["lease_id"]
                try:
                    request(exit_url, path, mvpn, "PUT", {**payload, "comment": "Изменённое назначение"})
                except HTTPError as exc:
                    with exc:
                        assert exc.code == 409, exc.code
                else:
                    raise AssertionError("A repeated exit request changed the accepted comment")
            else:
                assert "comment" not in lease["request"]
            if check_observation:
                provider_fault(lease_state, spec, "inventory-unavailable", True)
                paused = wait(
                    get, lambda v: v.get("error", {}).get("code") == "observation-unavailable", processes
                )
                assert paused["phase"] == "bootstrapping" and paused["generation"] == view["generation"]
                assert paused["lease_id"] == view["lease_id"] and paused["error"]["retryable"]
                provider_fault(lease_state, spec, "inventory-unavailable", False)
                recovered = wait(get, lambda v: "error" not in v, processes)
                assert recovered["phase"] == "bootstrapping" and recovered["lease_id"] == view["lease_id"]
                renewed = request(lease_url, lease_path, sb)
                assert renewed["phase"] == "resource_ready" and renewed["resource"] == lease["resource"]
                print(f"{market}: temporary inventory failure preserved the same generation and VM")
            if check_cleanup:
                provider_fault(lease_state, spec, "forbidden", True)
            request(exit_url, path, mvpn, "DELETE")
            if check_cleanup:
                denied = wait(get, lambda v: v.get("error", {}).get("code") == "forbidden", processes)
                assert denied["phase"] == "releasing" and denied["cleanup_pending"]
                assert denied["lease_id"] == view["lease_id"] and denied["error"]["retryable"]
                pending = request(lease_url, lease_path, sb)
                assert pending["phase"] == "deleting" and pending["cleanup_pending"]
                assert pending["error"]["code"] == "forbidden"
                assert resource_kinds(lease_state, spec) == {"instances", "disks"}
                provider_fault(lease_state, spec, "forbidden", False)
                print(f"{market}: provider denial visible until the same lease can be released")
            final = wait(get, lambda v: v["phase"] == "deleted" and not v["cleanup_pending"], processes)
            if check_cleanup:
                assert "error" not in final and not resource_kinds(lease_state, spec)
            lease = request(lease_url, lease_path, sb)
            assert lease["phase"] == "deleted" and not lease["cleanup_pending"]
            if check_comment:
                admin_url = f"http://127.0.0.1:{admin_port}/lease-admin/api/overview?project=spotbridge2"
                req = Request(admin_url, headers={"X-VPS-Lease-Admin-Token": admin_token})
                with urlopen(req, timeout=2) as response:
                    history = json.load(response)["lease_page"]["items"]
                row = next(row for row in history if row["id"] == view["lease_id"])
                assert row["phase"] == "deleted"
                assert row["comment"] == lease["request"]["comment"] == payload["comment"]
                print(f"{market}: exit purpose persisted unchanged in Lease and admin history")
            print(f"{market}: exit bootstrapping, lease resource_ready, both deleted")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--peer", type=Path, default=Path("/var/www/spotbridge2"))
    parser.add_argument("--observation-outage", action="store_true",
                        help="Exercise recovery from a simulated Compute inventory outage")
    parser.add_argument("--cleanup-denied", action="store_true",
                        help="Exercise confirmed release after a simulated provider denial")
    parser.add_argument("--purpose-comment", action="store_true",
                        help="Exercise immutable exit purpose comments and Lease admin history")
    args = parser.parse_args()
    run(args.peer.resolve(), args.observation_outage, args.cleanup_denied, args.purpose_comment)
