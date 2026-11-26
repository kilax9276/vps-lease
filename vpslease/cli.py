import argparse
import json
import os
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler

from .common import identifier, Problem


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def main():
    parser = argparse.ArgumentParser(prog="vps-lease")
    parser.add_argument("--url", default=os.getenv("VPS_LEASE_URL", "http://127.0.0.1:8710"))
    sub = parser.add_subparsers(dest="cmd", required=True)
    cat = sub.add_parser("catalog")
    for k in (
        "purpose",
        "country",
        "region",
        "zone",
        "architecture",
        "min-vcpus",
        "min-ram-mib",
        "image",
        "template-id",
        "machine-type",
        "family",
        "tier",
        "market",
    ):
        cat.add_argument("--" + k)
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
    token = os.environ.get("VPS_LEASE_TOKEN")
    host = urlsplit(args.url)
    if not token or not (
        host.scheme == "https"
        or (host.scheme == "http" and host.hostname in ("127.0.0.1", "localhost", "::1"))
    ):
        parser.error("Set VPS_LEASE_TOKEN and use HTTPS or a loopback HTTP URL")
    path = "/lease-groups" if getattr(args, "group", False) else "/leases"
    if args.cmd in ("catalog", "plan"):
        path = "/lease-catalog" if args.cmd == "catalog" else "/lease-plans"
    if hasattr(args, "id"):
        path += "/" + args.id
    if args.cmd in ("catalog", "list"):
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
    while True:
        try:
            with opener.open(req, timeout=max(0.1, min(10, end - time.monotonic()))) as response:
                view = json.load(response)
        except HTTPError as exc:
            sys.exit(exc.read().decode())
        except (URLError, TimeoutError) as exc:
            sys.exit(str(exc))
        if args.cmd != "wait" or view["phase"] in (
            ("ready", "resource_ready") if args.until == "ready" else ("deleted",)
        ):
            break
        if args.until == "ready" and view["phase"] in (
            "partial",
            "failed",
            "preempted",
            "deleting",
            "deleted",
        ):
            sys.exit(json.dumps(view))
        if time.monotonic() >= end:
            sys.exit("Wait timed out: " + json.dumps(view))
        time.sleep(0.25)
    print(json.dumps(view, indent=2))


if __name__ == "__main__":
    try:
        main()
    except Problem as exc:
        sys.exit(str(exc))
