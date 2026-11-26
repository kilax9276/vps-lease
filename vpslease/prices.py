"""Price snapshots are supplied by the service operator for exact approved GCE options."""

from decimal import Decimal

from .common import instant, stamp


def breakdown(cfg, option, hours, traffic, now):
    selection = {k: v for k, v in option.items() if k != "capacity"}
    tariff = next((x for x in cfg["tariffs"] if x["option"] == selection), {})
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
