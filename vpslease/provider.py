"""The worker only addresses immutable project/zone/name references from the ledger."""

import ipaddress

from .common import Problem


class ProviderError(Problem):
    def __init__(self, code, message, retryable=True):
        super().__init__(503, code, message, retryable)


def labels(spec):
    return {"managed-by": "vps-lease", "lease-id": spec["lease"], "allocation": spec["allocation"]}


def owned(spec, item, recorded_id):
    numeric_id = str(item.get("id", ""))
    if (
        not numeric_id.isdigit()
        or (recorded_id and numeric_id != recorded_id)
        or item.get("name") != spec["name"]
        or item.get("zone", "").split("/")[-1] != spec["zone"]
        or not labels(spec).items() <= item.get("labels", {}).items()
    ):
        raise ProviderError(
            "ownership-mismatch", "Recorded resource identity differs from provider inventory"
        )
    return numeric_id


def resource_view(spec, vm):
    if vm["status"] != "RUNNING":
        return None
    nics = vm.get("networkInterfaces", [])
    if len(nics) != 1:
        return None
    nic = nics[0]
    family = spec["network"]["family"]
    if nic.get("stackType", "IPV4_ONLY") != stack(family):
        return None
    addresses = {}
    for f, config, address, version in (
        ("ipv4", "accessConfigs", "natIP", 4),
        ("ipv6", "ipv6AccessConfigs", "externalIpv6", 6),
    ):
        entries = nic.get(config, [])
        if family not in ("dual", f):
            if entries:
                return None
            continue
        if len(entries) != 1 or entries[0].get("networkTier") != spec["network"]["tier"].upper():
            return None
        try:
            addr = ipaddress.ip_address(entries[0].get(address))
        except ValueError:
            return None
        if addr.version != version or addr.is_unspecified or addr.is_loopback or addr.is_multicast:
            return None
        addresses[f] = str(addr)
    return dict(
        provider="gce",
        project_number=spec["project_number"],
        zone=spec["zone"],
        region=spec["region"],
        instance_id=str(vm["id"]),
        addresses=addresses,
    )


def stack(family):
    return {"ipv4": "IPV4_ONLY", "ipv6": "IPV6_ONLY", "dual": "IPV4_IPV6"}[family]
