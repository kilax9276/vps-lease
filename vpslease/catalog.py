from datetime import timedelta
from decimal import Decimal
from itertools import product
from uuid import uuid4

from .common import Problem, stamp
from . import prices


def options(cfg, policy, filters=None):
    filters = filters or {}
    result = []
    for region, template, machine in product(policy["regions"], policy["templates"], cfg["machines"]):
        location, image, size = cfg["regions"][region], cfg["templates"][template], cfg["machines"][machine]
        if image["arch"] != size["arch"]:
            continue
        attrs = dict(
            country=location["country"],
            region=region,
            architecture=size["arch"],
            template_id=template,
            machine_type=machine,
            image=image["image"],
            os=image.get("os"),
        )
        if any(k in filters and filters[k] != v for k, v in attrs.items()):
            continue
        if filters.get("purpose", image["purposes"][0]) not in image["purposes"]:
            continue
        if size["vcpu"] < filters.get("min_vcpus", 0) or size["ram_mib"] < filters.get("min_ram_mib", 0):
            continue
        for zone, market, family, tier in product(
            location["zones"], policy["markets"], ("ipv4", "ipv6", "dual"), policy["tiers"]
        ):
            combo = dict(zone=zone, market=market, family=family, tier=tier)
            if any(k in filters and filters[k] != v for k, v in combo.items()):
                continue
            option = dict(
                geo=dict(country=location["country"], region=region, zone=zone),
                market=market,
                machine_type=machine,
                template_id=template,
                network=dict(family=family, tier=tier),
                capacity="unknown",
            )
            if cfg["provider"] == "gce" and option not in cfg["verified_options"]:
                continue
            result.append(option)
    return result


def images(cfg, policy, filters=None):
    available = {option["template_id"] for option in options(cfg, policy, filters)}
    found = []
    for template_id in sorted(available):
        template = cfg["templates"][template_id]
        row = dict(template_id=template_id, image=template["image"], architecture=template["arch"],
                   purposes=template["purposes"])
        if os_id := template.get("os"):
            row.update(os=os_id, os_label=template.get("os_label", os_id))
        found.append(row)
    return found


def exact(cfg, policy, req):
    found = options(cfg, policy, {**req["geo"], **req["network"], **req})
    if not found:
        raise Problem(422, "unavailable-option", "Selection is outside the project catalog")
    return found[0]


def estimates(cfg, option, hours, traffic, now):
    if cfg["provider"] == "gce":
        return prices.breakdown(cfg, option, hours, traffic, now)
    size = cfg["machines"][option["machine_type"]]
    hours = Decimal(str(hours))
    factor = Decimal("0.3") if option["market"] == "spot" else Decimal(1)
    family = option["network"]["family"]
    parts = []

    def part(item, basis, amount):
        row = dict(
            item=item,
            basis=basis,
            currency="USD",
            observed_at=stamp(now),
            source="simulator tariff v1 (synthetic)",
        )
        if amount is not None:
            row["amount"] = format(amount, "f")
        parts.append(row)

    for basis, rate, units in [
        ("vCPU-hours", size["cpu_hour"], size["vcpu"]),
        ("GiB RAM-hours", size["ram_gib_hour"], Decimal(size["ram_mib"]) / 1024),
    ]:
        amount = None if rate is None else hours * units * Decimal(rate) * factor
        part("compute", f"{units} x {hours} hours, {basis}", amount)
    part("disk", "10 GB boot disk x hours", hours * Decimal("0.0006"))
    part("ipv4", "Ephemeral external IPv4 x hours", hours * Decimal("0.005") * (family != "ipv6"))
    part("ipv6", "Ephemeral external IPv6 x hours", Decimal(0))
    rate = "0.08" if option["network"]["tier"] == "standard" else "0.12"
    part(
        "traffic",
        "Outbound GiB per VM over requested duration",
        None if traffic is None else Decimal(str(traffic)) * Decimal(rate),
    )
    return parts


def archive_bytes(config, template_id):
    size = config["templates"][template_id].get("image_transfer", {}).get("size_bytes")
    if size is not None and (type(size) is not int or not 0 <= size <= 2**63 - 1):
        raise ValueError("image_transfer.size_bytes must be a nonnegative integer")
    return size


def total(parts):
    if all("amount" in p for p in parts):
        return sum(Decimal(p["amount"]) for p in parts)
    return None


def plan(cfg, policy, req, now):
    if req["count"] > policy["quota"]:
        raise Problem(422, "quota", "Count exceeds project quota")
    pid = str(uuid4())
    candidates = []
    for opt in options(cfg, policy, {**req, **req["network"]}):
        if opt["market"] not in req["allowed_markets"]:
            continue
        if not any(loc.items() <= opt["geo"].items() for loc in req["allowed_locations"]):
            continue
        selection = {k: v for k, v in opt.items() if k != "capacity"}
        selection.update(purpose=req["purpose"], plan_id=pid)
        parts = estimates(cfg, opt, req.get("duration_hours", 1), req.get("egress_gib"), now)
        reasons = ["Capacity is determined at insert"]
        candidate = dict(request=selection, estimates=parts, capacity=opt["capacity"], reasons=reasons)
        amount = total(parts)
        if amount is None:
            reasons.extend(f"Missing {p['item']} estimate: {p['basis']}" for p in parts if "amount" not in p)
        else:
            candidate.update(
                per_node_total=format(amount, "f"), group_total=format(amount * req["count"], "f")
            )
        candidates.append(candidate)
    complete = bool(candidates) and all("per_node_total" in c for c in candidates)
    if req["strategy"] == "lowest_cost" and complete:
        candidates.sort(key=lambda c: Decimal(c["per_node_total"]))
    return dict(
        plan_id=pid,
        issued_at=stamp(now),
        valid_until=stamp(now + timedelta(minutes=10)),
        complete=complete,
        candidates=candidates,
    )
