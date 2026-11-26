"""Check a GCE lease candidate using only read requests and saved tariff rates."""

import argparse
import json
import os
import re
import sys
import uuid
from decimal import Decimal
from pathlib import Path

from . import catalog, prices
from .common import Problem, load_config, stamp, utc, validate
from .gce import DISCOVERY, ComputeTransport, GoogleCompute, insert_body
from .provider import ProviderError
from .service import allocation_spec


def architecture(resource, expected, kind):
    reported = resource.get("architecture")
    if reported in (None, "", "ARCHITECTURE_UNSPECIFIED", "UNDEFINED_ARCHITECTURE"):
        return None
    actual = {"X86_64": "x86_64", "ARM64": "aarch64"}.get(str(reported))
    if actual != expected:
        raise ProviderError(f"{kind}-architecture", f"Compute {kind} architecture differs from the configured profile", False)
    return actual


def check_image(provider, spec, boot, expected_architecture):
    reference = re.fullmatch(
        r"(?:(?:https://(?:compute|www)\.googleapis\.com/compute/v1/)?projects/([a-z0-9-]+)/)?"
        r"global/images/(family/)?([a-z0-9-]+)", boot["sourceImage"],
    )
    if reference is None:
        raise ProviderError("image-reference", "Expected a Compute Engine image or image family reference", False)
    project, family, name = reference.groups()
    method, param = ("images.getFromFamily", "family") if family else ("images.get", "image")
    image = provider.call(method, spec, params={"project": project or spec["project"], param: name})
    try:
        disk_size = int(str(image["diskSizeGb"]))
    except (KeyError, ValueError):
        raise ProviderError("image-size-unverified", "Compute did not report the restored boot image size") from None
    if (
        image.get("status") != "READY"
        or not image.get("name")
        or (family and image.get("family") != name)
        or (not family and image["name"] != name)
    ):
        raise ProviderError("image-not-ready", "Compute did not return the expected ready boot image", False)
    if not 0 < disk_size <= int(boot["diskSizeGb"]):
        raise ProviderError("boot-disk-size", "Boot image does not fit the configured lease disk", False)
    return dict(project=project or spec["project"], name=image["name"], disk_size_gb=disk_size,
                lease_disk_size_gb=int(boot["diskSizeGb"]),
                architecture=architecture(image, expected_architecture, "image"))


def check(config, owner, request, transport, now):
    validate("LeaseCreate", request)
    if config["provider"] != "gce":
        raise Problem(400, "preflight-provider", "Use an isolated GCE candidate configuration")
    policy = config["projects"].get(owner)
    if policy is None:
        raise Problem(404, "preflight-project", "Project is absent from the candidate configuration")
    option = catalog.exact(config, policy, request)
    spec = allocation_spec(config, policy, request, option, str(uuid.uuid4()), str(uuid.uuid4()))
    boot = insert_body(spec)["disks"][0]["initializeParams"]

    def read(method, path, query, body, api="compute"):
        if method != "GET" or body is not None:
            raise RuntimeError("Preflight requires read-only provider requests")
        return transport(method, path, query, body, api)

    provider = GoogleCompute(read)
    provider.verify_placement(spec)
    machine = provider.call("machineTypes.get", spec, params={"machineType": spec["machine"]})
    expected = config["machines"][spec["machine"]]
    if (
        machine.get("name") != spec["machine"]
        or machine.get("zone", "").rsplit("/", 1)[-1] != spec["zone"]
        or machine.get("guestCpus") != expected["vcpu"]
        or machine.get("memoryMb") != expected["ram_mib"]
    ):
        raise ProviderError("machine-mismatch", "Compute machine type differs from the configured name, zone or size", False)
    machine_architecture = architecture(machine, expected["arch"], "machine")
    image = check_image(provider, spec, boot, expected["arch"])
    charges = [row for row in catalog.estimates(config, option, 1, None, now) if row["item"] != "traffic"]
    amount = catalog.total(charges)
    limit = policy["max_hourly_usd"]
    return dict(
        checked_at=stamp(now), discovery_revision=DISCOVERY["revision"], option=option,
        project=spec["project"], project_number=spec["project_number"], subnetwork=spec["subnet"],
        expected_architecture=expected["arch"],
        machine=dict(vcpus=machine["guestCpus"], ram_mib=machine["memoryMb"], architecture=machine_architecture),
        image=image,
        pricing=dict(charges=charges, hourly_usd=format(amount, "f") if amount is not None else None,
                     policy_hourly_limit_usd=limit, within_policy=amount <= Decimal(limit) if amount is not None else None,
                     image_transfer=prices.image_transfer(config, option, now)),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--request", required=True, type=Path)
    args = parser.parse_args()
    token = os.environ.get("LEASE_GOOGLE_TOKEN_FILE")
    if not token:
        parser.error("Set LEASE_GOOGLE_TOKEN_FILE")
    config = load_config(args.config)
    tariff_path = args.config.parent / config["tariffs_file"] if "tariffs_file" in config else None
    try:
        report = check(prices.with_tariffs(config, tariff_path), args.owner,
                       json.loads(args.request.read_text()), ComputeTransport(token), utc())
    except Problem as exc:
        sys.exit(json.dumps(exc.body))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
