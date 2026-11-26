import argparse
import json
import math
import os
import sys
import time
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler

from .common import identifier, Problem


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def retryable_status(status, data):
    if status not in (429, 500, 502, 503, 504):
        return False
    try:
        error = json.loads(data)
    except ValueError:
        error = None
    if isinstance(error, dict) and "retryable" in error:
        return error["retryable"] is True
    return status in (429, 502, 503, 504)


def released(view, group):
    if view["phase"] != "deleted":
        return False
    members = view["members"] if group else (view,)
    return all(member["phase"] == "deleted" and member.get("cleanup_pending") is False for member in members)


def main():
    parser = argparse.ArgumentParser(prog="vps-lease")
    parser.add_argument("--url", default=os.getenv("VPS_LEASE_URL", "http://127.0.0.1:8710"))
    sub = parser.add_subparsers(dest="cmd", required=True)
    filters = (
        "purpose",
        "country",
        "region",
        "zone",
        "architecture",
        "min-vcpus",
        "min-ram-mib",
        "image",
        "os",
        "template-id",
        "machine-type",
        "family",
        "tier",
        "market",
    )
    for command in ("catalog", "images"):
        command_parser = sub.add_parser(command)
        for name in filters:
            command_parser.add_argument("--" + name)
    for cmd in ("plan", "create", "wait", "list", "show", "release"):
        p = sub.add_parser(cmd)
        if cmd != "plan":
            p.add_argument("--group", action="store_true")
        if cmd not in ("list", "plan"):
            p.add_argument("id", type=identifier)
        if cmd in ("plan", "create"):
            p.add_argument("file", type=argparse.FileType("r"))
        if cmd == "wait":
            p.add_argument("--until", choices=["ready", "deleted"], default="ready")
            p.add_argument("--timeout", type=float, default=60)
        if cmd == "list":
            p.add_argument("--cursor")
            p.add_argument("--limit", type=int)
    args = parser.parse_args()
    waiting = args.cmd == "wait"
    if waiting and (not math.isfinite(args.timeout) or args.timeout <= 0):
        parser.error("--timeout must be a positive number of seconds")
    token = os.environ.get("VPS_LEASE_TOKEN")
    host = urlsplit(args.url)
    if not token or not (
        host.scheme == "https"
        or (host.scheme == "http" and host.hostname in ("127.0.0.1", "localhost", "::1"))
    ):
        parser.error("Set VPS_LEASE_TOKEN and use HTTPS or a loopback HTTP URL")
    path = "/lease-groups" if getattr(args, "group", False) else "/leases"
    paths = {"catalog": "/lease-catalog", "images": "/lease-images", "plan": "/lease-plans"}
    path = paths.get(args.cmd, path)
    if hasattr(args, "id"):
        path += "/" + args.id
    if args.cmd in ("catalog", "images", "list"):
        filters = {k: v for k, v in vars(args).items() if k not in ("url", "cmd", "group") and v is not None}
        if filters:
            path += "?" + urlencode(filters)
    method = {"create": "PUT", "plan": "POST", "release": "DELETE"}.get(args.cmd, "GET")
    body = args.file.read().encode() if hasattr(args, "file") else None
    req = Request(
        args.url.rstrip("/") + "/v1" + path,
        method=method,
        data=body,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
    )
    opener = build_opener(NoRedirect())
    end = time.monotonic() + getattr(args, "timeout", 10)
    last = "No status received"
    while (remaining := end - time.monotonic()) > 0:
        try:
            with opener.open(req, timeout=min(10, remaining)) as response:
                view = json.load(response)
        except HTTPError as exc:
            with exc:
                try:
                    last = exc.read().decode(errors="replace") or f"HTTP {exc.code}"
                except (ConnectionError, TimeoutError, IncompleteRead):
                    last = f"HTTP {exc.code} with an incomplete response"
            if not waiting or not retryable_status(exc.code, last):
                sys.exit(last)
        except (URLError, ConnectionError, TimeoutError, IncompleteRead) as exc:
            last = str(exc)
            cause = exc.reason if isinstance(exc, URLError) else exc
            if not waiting or not isinstance(cause, (ConnectionError, TimeoutError, IncompleteRead)):
                sys.exit(last)
        else:
            if not waiting or (
                args.until == "ready" and view["phase"] in ("ready", "resource_ready")
            ) or (
                args.until == "deleted" and released(view, args.group)
            ):
                print(json.dumps(view, indent=2))
                return
            last = json.dumps(view)
            if args.until == "ready" and view["phase"] in ("partial", "failed", "preempted", "deleting", "deleted"):
                sys.exit(last)
        time.sleep(min(0.25, max(0, end - time.monotonic())))
    sys.exit("Wait timed out: " + last)


if __name__ == "__main__":
    try:
        main()
    except Problem as exc:
        sys.exit(str(exc))
