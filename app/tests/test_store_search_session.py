"""Exercise search authentication responses through the HTTP stack without a network."""
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from urllib3.response import HTTPResponse

from lcsc3d.core.app_logging import close_logging, configure_logging
from lcsc3d.services.catalog_filters import CATEGORY_PRODUCTS_URL, PARAMETERS_URL, read_parameters
from lcsc3d.services.store import (
    FAVORITES_API, PASSPORT, STORE_SEARCH_URL, STOREFRONT, SessionExpired, StoreClient, StoreError,
)


LOGIN_HTML = b'<!DOCTYPE html><html><title>Log in</title></html>'
LOGIN_URL = PASSPORT + '/login?source=offline-redirect-marker'
FORCED_LOGIN = {'code': 411, 'msg': '强制用户登录！！！', 'ok': False}
SEARCH_RESULT = {'code': 200, 'result': {'searchResult': {
    'currePage': 1, 'pageSize': 30, 'totalCount': 1, 'countPage': 1,
    'productRecordList': [{'productVO': {'productCode': 'C123', 'productModel': 'Part'}}],
}}}
ACCOUNT = {'code': 200, 'result': {'customerCode': 'OFFLINE', 'customerLogin': 1}}


def response(body=b'', *, status=200, headers=None):
    if isinstance(body, dict):
        body = json.dumps(body, ensure_ascii=False).encode('utf-8')
    return HTTPResponse(body=io.BytesIO(body), status=status, headers=headers, preload_content=False)


class StoreSearchSessionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('lcsc3d.services.store.proxy_settings', return_value={}))
        self.pool = self.enterContext(patch('lcsc3d.services.pooled_http.connection_pool')).return_value
        self.client = StoreClient()

    def test_keyword_redirect_retries_once_without_cookies_and_keeps_account(self):
        self.pool.request.side_effect = [
            response(ACCOUNT, headers={'Set-Cookie': 'fixture=active; Domain=szlcsc.com; Path=/; Secure'}),
            response(status=302, headers={'Location': LOGIN_URL}),
            response(LOGIN_HTML),
            response(SEARCH_RESULT, headers={'Set-Cookie': 'fixture=anonymous; Domain=szlcsc.com; Path=/; Secure'}),
            response(ACCOUNT),
        ]
        self.client.account = self.client.account_info()
        result = self.client.search_results_page('Part')
        self.assertEqual([item['part'] for item in result['items']], ['C123'])
        self.assertEqual(self.client.account_info(), self.client.account)

        account, search, redirect, retry, account_after = self.pool.request.call_args_list
        self.assertEqual(search.args, ('POST', STORE_SEARCH_URL))
        self.assertEqual(redirect.args, ('GET', LOGIN_URL))
        self.assertEqual(retry.args, search.args)
        self.assertEqual(retry.kwargs['body'], search.kwargs['body'])
        self.assertEqual(search.kwargs['headers']['Cookie'], 'fixture=active')
        self.assertNotIn('Cookie', retry.kwargs['headers'])
        self.assertEqual(account_after.args, account.args)
        self.assertEqual(account_after.kwargs['headers']['Cookie'], 'fixture=active')

    def test_code_411_retries_then_reports_search_auth_with_diagnostics(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {'LOCALAPPDATA': directory}))
        configure_logging('WARNING')
        self.addCleanup(close_logging)
        self.pool.request.side_effect = [
            response(status=302, headers={'Location': LOGIN_URL}),
            response(LOGIN_HTML),
            response({**FORCED_LOGIN, 'needLogin': True}),
        ]
        with self.assertRaisesRegex(StoreError, '当前登录态可能仍有效') as caught:
            self.client.search_results_page('Part')
        self.assertNotIsInstance(caught.exception, SessionExpired)
        self.assertEqual(caught.exception.service_code, 411)
        self.assertEqual(self.pool.request.call_count, 3)
        log = Path(directory) / 'LCSC3D' / 'logs' / 'LCSC3D.log'
        contents = log.read_text(encoding='utf-8')
        rows = [json.loads(line) for line in contents.splitlines()]
        events = [row for row in rows if row['event'] == 'catalog.search_access_rejected']
        self.assertEqual([row['reason'] for row in events], ['redirect_to_login', 'code_411'])
        self.assertEqual([row['operation'] for row in events], ['搜索商城商品'] * 2)
        self.assertEqual((events[0]['request_host'], events[0]['request_path']), ('so.szlcsc.com', '/query/product'))
        self.assertEqual((events[0]['final_host'], events[0]['final_path']), ('passport.jlc.com', '/login'))
        self.assertEqual((events[1]['final_host'], events[1]['final_path']), ('so.szlcsc.com', '/query/product'))
        self.assertEqual(events[1]['service_code'], 411)
        self.assertNotIn('offline-redirect-marker', contents)
        self.assertNotIn(FORCED_LOGIN['msg'], contents)

    def test_keyword_code_411_can_recover_on_anonymous_retry(self):
        self.pool.request.side_effect = [response(FORCED_LOGIN), response(SEARCH_RESULT)]
        self.assertEqual(self.client.search_page('Part')['items'][0]['part'], 'C123')
        self.assertEqual(self.pool.request.call_count, 2)

    def test_normal_json_requires_one_request(self):
        self.pool.request.return_value = response(SEARCH_RESULT)
        result = self.client.search_page('Part')
        self.assertEqual(result['items'][0]['part'], 'C123')
        self.assertEqual(result['total'], 1)
        self.assertEqual(self.pool.request.call_count, 1)

    def test_same_host_login_html_retries_once_and_http_401_is_a_search_error(self):
        self.pool.request.side_effect = [response(LOGIN_HTML), response(status=401)]
        with self.assertRaisesRegex(StoreError, '商城搜索接口被拒绝') as caught:
            self.client.search_page('Part')
        self.assertNotIsInstance(caught.exception, SessionExpired)
        self.assertEqual(self.pool.request.call_count, 2)

    def test_category_search_redirect_is_a_search_error(self):
        self.pool.request.side_effect = [response(status=302, headers={'Location': LOGIN_URL}), response(LOGIN_HTML)]
        with self.assertRaisesRegex(StoreError, '商城搜索接口被拒绝') as caught:
            self.client.search_page('', filters={'catalogIdFilter': '12'})
        self.assertNotIsInstance(caught.exception, SessionExpired)
        self.assertEqual([call.args for call in self.pool.request.call_args_list],
                         [('POST', CATEGORY_PRODUCTS_URL), ('GET', LOGIN_URL)])

    def test_parameter_search_code_411_is_a_search_error(self):
        self.pool.request.return_value = response(FORCED_LOGIN)
        with self.assertRaisesRegex(StoreError, '商城搜索接口被拒绝') as caught:
            read_parameters(self.client, 'Part', {'catalogIdFilter': '12'}, [])
        self.assertNotIsInstance(caught.exception, SessionExpired)
        self.assertEqual(caught.exception.service_code, 411)
        self.assertEqual(self.pool.request.call_args.args, ('POST', PARAMETERS_URL))
        self.assertEqual(self.pool.request.call_count, 1)

    def test_session_gate_redirects_still_report_expired_sessions(self):
        for url in (PASSPORT + '/api/cas/sso/check-login', STOREFRONT + '/cas/user/info', FAVORITES_API,
                    'https://cart-api.szlcsc.com/cart/display', 'https://order-api.szlcsc.com/member/order/list'):
            with self.subTest(url=url):
                self.pool.request.side_effect = [
                    response(status=302, headers={'Location': LOGIN_URL}), response(LOGIN_HTML),
                ]
                with self.assertRaises(SessionExpired):
                    self.client._json(url)

    def test_other_post_failures_are_not_retried(self):
        for url in (STORE_SEARCH_URL, 'https://cart-api.szlcsc.com/cart/quick'):
            with self.subTest(url=url):
                self.pool.request.reset_mock()
                self.pool.request.side_effect = [response(status=503)]
                with self.assertRaisesRegex(StoreError, 'HTTP 503'):
                    if url == STORE_SEARCH_URL:
                        self.client.search_page('Part')
                    else:
                        self.client._json(url, payload={})
                self.assertEqual(self.pool.request.call_count, 1)


if __name__ == '__main__':
    unittest.main()
