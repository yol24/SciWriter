import unittest
from unittest.mock import patch

from fastapi import HTTPException

from src import app


class AuthConfigurationTests(unittest.TestCase):
    def test_missing_agent_key_is_rejected_at_startup(self):
        with patch.object(app, "VALID_KEY", ""):
            with self.assertRaisesRegex(RuntimeError, "AGENT_API_KEY"):
                app._validate_auth_config()

    def test_public_example_agent_key_is_rejected_at_startup(self):
        with patch.object(app, "VALID_KEY", "sk-your-key"):
            with self.assertRaisesRegex(RuntimeError, "AGENT_API_KEY"):
                app._validate_auth_config()

    def test_configured_agent_key_authenticates(self):
        with patch.object(app, "VALID_KEY", "test-secret"):
            app._validate_auth_config()
            app.check_auth("Bearer test-secret")

    def test_wrong_agent_key_returns_401(self):
        with patch.object(app, "VALID_KEY", "test-secret"):
            with self.assertRaises(HTTPException) as caught:
                app.check_auth("Bearer wrong")
        self.assertEqual(caught.exception.status_code, 401)


if __name__ == "__main__":
    unittest.main()
