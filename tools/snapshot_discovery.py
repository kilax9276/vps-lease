"""Extract fields used by the stand from an unmodified Google Compute v1 Discovery document."""

import argparse
import hashlib
import json
from pathlib import Path

FIELDS = {
    "Instance": "name machineType labels disks networkInterfaces metadata scheduling serviceAccounts",
    "AttachedDisk": "boot autoDelete initializeParams",
    "AttachedDiskInitializeParams": "diskName sourceImage diskSizeGb diskType labels",
    "Metadata": "items",
    "AccessConfig": "name type networkTier",
    "NetworkInterface": "stackType subnetwork accessConfigs ipv6AccessConfigs",
    "Scheduling": "provisioningModel instanceTerminationAction automaticRestart onHostMaintenance",
    "ServiceAccount": "email scopes",
}


def shape(node):
    result = {k: node[k] for k in ("type", "enum", "pattern") if k in node}
    if "$ref" in node:
        return {"$ref": "#/$defs/" + node["$ref"]}
    if "items" in node:
        result["items"] = shape(node["items"])
    if "additionalProperties" in node:
        result["additionalProperties"] = shape(node["additionalProperties"])
    if "properties" in node:
        result["properties"] = {k: shape(v) for k, v in node["properties"].items()}
        result["additionalProperties"] = False
    return result


def extract(raw):
    source = json.loads(raw)
    assert source["name"] == "compute" and source["version"] == "v1"
    routes = {}
    for resource, methods in {
        "instances": ["get", "insert", "delete"],
        "disks": ["get", "delete"],
        "zoneOperations": ["get", "list"],
        "subnetworks": ["get"],
        "machineTypes": ["get"],
        "images": ["get", "getFromFamily"],
    }.items():
        for method in methods:
            declaration = source["resources"][resource]["methods"][method]
            routes[resource + "." + method] = {
                k: declaration[k] for k in ("path", "httpMethod", "request") if k in declaration
            }
            routes[resource + "." + method]["parameters"] = sorted(declaration["parameters"])
    defs = {}
    for name, fields in FIELDS.items():
        props = source["schemas"][name]["properties"]
        defs[name] = shape({"type": "object", "properties": {k: props[k] for k in fields.split()}})
    return dict(
        url="https://www.googleapis.com/discovery/v1/apis/compute/v1/rest",
        revision=source["revision"],
        sha256=hashlib.sha256(raw).hexdigest(),
        methods=routes,
        schema={"$defs": defs, "$ref": "#/$defs/Instance"},
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("discovery", type=Path)
    args = parser.parse_args()
    print(json.dumps(extract(args.discovery.read_bytes()), indent=2, sort_keys=True))
