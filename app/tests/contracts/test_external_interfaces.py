from contextvars import Context
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import urllib3

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from lcsc3d.core.app_logging import close_logging, configure_logging
from lcsc3d.core.errors import DownloadError
from lcsc3d.models.model3d import ModelReference, model_library_asset, model_library_reference, model_reference
from lcsc3d.services import backend, store


HOSTS = ('lceda.cn', 'easyeda.com')
LIBRARY = 'f6d2993935a84fdbb806981c138b32e5'
RP2040_ASSET = '76b360a9d4c54384a4e47d7e5af156df'
RESISTOR_ASSET = '551b3dd0a237409fa823f51b33d3f6d1'
RP2040_MODEL = 'LQFN-56_L7.0-W7.0-P0.4-EP'
PARTS = {
    'C2040': (2392, 'RP2040', RP2040_MODEL, RP2040_ASSET, LIBRARY),
    'C20197': (20907, '4D03WGJ0102T5E', 'R0603-8P_L3.2-W1.6-H0.6', RESISTOR_ASSET, None),
}
MODEL_PATHS = {'step': 'qAxj6KHrDKw4blvCG8QJPs7Y', 'obj': '3dmodel'}


def fixture(name):
    return (Path(__file__).with_name('fixtures') / name).read_bytes()


def api_recording(host, name):
    return fixture(f'{host.partition(".")[0]}_{name}.json')


def mirror_urls(path, subdomain=''):
    return tuple(f'https://{subdomain}{host}/{path}' for host in HOSTS)


class RecordingPool:
    def __init__(self):
        self.responses = {}
        self.requests = []

    def add(self, url, body=b'', *, status=200, content_type='application/json'):
        self.responses[url] = body, status, {'Content-Type': content_type}

    def request(self, method, url, **kwargs):
        if method != 'GET' or url not in self.responses:
            raise AssertionError(f'Unregistered request: {method} {url}')
        self.requests.append(url)
        body, status, headers = self.responses[url]
        return urllib3.HTTPResponse(body=io.BytesIO(body), status=status, headers=headers, preload_content=False)


