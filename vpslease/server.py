import argparse
import hmac
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from .common import Problem, canonical
from .service import Service
from .simulator import Simulator
from .worker import Worker


def load(config, directory):
    cfg = json.loads(Path(config).read_text())
    if cfg["provider"] != "simulator":
        raise ValueError("This listener requires the simulator profile")
    tokens = {}
    for owner, policy in cfg["projects"].items():
        value = os.environ.get(policy["token_env"])
        if not value or not value.isascii() or value.strip() != value or value in tokens:
            raise ValueError(f"Set a distinct ASCII bearer token in {policy['token_env']}")
        tokens[value] = owner
    directory = Path(directory)
    provider = Simulator(directory / "simulator.sqlite")
    return Service(directory / "leases.sqlite", cfg, provider), tokens


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # Raw URLs and request bodies are not audit records.

    def dispatch(self):
        service, tokens = self.server.service, self.server.tokens
        auth = self.headers.get("Authorization", "").encode("latin-1")
        owner = next((o for token, o in tokens.items()
                      if hmac.compare_digest(auth, ("Bearer " + token).encode("ascii"))), None)
        if owner is None:
            raise Problem(401, "unauthorized", "Valid project bearer token required")
        url = urlsplit(self.path)
        path = url.path.split("/")
        if len(path) not in (3, 4) or path[:2] != ["", "v1"]:
            raise Problem(404, "not-found", "Unknown API route")
        name = path[2]
        params = dict(parse_qsl(url.query, strict_parsing=True, max_num_fields=25))
        if self.command == "GET" and name == "lease-catalog" and len(path) == 3:
            allowed = {"purpose","country","region","zone","architecture","machine_type","image","template_id",
                       "market","tier","family","min_vcpus","min_ram_mib"}
            if params.keys() - allowed:
                raise Problem(400, "invalid-filter", "Unknown catalog filter")
            for k in ("min_vcpus", "min_ram_mib"):
                if k in params:
                    params[k] = int(params[k])
            return 200, service.options(owner, params)
        if self.command == "POST" and name == "lease-plans" and len(path) == 3:
            return 200, service.plan(owner, self.body())
        if name not in ("leases", "lease-groups"):
            raise Problem(404, "not-found", "Unknown API route")
        group = name == "lease-groups"
        if self.command == "GET" and len(path) == 3:
            return 200, service.list(owner, group, params.get("cursor", ""), int(params.get("limit", 50)))
        if len(path) != 4:
            raise Problem(405, "method", "Unsupported method")
        key = path[3]
        if self.command == "GET":
            return 200, service.get(owner, key, group)
        if self.command == "PUT":
            view = service.put(owner, key, self.body(), group)
        elif self.command == "DELETE":
            view = service.delete(owner, key, group)
        else:
            raise Problem(405, "method", "Unsupported method")
        return (202 if view["phase"] in ("requested", "allocating", "deleting") else 200), view

    def body(self):
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= 256 * 1024:
            raise Problem(413, "body-size", "Expected a JSON body up to 256 KiB")
        if self.headers.get_content_type() != "application/json":
            raise Problem(415, "content-type", "Expected application/json")
        value = json.loads(self.rfile.read(length))
        canonical(value)  # Reject non-finite numeric input before validation/pricing.
        return value

    def handle_api(self):
        self.connection.settimeout(10)
        try:
            status, value = self.dispatch()
        except Problem as exc:
            status, value = exc.status, exc.body
        except (ValueError, OverflowError, RecursionError):
            status, value = 400, dict(code="invalid-input", message="Invalid JSON or parameter", retryable=False)
        except Exception:
            import logging
            logging.exception("Request failed")
            status, value = 500, dict(code="internal-error", message="Request interrupted", retryable=True)
        data = canonical(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_DELETE = handle_api


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="examples/simulator.json")
    parser.add_argument("--state", default="state")
    parser.add_argument("--port", type=int, default=8710)
    args = parser.parse_args()
    # The runtime DB belongs to the service account; the source tree remains group writable.
    os.umask(0o077)
    service, tokens = load(args.config, args.state)
    stop = threading.Event()
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.service, server.tokens = service, tokens
        thread = threading.Thread(target=Worker(service).run, args=(stop, 0.25))
        thread.start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            thread.join()


if __name__ == "__main__":
    main()
