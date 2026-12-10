import unittest
from unittest.mock import patch

from codee.lib.web_access import is_own_origin, origin_of, signed_in_user

PUBLIC = "https://codee.example.com"


class WebAccessTest(unittest.TestCase):
    def test_signed_in_user(self) -> None:
        self.assertEqual(
            signed_in_user({"x-forwarded-email": " Ann@Example.com "}),
            "ann@example.com")
        self.assertEqual(signed_in_user({}), "")

    def test_origin_has_no_path(self) -> None:
        self.assertEqual(origin_of("https://Codee.example.com/codee"), PUBLIC)

    def test_own_origin(self) -> None:
        local = "localhost:8501"
        cases = [
            # origin, host, with no public address, with a public address
            ("http://localhost:8501", local, True, True),
            ("http://127.0.0.1:8501", "127.0.0.1:8501", True, True),
            ("http://192.168.1.5:8501", "192.168.1.5:8501", True, True),
            # HTTPS ends at the proxy, which keeps the host.
            (PUBLIC, "codee.example.com", True, True),
            # The proxy changes the host.
            (PUBLIC, local, False, True),
            ("http://codee.example.com", local, False, False),
            ("https://codee.example.com.evil.example", local, False, False),
            ("https://evil.example", local, False, False),
            ("http://localhost:3000", local, False, False),
            ("null", local, False, False),
            ("null", "", False, False),
            ("", "", False, False),
            (None, local, False, False),
        ]
        for origin, host, without, with_public in cases:
            for public, expected in (("", without),
                                     (PUBLIC + "/codee/", with_public)):
                with self.subTest(origin=origin, host=host, public=public), \
                        patch.dict("os.environ", CODEE_ADMIN_BASE_URL=public):
                    self.assertEqual(is_own_origin(origin, host), expected)