class NetworkContractTests(unittest.TestCase):
    def setUp(self):
        self.local_appdata = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.local_appdata)))
        self.addCleanup(close_logging)
        self.assertTrue(configure_logging(version='test'))
        self.pool = RecordingPool()
        self.enterContext(patch.object(backend, 'connection_pool', return_value=self.pool))
        self.enterContext(patch.object(backend, 'proxy_for_url', return_value=None))
        self.enterContext(patch.object(backend, 'RESOURCE_COOLDOWNS', backend.ResourceCooldowns()))
        cache = Mock()
        cache.get.side_effect = cache.put.side_effect = AssertionError('Payload cache used with use_cache=False')
        self.enterContext(patch.object(backend, 'PAYLOAD_CACHE', cache))
        self.api = backend.NetworkApi(use_cache=False)
        self.enterContext(patch.object(self.api.cancelled, 'wait', side_effect=AssertionError('Unexpected retry wait')))

    def replay_mirror(self, urls, index, body, content_type='application/json'):
        self.pool.add(urls[index], body, content_type=content_type)
        if index:
            self.pool.add(urls[0], status=403)
        return urls[:index + 1]

    def assert_requests(self, expected):
        self.assertEqual(self.pool.requests, list(expected))
        self.pool.requests.clear()
        self.pool.responses.clear()

    def assert_success(self, envelope, result_type):
        self.assertIs(envelope['success'], True)
        self.assertIs(type(envelope['code']), int)
        self.assertEqual(envelope['code'], 0)
        self.assertIsInstance(envelope['result'], result_type)

    def test_component_cad_metadata_and_model_references_on_both_mirrors(self):
        for part, (product_id, title, model, asset, library) in PARTS.items():
            urls = mirror_urls(f'api/products/{part}/components')
            for index, host in enumerate(HOSTS):
                with self.subTest(part=part, host=host):
                    expected = self.replay_mirror(urls, index, api_recording(host, f'{part}_components'))
                    envelope = self.api.get_info_from_easyeda_api(part)
                    self.assert_success(envelope, dict)
                    self.assertTrue(envelope['result'])
                    self.assertIsInstance(envelope['result']['dataStr'], dict)
                    self.assertEqual(envelope['source_url'], urls[index])
                    cad = self.api.get_cad_data_of_component(part)
                    self.assertEqual(cad['_source_url'], urls[index])
                    self.assertEqual(cad['title'], title)
                    self.assertEqual(cad['dataStr']['head']['c_para']['name'], title)
                    link = cad.get('szlcsc') or cad['lcsc']
                    self.assertIs(type(link['id']), int)
                    self.assertEqual(link['id'], product_id)
                    package = cad['packageDetail']
                    self.assertIsInstance(package['title'], str)
                    footprint = package['dataStr']
                    head = footprint['head']
                    self.assertIsInstance(head['c_para'], dict)
                    self.assertEqual(head['c_para']['3DModel'], model)
                    self.assertEqual(head.get('uuid_3d'), library)
                    self.assertIsInstance(footprint['shape'], list)
                    shape, = footprint['shape']
                    self.assertTrue(shape.startswith('SVGNODE~'))
                    attrs = json.loads(shape.partition('~')[2])['attrs']
                    self.assertEqual((attrs['c_etype'], attrs['uuid'], attrs['title']), ('outline3D', asset, model))
                    self.assertEqual(model_reference(cad), ModelReference(model, asset))
                    self.assertEqual(model_library_reference(cad), ModelReference(model, library) if library else None)
                    self.assertEqual(backend.get_component_metadata(part, self.api), {'title': title, 'model': model})
                    self.assert_requests(expected * 3)

    def test_component_rejects_missing_success_and_list_result(self):
        urls = mirror_urls('api/products/C2040/components')
        for field in ('success', 'result'):
            with self.subTest(field=field):
                for url, host in zip(urls, HOSTS):
                    data = json.loads(api_recording(host, 'C2040_components'))
                    if field == 'success':
                        del data['success']
                    else:
                        data['result'] = []
                    self.pool.add(url, json.dumps(data).encode())
                with self.assertRaises(DownloadError):
                    self.api.get_cad_data_of_component('C2040')
                self.assert_requests(urls)

    def test_svg_symbol_and_footprint_on_both_mirrors(self):
        for part in PARTS:
            urls = mirror_urls(f'api/products/{part}/svgs')
            for index, host in enumerate(HOSTS):
                with self.subTest(part=part, host=host):
                    expected = self.replay_mirror(urls, index, api_recording(host, f'{part}_svgs'))
                    envelope = self.api.get_svg_data_of_component(part)
                    self.assert_success(envelope, list)
                    self.assertEqual(envelope['source_url'], urls[index])
                    self.assertCountEqual([entry['docType'] for entry in envelope['result']], [2, 4])
                    for entry in envelope['result']:
                        self.assertIs(type(entry['docType']), int)
                        self.assertIsInstance(entry['svg'], str)
                        self.assertTrue(entry['svg'].startswith('<svg'))
                        self.assertRegex(entry['component_uuid'], r'^[a-f0-9]{32}$')
                        self.assertIsInstance(entry['bbox'], dict)
                        for coordinate in ('x', 'y', 'width', 'height'):
                            self.assertIn(type(entry['bbox'][coordinate]), (int, float))
                    self.assert_requests(expected)

    def test_svg_rejects_non_list_result(self):
        urls = mirror_urls('api/products/C2040/svgs')
        for url, host in zip(urls, HOSTS):
            data = json.loads(api_recording(host, 'C2040_svgs'))
            data['result'] = {}
            self.pool.add(url, json.dumps(data).encode())
        with self.assertRaisesRegex(DownloadError, '官方 SVG 预览获取失败'):
            self.api.get_svg_data_of_component('C2040')
        self.assert_requests(urls)

    def test_library_http_200_success_resolves_file_uuid_on_both_mirrors(self):
        urls = mirror_urls(f'api/components/{LIBRARY}')
        for index, host in enumerate(HOSTS):
            with self.subTest(host=host):
                body = api_recording(host, 'C2040_library')
                expected = self.replay_mirror(urls, index, body)
                envelope = json.loads(body)
                self.assert_success(envelope, dict)
                record = envelope['result']
                self.assertIs(type(record['docType']), int)
                self.assertEqual(record['docType'], 16)
                self.assertEqual(record['uuid'], LIBRARY)
                self.assertEqual(record['dataStr']['head']['uuid'], RP2040_ASSET)
                reference = ModelReference(RP2040_MODEL, RP2040_ASSET)
                self.assertEqual(model_library_asset(record), reference)
                self.assertEqual(self.api.get_3d_library_model(LIBRARY), reference)
                self.assert_requests(expected)

    def test_library_http_200_with_body_code_404_currently_raises(self):
        urls = mirror_urls(f'api/components/{RESISTOR_ASSET}')
        for url, host in zip(urls, HOSTS):
            body = api_recording(host, 'C20197_library_misuse')
            envelope = json.loads(body)
            self.assertIs(envelope['success'], False)
            self.assertIs(type(envelope['code']), int)
            self.assertEqual(envelope['code'], 404)
            self.assertIsInstance(envelope['message'], str)
            self.assertNotIn('result', envelope)
            self.pool.add(url, body)
        with self.assertRaisesRegex(DownloadError, '官方 3D 库查询失败'):
            self.api.get_3d_library_model(RESISTOR_ASSET)
        self.assert_requests(urls)

    def test_library_http_404_on_both_mirrors_currently_returns_none(self):
        urls = mirror_urls(f'api/components/{RESISTOR_ASSET}')
        for url in urls:
            self.pool.add(url, status=404)
        self.assertIsNone(self.api.get_3d_library_model(RESISTOR_ASSET))
        self.assert_requests(urls)

    def download_model(self, kind, uuid):
        fetch = {'step': self.api.get_step_3d_model, 'obj': self.api.get_raw_3d_model_obj}[kind]
        # A fresh context runs real cached_model without inheriting an export's cache.
        return Context().run(fetch, uuid)

    def test_model_download_on_both_mirrors_preserves_payload(self):
        for kind, path in MODEL_PATHS.items():
            urls = mirror_urls(f'{path}/{RP2040_ASSET}', 'modules.')
            for index, host in enumerate(HOSTS):
                with self.subTest(kind=kind, host=host):
                    body = fixture(f'{host}_C2040.{kind}')
                    expected = self.replay_mirror(urls, index, body, 'application/octet-stream')
                    result = self.download_model(kind, RP2040_ASSET)
                    if kind == 'step':
                        self.assertIsInstance(result, bytes)
                        self.assertIn(b'ISO-10303-21', result[:2048])
                        self.assertEqual(result, body)
                    else:
                        self.assertIsInstance(result, str)
                        for prefix in ('v ', 'f '):
                            self.assertTrue(any(line.startswith(prefix) for line in result.splitlines()))
                        self.assertEqual(result, body.decode())
                    self.assert_requests(expected)

    def test_model_domestic_403_and_international_404_raise_and_log_statuses(self):
        for kind, path in MODEL_PATHS.items():
            with self.subTest(kind=kind):
                urls = mirror_urls(f'{path}/{LIBRARY}', 'modules.')
                for url, host, status in zip(urls, HOSTS, (403, 404)):
                    self.pool.add(url, fixture(f'{host}_C2040_libuuid.{kind}.xml'),
                                  status=status, content_type='application/xml')
                with self.assertRaisesRegex(DownloadError, r'HTTP 403.*文件不存在'):
                    self.download_model(kind, LIBRARY)
                self.assert_requests(urls)

        log = self.local_appdata / 'LCSC3D/logs/LCSC3D.log'
        rows = [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines()]
        statuses = [(row['event'], row['status']) for row in rows
                    if row['event'] in ('resources.http_rejected', 'resources.unavailable')]
        self.assertEqual(statuses, [('resources.http_rejected', 403), ('resources.unavailable', 404)] * 2)
        failures = [row for row in rows if row['event'] == 'resources.model_mirror_failed']
        self.assertEqual([row['causes'][0]['error'] for row in failures], ['DownloadError', 'DownloadError'])

    def test_model_http_404_on_both_mirrors_currently_returns_none(self):
        for kind, path in MODEL_PATHS.items():
            with self.subTest(kind=kind):
                urls = mirror_urls(f'{path}/{LIBRARY}', 'modules.')
                for url in urls:
                    self.pool.add(url, status=404)
                self.assertIsNone(self.download_model(kind, LIBRARY))
                self.assert_requests(urls)

    def test_model_rejects_error_documents_served_as_http_200(self):
        for kind, path in MODEL_PATHS.items():
            with self.subTest(kind=kind):
                urls = mirror_urls(f'{path}/{LIBRARY}', 'modules.')
                if kind == 'step':
                    body = fixture('lceda.cn_C2040_libuuid.step.xml')
                    content_type, error = 'application/xml', 'STEP 接口未返回有效的 STEP 文件'
                else:
                    body = b'<!doctype html><html><title>Access Denied</title></html>'
                    content_type, error = 'text/html', 'OBJ 接口返回了网页'
                for url in urls:
                    self.pool.add(url, body, content_type=content_type)
                with self.assertRaisesRegex(DownloadError, error):
                    self.download_model(kind, LIBRARY)
                self.assert_requests(urls)


