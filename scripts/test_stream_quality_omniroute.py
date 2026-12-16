import base64
import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from stream_quality.agy_accounts import AGYAuthError, AGYQuotaExceeded, configure_agy_accounts, run_agy
from stream_quality.pipeline import preflight


class OmniRouteTests(unittest.TestCase):
    def test_worker_startup_budget_covers_external_preflight(self):
        import configparser
        unit = configparser.ConfigParser(strict=False)
        unit.read(Path(__file__).resolve().parents[1] / 'deploy/systemd/stream-quality-worker.service')
        self.assertGreaterEqual(int(unit['Service'].get('TimeoutStartSec', '90')), 240)

    def test_cli_can_be_imported(self):
        from stream_quality.cli import main
        self.assertTrue(callable(main))

    def test_preflight_does_not_require_cli_profiles_or_executable(self):
        environment = {'AGY_TRANSPORT': 'omniroute', 'GOOGLE_SERVICE_ACCOUNT': 'configured', 'XLSX_BUILDER': 'python'}
        with patch('stream_quality.pipeline.get_environment', side_effect=lambda name: environment.get(name, '')), patch('stream_quality.pipeline.get_secret', return_value='configured'), patch('stream_quality.pipeline.agy_environment', side_effect=AssertionError('CLI profile')), patch('stream_quality.pipeline.agy_command', side_effect=AssertionError('CLI command')), patch('stream_quality.pipeline.shutil.which', return_value='available'):
            result = preflight({'accounts': [{'id': 'primary'}, {'id': 'secondary'}], 'strategy': 'quota_failover'})
        self.assertEqual(result['agy_transport'], 'omniroute')
        self.assertNotIn('agy', result['commands'])

    def setUp(self):
        self.calls = []
        self.responses = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                owner.calls.append((self.path, self.headers.get('Authorization'), payload))
                status, response, headers = owner.responses.pop(0)
                raw = json.dumps(response).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=0.01), daemon=True)
        self.thread.start()
        self.directory = tempfile.TemporaryDirectory()
        self.environment = patch.dict(os.environ, {
            'AGY_TRANSPORT': 'omniroute',
            'OMNIROUTE_BASE_URL': f'http://127.0.0.1:{self.server.server_port}/v1',
            'OMNIROUTE_PRIMARY_API_KEY': 'primary-test',
            'OMNIROUTE_SECONDARY_API_KEY': 'secondary-test',
            'STREAM_QUALITY_RUNTIME_ROOT': self.directory.name,
            'STREAM_QUALITY_ENV_FILE': str(Path(self.directory.name) / 'no-production.env'),
            'OMNIROUTE_MODEL': '',
            'OMNIROUTE_PRIMARY_CONNECTION_ID': '',
            'OMNIROUTE_SECONDARY_CONNECTION_ID': '',
        })
        self.environment.start()
        self.cli = patch('stream_quality.agy_accounts.subprocess.run', side_effect=AssertionError('CLI must not run'))
        self.cli.start()
        configure_agy_accounts({'accounts': [{'id': 'primary'}, {'id': 'secondary'}], 'strategy': 'quota_failover'})

    def tearDown(self):
        self.cli.stop()
        self.environment.stop()
        configure_agy_accounts(None)
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.directory.cleanup()

    def success(self, text='{"rows":[]}'):
        return (200, {'choices': [{'message': {'content': text}}], 'usage': {'prompt_tokens': 12}}, {})

    def request(self, **kwargs):
        return run_agy(['--model', 'gemini-3.7-flash-low', '--effort', 'low', '-p', 'Return JSON.'], timeout=2, **kwargs)

    def test_text_uses_api_and_keeps_cli_response_contract(self):
        self.responses = [self.success(), self.success()]
        for _ in range(2):
            result = self.request()
            self.assertEqual(result.account_id, 'primary')
            self.assertEqual(result.transport, 'omniroute')
            outer = json.loads(result.completed.stdout)
            self.assertEqual(outer['status'], 'SUCCESS')
            self.assertEqual(json.loads(outer['response']), {'rows': []})
        self.assertEqual([c[1] for c in self.calls], ['Bearer primary-test'] * 2)
        self.assertEqual(self.calls[0][0], '/v1/chat/completions')
        self.assertEqual(self.calls[0][2]['model'], 'agy/gemini-3.7-flash-low')
        self.assertEqual(self.calls[0][2]['reasoning_effort'], 'low')

    def test_quota_uses_backup_until_reset_then_returns_to_primary(self):
        self.responses = [(429, {'error': {'message': 'Individual quota reached. Resets in 37m51s.'}}, {}), self.success(), self.success(), self.success()]
        result = self.request()
        self.assertEqual((result.account_id, result.failover_from), ('secondary', 'primary'))
        self.assertEqual(self.request().account_id, 'secondary')
        with patch('stream_quality.agy_accounts.time.time', return_value=9999999999):
            self.assertEqual(self.request().account_id, 'primary')
        self.assertEqual([c[1] for c in self.calls], ['Bearer primary-test', 'Bearer secondary-test', 'Bearer secondary-test', 'Bearer primary-test'])

    def test_auth_failure_does_not_use_backup_even_on_next_request(self):
        self.responses = [(401, {'error': {'message': 'Unauthorized'}}, {})]
        with self.assertRaises(AGYAuthError):
            self.request()
        with self.assertRaises(AGYAuthError):
            self.request()
        self.assertEqual(len(self.calls), 1)

    def test_server_error_and_concurrency_throttle_do_not_use_backup(self):
        for status, message in ((503, 'Upstream temporarily unavailable'), (429, 'Concurrent request limit exceeded'), (429, 'Rate limit reached for requests per minute')):
            self.responses = [(status, {'error': {'message': message}}, {})]
            self.assertNotEqual(self.request().completed.returncode, 0)
        self.assertEqual([c[1] for c in self.calls], ['Bearer primary-test'] * 3)

    def test_google_quota_body_uses_backup(self):
        self.responses = [(429, {'error': {'message': 'Resource has been exhausted (e.g. check quota).', 'code': 'RESOURCE_EXHAUSTED'}}, {'Retry-After': '300'}), self.success()]
        self.assertEqual(self.request().account_id, 'secondary')

    def test_both_quotas_raise_typed_error_with_earliest_reset(self):
        self.responses = [(429, {'error': {'message': 'Quota exhausted'}}, {'Retry-After': '60'}), (429, {'error': {'message': 'Quota exhausted'}}, {'Retry-After': '120'})]
        with self.assertRaises(AGYQuotaExceeded) as caught:
            self.request()
        self.assertLess(caught.exception.retry_at_epoch, __import__('time').time() + 65)

    def test_image_is_transferred_as_data_not_as_server_path(self):
        image = Path(self.directory.name) / 'frame.jpg'
        image.write_bytes(b'jpeg-test-data')
        self.responses = [self.success('{"visible":true}')]
        self.request(image=image)
        content = self.calls[0][2]['messages'][0]['content']
        self.assertEqual(content[0]['text'], 'Return JSON.')
        self.assertEqual(content[1]['image_url']['url'], 'data:image/jpeg;base64,' + base64.b64encode(image.read_bytes()).decode())

    def test_missing_key_fails_without_cli_or_http(self):
        with patch.dict(os.environ, {'OMNIROUTE_PRIMARY_API_KEY': ''}):
            with self.assertRaisesRegex(ValueError, 'API_KEY'):
                self.request()
        self.assertEqual(self.calls, [])

    def test_empty_response_is_failure(self):
        self.responses = [(200, {'choices': []}, {})]
        self.assertNotEqual(self.request().completed.returncode, 0)

    def test_gateway_model_override(self):
        self.responses = [self.success()]
        with patch.dict(os.environ, {'OMNIROUTE_MODEL': 'agy/gemini-3.8-flash-low'}):
            self.request()
        self.assertEqual(self.calls[0][2]['model'], 'agy/gemini-3.8-flash-low')

    def test_unexpected_account_response_is_rejected(self):
        self.responses = [self.success()]
        with patch.dict(os.environ, {'OMNIROUTE_PRIMARY_CONNECTION_ID': 'expected'}):
            result = self.request()
        self.assertNotEqual(result.completed.returncode, 0)
        self.assertIn('unexpected account', result.completed.stdout)


if __name__ == '__main__':
    unittest.main()
