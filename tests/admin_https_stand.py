"""Check the shared HTTPS listener and Lease include in an isolated network namespace."""

import base64
import http.client
import ipaddress
import json
import os
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

from vpslease import admin
from vpslease.server import load


PUBLIC_IP = "62.146.176.207"
PUBLIC_PORT = 9443
UNLISTED_IP = "192.0.2.90"
PREFIX = "/lease-admin/"
CONFIG = Path("/etc/nginx/conf.d/spotbridge2-admin-public.conf")
ALLOWLIST = Path("/etc/nginx/spotbridge-admin-ips.conf")
CLIENT_IPS = Path("/etc/spotbridge/web-access.json")
LEASE_CONFIG = Path("deploy/vps-lease-admin-public.nginx.conf")
RESOURCE_PATHS = (PREFIX, PREFIX + "assets/admin.css", PREFIX + "assets/admin.js", PREFIX + "api/overview")
AUTH = "Basic " + base64.b64encode(b"stand:test-password").decode()


class Observer(admin.Handler):
    def dispatch(self):
        self.server.received.append(dict(self.headers.items()))
        super().dispatch()

    do_GET = do_HEAD = dispatch


def request(source, path, headers=None, method="GET"):
    conn = http.client.HTTPSConnection(
        PUBLIC_IP, PUBLIC_PORT, timeout=3, source_address=(source, 0), context=ssl.create_default_context()
    )
    try:
        conn.request(method, path, headers=headers or {})
        response = conn.getresponse()
        return response.status, response.headers, response.read()
    finally:
        conn.close()


def verify(allowed, received):
    spoofed = {
        "X-Forwarded-For": allowed[0],
        "X-Real-IP": allowed[0],
        "Forwarded": f"for={allowed[0]};proto=https",
        admin.HEADER: "bogus-proxy-token",
    }
    for path in RESOURCE_PATHS:
        assert request(UNLISTED_IP, path)[0] == 403, path
        assert request(UNLISTED_IP, path, {**spoofed, "Authorization": AUTH})[0] == 403, path
        code, headers, _ = request(allowed[0], path)
        assert code == 401 and headers.get("WWW-Authenticate", "").startswith("Basic "), path
    assert request(allowed[0], PREFIX, {"Authorization": "Basic d3Jvbmc6d3Jvbmc="})[0] == 401
    assert request(allowed[0], PREFIX, {"Authorization": AUTH}, method="POST")[0] == 403
    assert not received, "Rejected requests reached the Lease backend"

    for client in allowed:
        for path in RESOURCE_PATHS:
            code, headers, body = request(client, path, {**spoofed, "Authorization": AUTH})
            assert code == 200 and body, (client, path, code)
            assert headers.get("Cache-Control") == "no-store", path
            if path.endswith("overview"):
                assert json.loads(body)["provider"]["configured"] == "simulator"
            proxied = {name.lower(): value for name, value in received[-1].items()}
            assert proxied.pop(admin.HEADER.lower()) == "synthetic-lease-credential"
            assert proxied.keys() <= {"host", "connection"}, proxied.keys()
    print("HTTPS: all four IPv4s, HTML/CSS/JS/JSON, Basic auth, denied requests and upstream headers passed")


def run():
    # An ordinary invocation must never add addresses to the host network.
    if os.readlink("/proc/self/ns/net") == os.readlink("/proc/1/ns/net"):
        raise SystemExit("Run inside an isolated namespace using sudo unshare --net -- python3 -m tests.admin_https_stand")
    allowed = json.loads(CLIENT_IPS.read_text())["allowed_client_ips"]
    configured = {
        ipaddress.IPv4Network(line.split()[0])
        for line in ALLOWLIST.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    assert configured == {ipaddress.IPv4Network(addr) for addr in allowed}
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    for addr in (PUBLIC_IP, UNLISTED_IP, *allowed):
        subprocess.run(["ip", "address", "add", addr + "/32", "dev", "lo"], check=True)

    with tempfile.TemporaryDirectory(prefix="lease-https-stand-") as directory:
        root = Path(directory)
        passwd = subprocess.check_output(["openssl", "passwd", "-apr1", "-stdin"], input="test-password\n", text=True)
        (root / "passwd").write_text(f"stand:{passwd}")
        (root / "proxy.conf").write_text(f"proxy_set_header {admin.HEADER} synthetic-lease-credential;\n")
        (root / "lease.conf").write_text(
            LEASE_CONFIG.read_text().replace("/etc/nginx/service-admin-secrets/lease.conf", str(root / "proxy.conf"))
        )
        shared = CONFIG.read_text()
        for before, after in (
            ("/etc/nginx/spotbridge-admin.htpasswd", str(root / "passwd")),
            ("/etc/nginx/spotbridge-admin-public.d/*.conf", str(root / "lease.conf")),
            ("include /etc/nginx/service-admin-secrets/spotbridge2.conf;", ""),
        ):
            assert before in shared
            shared = shared.replace(before, after)
        config = root / "nginx.conf"
        config.write_text(
            "daemon off; master_process off; error_log stderr crit; events {}\n"
            f"http {{\n access_log off; real_ip_header X-Forwarded-For; set_real_ip_from {UNLISTED_IP};\n"
            + shared
            + "\n}\n"
        )

        os.environ.update(LEASE_LAB_TOKEN="stand-lab", LEASE_SPOTBRIDGE_TOKEN="stand-spotbridge")
        config_path, state_path = Path("examples/simulator.json"), root / "state"
        load(config_path, state_path)
        with ThreadingHTTPServer(("127.0.0.1", 8722), Observer) as backend:
            backend.config_path, backend.state_path = config_path, state_path
            backend.proxy_token = b"synthetic-lease-credential"
            backend.received = []
            thread = threading.Thread(target=backend.serve_forever)
            thread.start()
            nginx = subprocess.Popen(["nginx", "-c", str(config), "-p", directory, "-g", f"pid {root}/nginx.pid;"])
            try:
                for _ in range(50):
                    if nginx.poll() is not None:
                        raise RuntimeError("Test nginx exited")
                    try:
                        with socket.create_connection((PUBLIC_IP, PUBLIC_PORT), timeout=0.1):
                            break
                    except ConnectionRefusedError:
                        time.sleep(0.05)
                verify(allowed, backend.received)
            finally:
                nginx.terminate()
                nginx.wait(timeout=5)
                backend.shutdown()
                thread.join()


if __name__ == "__main__":
    run()
