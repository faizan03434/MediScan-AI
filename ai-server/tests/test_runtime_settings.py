import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
from config import Settings, validate_runtime_settings
from main import app

STRONG_KEY = 'k' * 48


def settings(environment, api_key):
    return Settings(_env_file=None, environment=environment, api_key=api_key)


class RuntimeSettingsTests(unittest.TestCase):
    def test_development_keeps_dev_key_working(self):
        for environment in ('development', ' Development '):
            with self.subTest(environment=environment):
                validate_runtime_settings(settings(environment, 'internal-dev-key'))

    def test_non_development_rejects_weak_or_dev_keys(self):
        for key in ('', 'test-key', 'internal-dev-key', 'INTERNAL-DEV-' + 'x' * 40, 'x' * 31):
            with self.subTest(key=key):
                with self.assertRaises(RuntimeError) as error:
                    validate_runtime_settings(settings('production', key))
                self.assertNotIn(key or '\0', str(error.exception))

    def test_non_development_accepts_generated_key(self):
        validate_runtime_settings(settings('production', STRONG_KEY))
        validate_runtime_settings(settings('staging', 'x' * 32))

    def test_startup_refuses_weak_key_outside_development(self):
        with patch('main.get_settings', return_value=settings('production', 'internal-dev-key')):
            with self.assertRaises(RuntimeError):
                with TestClient(app):
                    pass

    def test_startup_succeeds_with_generated_key(self):
        with patch('main.get_settings', return_value=settings('production', STRONG_KEY)):
            with TestClient(app) as client:
                self.assertEqual(client.get('/health/live').status_code, 200)
