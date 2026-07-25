import tempfile
import unittest
from pathlib import Path

from hidemyemail_generator.main import _browser_cookie_header, load_cookie_context


class CookieContextTests(unittest.TestCase):
    def test_serializes_browser_cookies_for_request_header(self):
        self.assertEqual(
            _browser_cookie_header(
                [
                    {"name": "X-APPLE-WEBAUTH-USER", "value": "account"},
                    {"name": "session", "value": "private"},
                    {"name": "", "value": "ignored"},
                ]
            ),
            "X-APPLE-WEBAUTH-USER=account; session=private",
        )

    def test_empty_cookie_file_returns_empty_cookie(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cookie_file = Path(tmpdir) / "cookies.txt"
            cookie_file.write_text("", encoding="utf-8")

            cookie, maildomain_host = load_cookie_context(str(cookie_file), "global")

            self.assertEqual(cookie, "")
            self.assertEqual(maildomain_host, "")


if __name__ == "__main__":
    unittest.main()
