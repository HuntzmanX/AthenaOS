import importlib.util
import io
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]


class FakeResponse(io.StringIO):
    def __init__(self, body, status=None):
        super().__init__(json.dumps(body))
        self.status_code = status


class NetworkTests(unittest.TestCase):
    def setUp(self):
        self.request = types.SimpleNamespace()
        modules = {
            "ujson": json,
            "config": types.SimpleNamespace(MAX_ASSET_BYTES=900000, DOWNLOAD_CHUNK_BYTES=1024),
            "inky_helper": types.SimpleNamespace(),
            "secrets": types.SimpleNamespace(
                WIFI_PASSWORD="test", WIFI_SSID="test", ATHENA_API_BASE="https://example.test",
                ATHENA_API_TOKEN="test+& #/%é", ATHENA_DEVICE_ID="athena",
            ),
            "urllib.urequest": self.request,
        }
        spec = importlib.util.spec_from_file_location("athena_networking_test", ROOT / "device/networking.py")
        self.net = importlib.util.module_from_spec(spec)
        import urllib
        with patch.dict(sys.modules, modules), patch.object(urllib, "urequest", self.request, create=True):
            spec.loader.exec_module(self.net)

    def test_query_token_round_trip(self):
        url = self.net._with_auth("https://example.test/current")
        self.assertEqual(parse_qs(urlsplit(url).query)["token"], ["test+& #/%é"])
        self.assertEqual(parse_qs(urlsplit(url).query)["device"], ["athena"])

    def test_error_body_rejected_even_without_status(self):
        reply = FakeResponse({"error": "Unauthorised"})
        self.request.urlopen = lambda url: reply
        with self.assertRaisesRegex(RuntimeError, "authentication failed"):
            self.net.fetch_current()
        self.assertTrue(reply.closed)

    def test_http_401_rejected(self):
        reply = FakeResponse({"error": "Unauthorised"}, 401)
        self.request.urlopen = lambda url: reply
        with self.assertRaisesRegex(RuntimeError, "HTTP 401"):
            self.net.fetch_current()
        self.assertTrue(reply.closed)

    def test_valid_response(self):
        scene = {"revision": "new", "type": "markdown", "text": "# Hello"}
        reply = FakeResponse(scene, 200)
        self.request.urlopen = lambda url: reply
        self.assertEqual(self.net.fetch_current(), scene)
        self.assertTrue(reply.closed)

    def test_invalid_revision_rejected(self):
        with self.assertRaisesRegex(ValueError, "revision"):
            self.net._validate_scene({"type": "markdown", "text": "Hello"})

    def test_assets_are_mailbox_only(self):
        self.assertIn("/assets/a%2Fb.jpg?", self.net.asset_url("/assets/a%2Fb.jpg"))
        with self.assertRaises(ValueError):
            self.net.asset_url("https://other.test/assets/image.jpg")


if __name__ == "__main__":
    unittest.main()
