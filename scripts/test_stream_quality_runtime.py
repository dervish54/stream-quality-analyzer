import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from stream_quality.runtime import agy_environment


class AgyEnvironmentTests(unittest.TestCase):
    def test_proxy_is_added_to_agy_environment(self):
        proxy = "http://user:password@127.0.0.1:8080"
        with patch.dict(os.environ, {"AGY_PROXY_URL": proxy}, clear=True):
            environment = agy_environment()

        for name in (
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
            "http_proxy", "https_proxy", "all_proxy",
        ):
            self.assertEqual(environment[name], proxy)

    def test_socks5h_proxy_is_supported(self):
        proxy = "socks5h://user:password@127.0.0.1:1080"
        with patch.dict(os.environ, {"AGY_PROXY_URL": proxy}, clear=True):
            self.assertEqual(agy_environment()["ALL_PROXY"], proxy)

    def test_empty_proxy_does_not_add_proxy_variables(self):
        with patch("stream_quality.runtime._environment_value", return_value=""), patch.dict(
            os.environ, {}, clear=True
        ):
            environment = agy_environment()

        self.assertNotIn("HTTP_PROXY", environment)
        self.assertNotIn("HTTPS_PROXY", environment)

    def test_invalid_proxy_is_rejected(self):
        with patch.dict(os.environ, {"AGY_PROXY_URL": "127.0.0.1:8080"}, clear=True):
            with self.assertRaisesRegex(ValueError, r"HTTP\(S\) or SOCKS5 URL"):
                agy_environment()

    def test_named_account_uses_its_own_home_and_proxy(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "secondary"
            with patch.dict(os.environ, {
                "AGY_SECONDARY_PROFILE_DIR": str(profile),
                "AGY_PROXY_URL": "socks5h://127.0.0.1:1080",
            }, clear=True):
                environment = agy_environment("secondary")

            self.assertEqual(environment["HOME"], str(profile))
            self.assertEqual(environment["XDG_CONFIG_HOME"], str(profile / "config"))
            self.assertEqual(environment["ALL_PROXY"], "socks5h://127.0.0.1:1080")
            self.assertTrue((profile / "config").is_dir())


if __name__ == "__main__":
    unittest.main()
