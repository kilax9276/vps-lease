"""Render the exact stand operations through the GCE adapter with an offline transport."""

import argparse
import json
import uuid
from pathlib import Path

from .catalog import exact
from .common import validate
from .gce import DISCOVERY, GoogleCompute
from .service import allocation_spec


def render(cfg, owner, request, lease, allocation):
    validate("LeaseCreate", request)
    p = cfg["projects"][owner]
    option = exact(cfg, p, request)
    spec = allocation_spec(cfg, p, request, option, lease, allocation)
    calls = []

    def offline(method, path, query, body, api="compute"):
        record = dict(api=api, method=method, path=path, query=query)
        if body is not None:
            record["body"] = body
        calls.append(record)
        if api == "resource-manager":
            return 200, dict(name=path, projectId=spec["project"], state="ACTIVE")
        if "/subnetworks/" in path:
            return 200, dict(
                name=spec["subnet"], region=spec["region"], stackType="IPV4_IPV6", ipv6AccessType="EXTERNAL"
            )
        target = path + ("/" + spec["name"] if method == "POST" else "")
        return 200, dict(
            name="operation-" + query["requestId"],
            operationType="insert" if method == "POST" else "delete",
            targetLink="https://compute.googleapis.com/compute/v1/" + target,
            clientOperationId=query["requestId"],
        )

    provider = GoogleCompute(offline)
    for action in ("insert", "delete-vm", "delete-disk"):
        provider.submit(spec, action, str(uuid.uuid5(uuid.UUID(allocation), action)))
    return dict(discovery_revision=DISCOVERY["revision"], provider="offline", calls=calls)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="examples/gce-stand.json")
    parser.add_argument("--owner", default="lab")
    parser.add_argument("--request", default="examples/gce-lease.json")
    args = parser.parse_args()
    result = render(
        json.loads(Path(args.config).read_text()),
        args.owner,
        json.loads(Path(args.request).read_text()),
        "c62cf852-0d7f-4093-8d30-6a3a8a016efb",
        "1009f842-d449-4631-8059-a913fa82491f",
    )
    print(json.dumps(result, indent=2))
