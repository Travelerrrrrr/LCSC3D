"""Exercise release retries without network access or real delays."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock
from urllib.error import HTTPError, URLError
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
from network_retry import NetworkFailure, classify, classify_report_error, retry_network


class DownloadError(Exception):
    pass


class NetworkRetryTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.delays = []
        self.messages = []

    def sleep(self, delay):
        self.delays.append(delay)
        self.now += delay

    def run_with_retry(self, operation, **kwargs):
        return retry_network(operation, label='test case', sleep=self.sleep,
                             clock=lambda: self.now, log=self.messages.append, **kwargs)

    def test_network_error_then_success(self):
        wrapped = DownloadError('网络请求失败：connection reset')
        wrapped.__cause__ = ConnectionResetError('connection reset')
        operation = Mock(side_effect=[ConnectionResetError('connection reset'), wrapped, 'model'])
        self.assertEqual(self.run_with_retry(operation), 'model')
        self.assertEqual(operation.call_count, 3)
        self.assertEqual(self.delays, [5, 10])
        self.assertIn('retrying in 5s', self.messages[0])
        self.assertIn('succeeded on attempt 3/4', self.messages[2])

    def test_non_network_errors_are_raised_unchanged(self):
        errors = (
            AssertionError('mismatch'), ValueError('invalid'), json.JSONDecodeError('invalid', '', 0),
            DownloadError('服务器返回 HTTP 404'), DownloadError('元件资源数据过大，已停止读取'),
            TimeoutError('acceptance timed out'), FileNotFoundError('missing'),
            PermissionError('denied'), OSError('local error'),
        )
        for error in errors:
            with self.subTest(error=error):
                operation = Mock(side_effect=error)
                with self.assertRaises(type(error)) as caught:
                    self.run_with_retry(operation)
                self.assertIs(caught.exception, error)
                operation.assert_called_once_with()
                self.assertEqual(self.delays, [])
                self.assertIn('not retried', self.messages.pop())

    def test_exhausted_attempts_preserve_last_cause(self):
        errors = [ConnectionResetError(str(index)) for index in range(4)]
        operation = Mock(side_effect=errors)
        with self.assertRaisesRegex(NetworkFailure, r'test case.*4 attempt.*network error') as caught:
            self.run_with_retry(operation)
        self.assertEqual(operation.call_count, 4)
        self.assertEqual(self.delays, [5, 10, 20])
        self.assertIs(caught.exception.__cause__, errors[-1])
        self.assertIn('NETWORK error', self.messages[-1])

    def test_elapsed_operation_time_counts_against_retry_budget(self):
        def fail():
            self.now += 1
            raise ConnectionRefusedError('refused')

        operation = Mock(side_effect=fail)
        with self.assertRaisesRegex(NetworkFailure, '2 attempt'):
            self.run_with_retry(operation, max_total=15)
        self.assertEqual(operation.call_count, 2)
        self.assertEqual(self.delays, [5])
        self.assertIn('giving up after 2', self.messages[-1])

    def test_http_statuses(self):
        self.assertEqual(classify(DownloadError('服务器返回 HTTP 503')), 'HTTP 503')
        self.assertEqual(classify(DownloadError('服务器繁忙或请求过于频繁（HTTP 429），请稍后重试')), 'HTTP 429')
        for code in (400, 404, 429, 500, 503):
            with self.subTest(code=code):
                reason = f'HTTP {code}' if code == 429 or code >= 500 else None
                self.assertEqual(classify(HTTPError('https://example.test', code, 'failed', None, None)), reason)
        self.assertIsNotNone(classify(URLError('connection failed')))

    def test_chain_uses_cause_and_context_without_masking_terminal_errors(self):
        wrapper = RuntimeError('wrapped')
        wrapper.__context__ = ConnectionResetError('reset')
        self.assertIn('ConnectionResetError', classify(wrapper))
        request = DownloadError('网络请求失败：request failed')
        for cause in (ValueError('bad data'), zlib.error('bad gzip'), EOFError('truncated gzip'),
                      FileNotFoundError('missing'), DownloadError('服务器返回 HTTP 404')):
            with self.subTest(cause=cause):
                request.__cause__ = cause
                self.assertIsNone(classify(request))
        request.__cause__ = TimeoutError('request timed out')
        self.assertIsNotNone(classify(request))
        wrapper.__cause__ = TimeoutError('acceptance timed out')
        self.assertIsNone(classify(wrapper))

    def test_chain_stops_at_cycle_or_depth_limit(self):
        error = RuntimeError('cycle')
        error.__cause__ = error
        self.assertIsNone(classify(error))
        error = ConnectionResetError('reset')
        for _ in range(10):
            wrapper = RuntimeError('wrapped')
            wrapper.__cause__ = error
            error = wrapper
        self.assertIsNone(classify(error))

    def test_mirror_summary_must_describe_only_network_errors(self):
        for domestic in ('服务器返回 HTTP 503', '服务器返回 HTTP 404', 'STEP 接口未返回有效的 STEP 文件'):
            with self.subTest(domestic=domestic):
                error = DownloadError(f'国内接口：{domestic}；国际接口：服务器返回 HTTP 502')
                error.__cause__ = DownloadError('服务器返回 HTTP 502')
                reason = 'HTTP 502' if domestic.endswith('503') else None
                self.assertEqual(classify(error), reason)

    def test_report_errors(self):
        for message in (
            'ConnectionResetError: [WinError 10054] connection reset',
            'urllib3.exceptions.NewConnectionError: connection failed',
            'DownloadError: 网络请求失败：timed out',
            'Traceback (most recent call last):\n  run()\nssl.SSLError: handshake failed\n \n',
            'urllib.error.HTTPError: HTTP Error 503: Service Unavailable',
        ):
            with self.subTest(message=message):
                self.assertIsNotNone(classify_report_error(message))
        for message in (
            'AssertionError: network request failed', 'TimeoutError: Model resource acceptance timed out: running',
            'KeyError: x', '', 'urllib3.exceptions.DecodeError: invalid input',
            'urllib.error.HTTPError: HTTP Error 404: Not Found', 'DownloadError: 服务器返回 HTTP 404',
        ):
            with self.subTest(message=message):
                self.assertIsNone(classify_report_error(message))

    def test_urllib3_exception_allowlist(self):
        try:
            from urllib3 import exceptions
        except ImportError:
            self.skipTest('urllib3 is not installed')
        self.assertIsNotNone(classify(exceptions.ReadTimeoutError(None, '/model', 'read timed out')))
        decode = exceptions.DecodeError('bad data')
        self.assertIsNone(classify(decode))
        error = DownloadError('网络请求失败：bad data')
        error.__cause__ = decode
        self.assertIsNone(classify(error))
