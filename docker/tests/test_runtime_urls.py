import os
import subprocess
import unittest
from pathlib import Path


RUNTIME_ENV = Path(__file__).resolve().parents[1] / "dify.env.runtime"


class RuntimeUrlTests(unittest.TestCase):
    def test_public_service_url_and_internal_origins(self):
        for overrides, expected in (
            ({}, "http://localhost:8080"),
            ({"SPACE_HOST": "demo.example.org"}, "https://demo.example.org"),
            ({"SPACE_HOST": "demo.example.org", "PUBLIC_URL": "https://public.example.org"}, "https://public.example.org"),
            ({"PUBLIC_URL": "https://public.example.org", "SERVICE_API_URL": "https://api.example.org"}, "https://api.example.org"),
        ):
            with self.subTest(overrides=overrides):
                result = subprocess.run(
                    ["bash", "-euc", '. "$1"; printf "%s\\n" "$SERVICE_API_URL" "$SERVER_CONSOLE_API_URL" "$INTERNAL_FILES_URL"',
                     "test", str(RUNTIME_ENV)],
                    env={"PATH": os.environ["PATH"], **overrides},
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(result.stdout.splitlines(), [expected, "http://127.0.0.1:5001", "http://127.0.0.1:5001"])
