"""Model transport tests use synthetic data and a stub HTTP service."""
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src/dwg-layer-standardizer"))
from cadlayer import semantic


class SemanticTransportTests(unittest.TestCase):
    def test_bad_https_configuration_disables_model_without_blocking_local_health(self):
        for url in ("http://127.0.0.1:8000/v1", "https://user:pw@example.invalid/v1",
                    "https://example.invalid/v1?key=x", "https://example.invalid:0/v1"):
            with self.subTest(url=url), patch.dict(os.environ, {"OPENAI_API_KEY": "fixture", "CADLAYER_AI_BASE_URL": url}):
                self.assertFalse(semantic.configuration()["available"])
                self.assertIsNone(semantic.configuration()["base_url"])
                with patch.object(semantic.MODEL_HTTP, "open") as send, self.assertRaisesRegex(ValueError, "HTTPS"):
                    semantic._request_batch([], {"layers": []})
                send.assert_not_called()

    def test_auth_redirect_is_never_followed_or_retried(self):
        request = Request("https://provider.invalid/responses", data=b"{}")
        redirect = HTTPError(request.full_url, 302, "Moved", {"Location": "https://other.invalid"}, BytesIO())
        self.assertIsNone(semantic.NoModelRedirect().redirect_request(
            request, None, 302, "Moved", redirect.headers, "https://other.invalid"))
        with patch.object(semantic.MODEL_HTTP, "open", side_effect=redirect) as send:
            with self.assertRaisesRegex(ValueError, "重新導向"):
                semantic._read_model_response(request)
        send.assert_called_once()

    def test_retries_transient_status_within_budget(self):
        request = Request("https://provider.invalid/responses", data=b"{}")
        issues = [HTTPError(request.full_url, 429, "Busy", {"Retry-After": "1"}, BytesIO()),
                  HTTPError(request.full_url, 503, "Busy", {}, BytesIO()), BytesIO(b'{"ok":true}')]
        with patch.object(semantic.MODEL_HTTP, "open", side_effect=issues) as send, patch.object(semantic, "sleep") as delay:
            self.assertEqual(semantic._read_model_response(request), {"ok": True})
        self.assertEqual(send.call_count, 3)
        self.assertEqual([call.args[0] for call in delay.call_args_list], [1, 2])

    def test_text_and_attribute_values_are_included_only_when_requested(self):
        layer = {"name": "fixture", "text_value_samples": ["fixture-text"],
                 "attribute_value_samples": {"tag": ["fixture-value"]}, "attribute_tags": {"tag": 1}}
        for include in (False, True):
            with self.subTest(include=include), patch.dict(os.environ, {
                "OPENAI_API_KEY": "fixture", "CADLAYER_AI_BASE_URL": "https://provider.invalid/v1/",
            }):
                response = BytesIO(json.dumps({"id": "fixture", "output_text": json.dumps({"suggestions": []})}).encode())
                with patch.object(semantic.MODEL_HTTP, "open", return_value=response) as send:
                    semantic._request_batch([layer], {"layers": []}, include)
                request = send.call_args.args[0]
                body = json.loads(request.data)
                evidence = json.loads(body["input"])["source_layers"][0]
                self.assertEqual(request.full_url, "https://provider.invalid/v1/responses")
                self.assertEqual("text_value_samples" in evidence, include)
                self.assertEqual("attribute_value_samples" in evidence, include)
                self.assertEqual("text and block attribute values" in body["instructions"], include)
                self.assertEqual(evidence["attribute_tags"], {"tag": 1})

    def test_missing_model_suggestion_has_an_explicit_engine_and_no_target(self):
        inventory = {"layers": [{"name": "fixture"}]}
        with patch.object(semantic, "suggest", return_value=[]), patch.object(semantic, "_request_batch", return_value=([], "fixture")):
            result = semantic.semantic_suggest(inventory, {"layers": [{"name": "A-wall"}]})
        row = result["suggestions"][0]
        self.assertEqual((row["source"], row["engine"], row["status"], row["target"]),
                         ("fixture", "semantic-model", "unknown", None))
