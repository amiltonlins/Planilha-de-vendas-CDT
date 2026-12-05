import unittest
from datetime import date
from unittest.mock import patch

import painel_persistence as persistence


class RemotePayloadCacheTests(unittest.TestCase):
    def setUp(self):
        self.original_config = persistence._remote_config
        persistence._remote_config = {
            "url": "https://example.supabase.co",
            "publishable_key": "public-test-key",
            "storage_token": "test-token",
        }
        persistence._clear_remote_payload_cache()

    def tearDown(self):
        persistence._remote_config = self.original_config
        persistence._clear_remote_payload_cache()

    def test_reuses_fresh_remote_payload_and_returns_isolated_copies(self):
        response = [{"payload": {"version": 1, "items": ["original"]}}]
        with patch.object(persistence, "_request", return_value=response) as request:
            first = persistence.load_remote_payload()
            first["items"].append("local mutation")
            second = persistence.load_remote_payload()

            self.assertEqual(second, {"version": 1, "items": ["original"]})
            self.assertEqual(request.call_count, 1)

            refreshed = persistence.load_remote_payload(force_refresh=True)
            self.assertEqual(refreshed["version"], 1)
            self.assertEqual(request.call_count, 2)

    def test_successful_save_invalidates_remote_payload_cache(self):
        response = [{"payload": {"version": 1}}]
        with patch.object(persistence, "_request", side_effect=[response, None, response]) as request:
            persistence.load_remote_payload()
            persistence.save_remote_payload({"version": 2})
            persistence.load_remote_payload()

        self.assertEqual(request.call_count, 3)
        self.assertEqual(request.call_args_list[1].args[0], "POST")
        self.assertEqual(request.call_args_list[2].args[0], "GET")


class CommercialSummaryCacheTests(unittest.TestCase):
    def test_same_inputs_reuse_summary_and_changed_config_recalculates(self):
        import app_core

        app_core._SUMMARY_CACHE_FUNCTION = None
        rows = [{"data_venda": date(2026, 12, 1), "vendedor": "Teste"}]
        cfg = {"mes": 12, "ano": 2026, "dia_referencia": 5}

        with patch.object(
            app_core,
            "_summarize_uncached",
            return_value=([], [], [], "abaixo_1000"),
        ) as calculate:
            app_core.summarize(rows, cfg)
            app_core.summarize(rows, cfg)
            self.assertEqual(calculate.call_count, 1)

            changed_cfg = dict(cfg, dia_referencia=6)
            app_core.summarize(rows, changed_cfg)
            self.assertEqual(calculate.call_count, 2)

        app_core._SUMMARY_CACHE_FUNCTION = None


if __name__ == "__main__":
    unittest.main()
