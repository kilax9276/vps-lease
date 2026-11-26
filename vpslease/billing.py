"""Refresh explicitly mapped Compute Engine Billing SKUs to an operator-owned snapshot."""

import argparse
import http.client
import json
import os
import tempfile
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode

from .common import stamp, utc

COMPUTE = "/v1/services/6F81-5844-456A/skus"


def snapshot(bindings, fetch, now):
    wanted = {spec["sku"] for entry in bindings for spec in entry["components"].values()}
    skus = {}
    cursor = None
    while wanted - skus.keys():
        page = fetch(cursor)
        for sku in page.get("skus", []):
            if sku["skuId"] in wanted:
                skus[sku["skuId"]] = sku
        cursor = page.get("nextPageToken")
        if not cursor:
            break
    tariffs = []
    for entry in bindings:
        rates = {}
        region = entry["option"]["geo"]["region"]
        for component, spec in entry["components"].items():
            sku = skus.get(spec["sku"], {})
            locations = sku.get("serviceRegions", [])
            if region not in locations and "global" not in locations:
                continue
            if sku.get("category", {}).get("usageType") != spec["usage_type"]:
                continue
            info = sku.get("pricingInfo", [])
            if not info:
                continue
            expr = info[-1]["pricingExpression"]
            tiers = expr.get("tieredRates", [])
            if expr["usageUnit"] != spec["billing_unit"] or not tiers:
                continue
            thresholds = [Decimal(str(tier.get("startUsageAmount", 0))) for tier in tiers]
            if any(not start.is_finite() or start < 0 for start in thresholds):
                continue
            if any(left >= right for left, right in zip(thresholds, thresholds[1:])):
                continue
            tiered = len(tiers) > 1 or thresholds[0] != 0
            if tiered and spec.get("tier_policy") != "upper_bound":
                continue
            amounts = [tier["unitPrice"] for tier in tiers]
            if any(money["currencyCode"] != "USD" for money in amounts):
                continue
            prices = [
                Decimal(money.get("units", "0")) + Decimal(money.get("nanos", 0)) / 10**9
                for money in amounts
            ]
            factor = Decimal(spec["estimate_units_per_billing_unit"])
            if not factor.is_finite() or factor <= 0 or any(not p.is_finite() or p < 0 for p in prices):
                raise ValueError("Invalid SKU conversion or rate")
            source = "Google Cloud Billing " + sku["name"]
            if tiered:
                source += " (upper tier bound)"
            rates[component] = dict(
                usd_per_unit=format(max(prices) / factor, "f"),
                observed_at=stamp(now),
                source=source,
            )
            if component == "egress":
                rates[component]["tiers"] = [
                    dict(start_gib=format(start * factor, "f"), usd_per_gib=format(price / factor, "f"))
                    for start, price in zip(thresholds, prices)
                ]
        tariffs.append(dict(option=entry["option"], rates=rates))
    return tariffs


def fetch_page(token_file, cursor):
    query = {"currencyCode": "USD", "pageSize": 5000}
    if cursor:
        query["pageToken"] = cursor
    conn = http.client.HTTPSConnection("cloudbilling.googleapis.com", timeout=20)
    try:
        conn.request(
            "GET",
            COMPUTE + "?" + urlencode(query),
            headers={"Authorization": "Bearer " + token_file.read_text().strip()},
        )
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"Google Billing returned HTTP {response.status}")
        return json.load(response)
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("bindings", type=Path, help="Operator-approved regional SKU and unit mapping")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    bindings = json.loads(args.bindings.read_text())
    token_file = Path(os.environ["LEASE_GOOGLE_TOKEN_FILE"])
    refresh(bindings, lambda page: fetch_page(token_file, page), utc(), args.output)


def refresh(bindings, fetch, now, output):
    rates = snapshot(bindings, fetch, now)
    for entry, tariff in zip(bindings, rates):
        # Egress does not participate in admission. Refresh fixed prices even when its SKU is unavailable.
        missing = sorted(entry["components"].keys() - tariff["rates"].keys() - {"egress"})
        if missing:
            selected = entry["option"]
            raise RuntimeError(
                f"Tariff refresh incomplete for {selected['machine_type']} {selected['market']} "
                f"in {selected['geo']['region']}: {', '.join(missing)}"
            )
    with tempfile.NamedTemporaryFile(dir=output.parent, mode="w", delete=False) as f:
        try:
            json.dump(rates, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name, output)
        finally:
            Path(f.name).unlink(missing_ok=True)


if __name__ == "__main__":
    main()
