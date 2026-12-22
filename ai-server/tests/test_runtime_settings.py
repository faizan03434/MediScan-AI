import sys
import types
import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
from config import Settings, docs_enabled, validate_runtime_settings
from main import app

STRONG_KEY = 'k' * 48


def settings(environment, api_key, debug=False):
    return Settings(_env_file=None, environment=environment, api_key=api_key, debug=debug)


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

    def test_docs_disabled_by_default_and_outside_development(self):
        self.assertFalse(docs_enabled(settings('development', 'internal-dev-key', debug=False)))
        self.assertFalse(docs_enabled(settings('production', STRONG_KEY, debug=True)))
        self.assertTrue(docs_enabled(settings('development', 'internal-dev-key', debug=True)))

        for current in (
            settings('development', 'internal-dev-key', debug=False),
            settings('production', STRONG_KEY, debug=True),
        ):
            with self.subTest(environment=current.environment, debug=current.debug):
                with patch('main.get_settings', return_value=current):
                    with TestClient(app) as client:
                        for path in ('/docs', '/redoc', '/openapi.json'):
                            self.assertEqual(client.get(path).status_code, 404)

        dev_debug = settings('development', 'internal-dev-key', debug=True)
        with patch('main.get_settings', return_value=dev_debug):
            with TestClient(app) as client:
                for path in ('/docs', '/redoc', '/openapi.json'):
                    self.assertEqual(client.get(path).status_code, 200)

    def test_diagnostic_endpoints_require_api_key(self):
        fake_cuda = types.SimpleNamespace(is_available=lambda: False, get_device_name=lambda _: None)
        fake_torch = types.SimpleNamespace(cuda=fake_cuda)
        headers = {'Authorization': 'Bearer internal-dev-key'}
        with patch.dict(sys.modules, {'torch': fake_torch}):
            with TestClient(app) as client:
                for path in ('/health', '/models/status'):
                    self.assertIn(client.get(path).status_code, (401, 403))
                health_resp = client.get('/health', headers=headers)
                self.assertEqual(health_resp.status_code, 200)
                self.assertEqual(health_resp.json()['status'], 'healthy')
                models_resp = client.get('/models/status', headers=headers)
                self.assertEqual(models_resp.status_code, 200)
                self.assertFalse(models_resp.json()['clinical_inference_enabled'])