class ProductPageContractTests(unittest.TestCase):
    def test_next_data_product_parameters_purchase_rules_and_datasheets(self):
        cases = (
            ('C2040', '2392', 'RP2040', 1, [('CPU内核', 'ARM Cortex-M0+'), ('CPU最大主频', '133MHz')],
             '20210621/C2040_96F425825606B7957D87DD32E2512CA9.pdf'),
            ('C20197', '20907', '4D03WGJ0102T5E', 50, [('电阻器数', '4'), ('阻值', '1kΩ')],
             '20191224/C474318_2527498AE30E813171187CCD28401A71.pdf'),
        )
        for part, product_id, title, step, parameters, pdf in cases:
            with self.subTest(part=part):
                html = fixture(f'item_{product_id}.html')
                product = store.product_page(html, part)
                self.assertEqual((product['part'], product['product_id'], product['title']), (part, product_id, title))
                self.assertEqual(product['parameters'], parameters)
                self.assertIs(product['details_complete'], True)
                self.assertEqual((product['quantity_step'], product['min_quantity']), (step, step))
                self.assertIs(product['purchase_rules_known'], True)
                self.assertEqual(product['purchase_status'], 'available')
                url = 'https://atta.szlcsc.com/upload/public/pdf/source/' + pdf
                self.assertEqual(product['datasheets'], [url])
                self.assertEqual(product['datasheet'], url)

                payload = html.partition(b'>')[2].partition(b'</script>')[0]
                next_data = json.loads(payload)
                web = next_data['props']['pageProps']['webData']
                self.assertEqual(web['productRecord']['convesionRatio'], step)
                for key in ('productRecord', 'pdfFileDetailVO'):
                    self.assertEqual(store.datasheet_urls({key: web[key]}), [url])
                del web['productRecord']['theRatio']
                fallback = store.product_page(html.replace(payload, json.dumps(next_data).encode(), 1), part)
                self.assertEqual(fallback['quantity_step'], step)
                self.assertIs(fallback['purchase_rules_known'], True)

    def test_product_page_rejects_missing_next_data_or_wrong_part(self):
        html = fixture('item_2392.html')
        for body, part in ((html.replace(b'__NEXT_DATA__', b'other-data', 1), 'C2040'), (html, 'C20197')):
            with self.subTest(part=part), self.assertRaises(store.StoreError):
                store.product_page(body, part)
