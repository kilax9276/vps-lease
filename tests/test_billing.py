import copy
import json
import tempfile
import unittest
from pathlib import Path

from vpslease.billing import refresh, snapshot
from vpslease.common import utc


class BillingTests(unittest.TestCase):
    def test_mapped_skus_pages_unit_currency_location_and_tiers(self):
        opt = dict(geo=dict(country="DE", region="europe-west3", zone="europe-west3-a"))
        expr = dict(
            usageUnit="GiBy.mo", tieredRates=[dict(unitPrice=dict(currencyCode="USD", nanos=73000000))]
        )
        sku = dict(
            skuId="sku-1",
            name="services/example/skus/sku-1",
            serviceRegions=["europe-west3"],
            pricingInfo=[dict(pricingExpression=expr)],
            category=dict(usageType="OnDemand"),
        )
        component = dict(
            sku="sku-1", usage_type="OnDemand", billing_unit="GiBy.mo", estimate_units_per_billing_unit="730"
        )
        bindings = [dict(option=opt, components=dict(pd=component, cpu={**component, "sku": "missing"}))]

        def read(value):
            def fetch(cursor):
                return {"skus": [value]} if cursor else {"nextPageToken": "second"}

            return snapshot(bindings, fetch, utc())[0]["rates"]

        rates = read(sku)
        self.assertEqual(rates["pd"]["usd_per_unit"], "0.0001")
        self.assertNotIn("cpu", rates)
        for override in (dict(serviceRegions=["other"]), dict(category=dict(usageType="Preemptible"))):
            self.assertFalse(read({**sku, **override}))
        tiered = copy.deepcopy(sku)
        tiered["pricingInfo"][0]["pricingExpression"]["tieredRates"] = [
            dict(startUsageAmount=0, unitPrice=dict(currencyCode="USD", nanos=0)),
            dict(startUsageAmount=30, unitPrice=dict(currencyCode="USD", nanos=73000000)),
        ]
        self.assertFalse(read(tiered))
        component["tier_policy"] = "upper_bound"
        rate = read(tiered)["pd"]
        self.assertEqual(rate["usd_per_unit"], "0.0001")
        self.assertTrue(rate["source"].endswith(" (upper tier bound)"))

        # The largest rate can occur in the middle of the pricing schedule.
        tiers = tiered["pricingInfo"][0]["pricingExpression"]["tieredRates"]
        tiers.append(dict(startUsageAmount=80, unitPrice=dict(currencyCode="USD", nanos=50000000)))
        self.assertEqual(read(tiered)["pd"]["usd_per_unit"], "0.0001")

        # Google also represents a free initial interval by omitting the zero tier.
        tiers.pop(0)
        self.assertEqual(read(tiered)["pd"]["usd_per_unit"], "0.0001")
        tiers[1]["startUsageAmount"] = tiers[0]["startUsageAmount"]
        self.assertFalse(read(tiered))

    def test_incomplete_refresh_preserves_previous_snapshot(self):
        option = dict(geo=dict(region="europe-west3"), market="spot", machine_type="e2-micro")
        spec = dict(sku="sku-cpu", usage_type="Preemptible", billing_unit="h", estimate_units_per_billing_unit=1)
        bindings = [dict(option=option, components=dict(cpu=spec, egress={**spec, "sku": "sku-egress"}))]
        price = dict(currencyCode="USD", nanos=25000000)
        sku = dict(skuId="sku-cpu", name="test-sku", serviceRegions=["europe-west3"],
                   category=dict(usageType="Preemptible"),
                   pricingInfo=[dict(pricingExpression=dict(usageUnit="h", tieredRates=[dict(unitPrice=price)]))])
        with tempfile.TemporaryDirectory() as state:
            target = Path(state) / "tariffs.json"
            refresh(bindings, lambda _: {"skus": [sku]}, utc(), target)
            before = target.read_bytes()
            rates = json.loads(before)[0]["rates"]
            self.assertEqual(rates["cpu"]["usd_per_unit"], "0.025")
            self.assertNotIn("egress", rates)
            with self.assertRaisesRegex(RuntimeError, "Tariff refresh incomplete.*cpu"):
                refresh(bindings, lambda _: {"skus": []}, utc(), target)
            self.assertEqual(target.read_bytes(), before)
