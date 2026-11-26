import copy
import unittest

from vpslease.billing import snapshot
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
        tiered["pricingInfo"][0]["pricingExpression"]["tieredRates"] *= 2
        self.assertFalse(read(tiered))
