import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import support  # noqa: E402
from traegw.catalog import CatalogError, ModelCatalog, parse_catalog  # noqa: E402
from traegw.config import GatewayConfig  # noqa: E402
from traegw.pool import AccountPool  # noqa: E402


class ParseCatalogTests(unittest.TestCase):
    def test_nested_extraction_dedupes(self):
        payload = {
            "Result": {
                "config_list": [
                    {"config_name": "m1", "model_name": "raw-1", "display_name": "Model One", "toolcall_compatible": True},
                    {"config_name": "m1", "model_name": "dupe"},
                    {"config_name": "m2", "displayName": {"display_name": "Model Two"}, "multimodal": True},
                ]
            }
        }
        models = parse_catalog(payload, "solo_work_lite")
        self.assertEqual([m["id"] for m in models], ["m1", "m2"])
        self.assertEqual(models[0]["display_name"], "Model One")
        self.assertEqual(models[0]["upstream_model"], "raw-1")
        self.assertEqual(models[0]["function"], "solo_work_lite")
        self.assertTrue(models[0]["toolcall_compatible"])
        self.assertEqual(models[1]["display_name"], "Model Two")
        self.assertTrue(models[1]["multimodal"])
        for item in models:
            self.assertEqual(item["object"], "model")
            self.assertEqual(item["owned_by"], "trae")


class CatalogFetchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = support.start_fake()

    @classmethod
    def tearDownClass(cls):
        cls.fake.shutdown()
        cls.fake.server_close()

    def _catalog(self, **kw):
        cfg = GatewayConfig(host="127.0.0.1", port=0, upstream_hosts=[self.fake.url], models=["demo-model"])
        cfg.model_discovery = True
        for key, value in kw.items():
            setattr(cfg, key, value)
        pool = AccountPool([support.acct("primary", "cn-ok")])
        return cfg, pool, ModelCatalog(cfg)

    def test_refresh_default_function_and_list_models(self):
        cfg, pool, catalog = self._catalog()
        result = catalog.refresh(pool)
        self.assertTrue(result["ok"])
        self.assertEqual(result["function"], "solo_work_lite")
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["source"], "primary")
        ids = [m["id"] for m in catalog.list_models(pool)]
        self.assertEqual(ids, ["demo-model", "catalog-alpha", "catalog-beta"])
        models = catalog.list_models(pool)
        self.assertEqual(models[0]["source"], "config")
        self.assertEqual(models[1]["source"], "catalog")
        call = self.fake.catalog_calls[-1]
        self.assertEqual(call["body"]["function"], "solo_work_lite")
        self.assertEqual(call["body"]["poly_prompt"], True)

    def test_refresh_other_function(self):
        cfg, pool, catalog = self._catalog()
        result = catalog.refresh(pool, "chat_v3")
        self.assertEqual(result["count"], 1)
        self.assertEqual([m["id"] for m in catalog.list_models(pool)], ["demo-model", "catalog-gamma"])
        snap = catalog.snapshot()
        self.assertEqual(snap["function"], "chat_v3")
        self.assertEqual(snap["count"], 1)
        self.assertFalse(snap["enabled"] is False)

    def test_ensure_skips_when_disabled(self):
        cfg, pool, catalog = self._catalog(model_discovery=False)
        self.assertEqual([m["id"] for m in catalog.list_models(pool)], ["demo-model"])
        self.assertEqual(len(self.fake.catalog_calls), 0)

    def test_refresh_unreachable_raises(self):
        cfg = GatewayConfig(host="127.0.0.1", port=0, upstream_hosts=["http://127.0.0.1:9"], models=[])
        cfg.model_discovery = True
        pool = AccountPool([support.acct("primary", "cn-ok")])
        catalog = ModelCatalog(cfg)
        with self.assertRaises(CatalogError):
            catalog.refresh(pool)


if __name__ == "__main__":
    unittest.main()
