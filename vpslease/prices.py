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
