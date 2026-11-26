"""Price snapshots are supplied by the service operator for exact approved GCE options."""

import json
from decimal import Decimal, InvalidOperation

from .common import canonical, instant, stamp


def _snapshot(path):
    rows = json.loads(path.read_text())
    if not isinstance(rows, list):
        raise ValueError("Tariff snapshot must be a list")
    selections = set()
    for row in rows:
        option, rates = row["option"], row["rates"]
        if not isinstance(option, dict) or not isinstance(rates, dict):
            raise ValueError("Tariff snapshot contains a malformed option")
        key = canonical(option)
        if key in selections:
            raise ValueError("Tariff snapshot contains duplicate options")
        selections.add(key)
        for rate in rates.values():
            amount = Decimal(str(rate["usd_per_unit"]))
            source = rate["source"]
            if (not amount.is_finite() or amount < 0 or not instant(rate["observed_at"]).tzinfo
                    or not isinstance(source, str) or not 1 <= len(source) <= 200):
                raise ValueError("Tariff snapshot contains a malformed rate")
    return rows


def with_tariffs(config, path):
    """Read one atomic snapshot per request without changing the shared configuration."""
    if path is None:
        return config
    try:
        rates = _snapshot(path)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, InvalidOperation, RecursionError):
        # Inventory and cleanup do not depend on the price file. Unknown rates block new allocations.
        rates = []
    return {**config, "tariffs": rates}


def breakdown(cfg, option, hours, traffic, now):
    selection = {k: v for k, v in option.items() if k != "capacity"}
    tariff = next((x for x in cfg.get("tariffs", ()) if x["option"] == selection), {})
    size = cfg["machines"][option["machine_type"]]
    duration = Decimal(str(hours))
    vcpus = size["vcpu"]
    ram = Decimal(size["ram_mib"]) / 1024
    family = option["network"]["family"]
    usage = (
        ("cpu", "compute", duration * vcpus, f"{vcpus} vCPU x {hours} h"),
        ("ram", "compute", duration * ram, f"{ram} GiB RAM x {hours} h"),
        ("pd", "disk", duration * 10, f"10 GB pd-standard x {hours} h"),
        ("ipv4", "ipv4", duration if family != "ipv6" else 0, f"External IPv4 x {hours} h"),
        ("ipv6", "ipv6", duration if family != "ipv4" else 0, f"External IPv6 x {hours} h"),
        ("egress", "traffic", traffic, "Outbound GiB per VM over requested duration"),
    )
    rows = []
    for key, item, units, basis in usage:
        sku = tariff.get("rates", {}).get(key, {})
        amount = None
        source = sku.get("source", "No verified Google Billing SKU snapshot")
        observed = sku.get("observed_at", stamp(now))
        age = (now - instant(observed)).total_seconds()
        if units == 0:
            amount = Decimal(0)
        elif units is None:
            basis += " (volume unknown)"
        elif not 0 <= age <= cfg["price_max_age_seconds"]:
            basis += " (snapshot stale)"
        elif "usd_per_unit" in sku:
            rate = Decimal(sku["usd_per_unit"])
            if rate.is_finite() and rate >= 0:
                amount = rate * Decimal(str(units))
        row = dict(item=item, currency="USD", basis=basis, source=source, observed_at=observed)
        if amount is not None:
            row["amount"] = format(amount, "f")
        rows.append(row)
    return rows


def image_transfer(cfg, option, now):
    """Estimate one artifact download per VM, independently of VM egress."""
    template = cfg["templates"][option["template_id"]]
    transfer = template.get("image_transfer")
    row = dict(item="traffic", currency="USD", observed_at=stamp(now))
    if transfer is None:
        if "startup_script_file" in template or "startup_script" in template:
            row.update(
                basis="Image/artifact transfer once per VM (volume and source rate unknown)",
                source="No configured startup artifact estimate",
            )
        elif cfg["provider"] == "gce":
            row.update(
                basis="Compute Engine boot disk creation from sourceImage",
                source="https://cloud.google.com/compute/disks-image-pricing",
                amount="0",
            )
        else:
            row.update(basis="Simulated boot image creation", source="Simulator", amount="0")
        return row

    size = transfer.get("size_bytes")
    if size is not None and (type(size) is not int or not 0 <= size <= 2**63 - 1):
        raise ValueError("image_transfer.size_bytes must be a nonnegative integer")
    observed = transfer.get("observed_at")
    source = transfer.get("source")
    row.update(
        basis="Image/artifact transfer once per VM"
        + (f", {size} bytes" if size is not None else " (volume unknown)"),
        source=source or "No verified artifact source rate",
        observed_at=observed or stamp(now),
    )
    rate = transfer.get("usd_per_gib")
    if size == 0:
        row["amount"] = "0"
    elif size is not None and rate is not None and observed is not None and source:
        price = Decimal(str(rate))
        if not price.is_finite() or price < 0:
            raise ValueError("image_transfer.usd_per_gib must be finite and nonnegative")
        age = (now - instant(observed)).total_seconds()
        if 0 <= age <= cfg.get("price_max_age_seconds", 86400):
            row["amount"] = format(Decimal(size) / 1024**3 * price, "f")
        else:
            row["basis"] += " (source rate stale)"
    elif size is not None:
        row["basis"] += " (source rate unknown)"
    return row
