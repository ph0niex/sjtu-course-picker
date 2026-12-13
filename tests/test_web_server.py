from contextlib import ExitStack
import errno
from http.client import HTTPConnection, HTTPResponse
from io import BytesIO
import json
from pathlib import Path
import tempfile
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from course_picker.auth_manager import SeleniumAuthManager
from course_picker.config import (SELECTION_DISPLAY_URL, SELECTION_INDEX_URL, SELECTION_PART_DISPLAY_URL,
                                 URL_GET_JXB_ID, URL_PRECHECK, URL_SAVE, StateStore)
from course_picker.mock_sjtu import MockAuthManager, MockSJTUClient, generate_mock_captcha_png
from course_picker.models import AuthState, CourseTab, ResponseKind as Kind
from course_picker.picker_engine import PickerEngine
from course_picker.sjtu_client import LiveSJTUClient
from course_picker.web_server import CoursePickerWebServer, _Handler


class MemorySocket:
    def __init__(self, data):
        self.input = BytesIO(data)
        self.output = BytesIO()

    def makefile(self, mode, buffering=None):
        return self.input

    def sendall(self, data):
        self.output.write(data)

    def settimeout(self, seconds):
        pass


class WebTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        workspace = stack.enter_context(tempfile.TemporaryDirectory())
        self.state_path = Path(workspace) / 'state.json'
        self.client = MockSJTUClient()
        self.engine = PickerEngine(self.client, MockAuthManager(self.client), StateStore(self.state_path), is_mock=True)
        try:
            self.server = CoursePickerWebServer(self.engine, '127.0.0.1', 0)
        except PermissionError as error:
            if error.errno not in (errno.EPERM, errno.EACCES):
                raise
            self.server = None
            self.authority = '127.0.0.1:8765'
            stack.callback(self.engine.close)
        else:
            self.authority = f'127.0.0.1:{self.server.server_port}'
            host_thread = Thread(target=self.server.serve_forever, daemon=True)
            host_thread.start()
            stack.callback(host_thread.join, 2)
            stack.callback(self.server.shutdown)
            self._loopback_connect_allowed = self._can_connect_loopback()

    def _can_connect_loopback(self):
        probe = HTTPConnection('127.0.0.1', self.server.server_port, timeout=1)
        try:
            probe.connect()
            return True
        except PermissionError as error:
            if error.errno in (errno.EPERM, errno.EACCES):
                return False
            raise
        finally:
            probe.close()

    def request(self, method, path, payload=None, headers=None):
        request_headers = {'Host': self.authority}
        data = b'' if payload is None else json.dumps(payload).encode('utf-8')
        if payload is not None:
            request_headers.update({'Content-Type': 'application/json', 'Content-Length': str(len(data))})
        request_headers.update(headers or {})
        if self.server is None or not getattr(self, '_loopback_connect_allowed', False):
            request = f'{method} {path} HTTP/1.1\r\n' + ''.join(f'{key}: {value}\r\n' for key, value in request_headers.items())
            socket = MemorySocket((request + '\r\n').encode('ascii') + data)
            stub = SimpleNamespace(engine=self.engine, allowed_hosts={self.authority})
            _Handler(socket, ('127.0.0.1', 0), stub)
            response = HTTPResponse(MemorySocket(socket.output.getvalue()))
            response.begin()
            return response.status, response.headers, response.read()
        connection = HTTPConnection('127.0.0.1', self.server.server_port, timeout=2)
        try:
            connection.request(method, path, body=data, headers=request_headers)
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def api(self, method, path, payload=None, expected=200):
        code, headers, body = self.request(method, '/api/' + path, payload)
        self.assertEqual(code, expected, body)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        return json.loads(body)

    def test_root_ui_markers(self):
        status, headers, body = self.request('GET', '/')
        self.assertEqual(status, 200)
        self.assertIn('text/html', headers['Content-Type'])
        page = body.decode('utf-8')
        for marker in ('选课控制台', 'NEED_REAUTH', '精确课程 / 教学班', '原始 Payload', 'BIO1005 放名额'):
            self.assertIn(marker, page)
        for forbidden in ('<audio', 'audiocontext', 'webhook', 'ocr', 'tesseract'):
            self.assertNotIn(forbidden, page.casefold())

    def test_mock_api_workflow(self):
        initial = self.api('GET', 'status')
        self.assertEqual(initial['mode'], 'mock')
        self.api('POST', 'engine/start', expected=409)
        auth = self.api('POST', 'auth/login-start', {'username': 'mock-user', 'password': 'secret-password'})
        self.assertEqual(auth['auth_state'], 'AUTHENTICATED')
        self.assertEqual(len(self.api('POST', 'context/refresh')['tabs']), 3)
        courses = self.api('GET', 'courses/search?kklxdm=10&xkkz_id=MOCK_XKKZ_10&keyword=BIO&kcgs=24')['courses']
        self.assertEqual([row['kch_id'] for row in courses], ['BIO1005'])
        classes = self.api('GET', 'courses/classes?kch_id=BIO1005&kklxdm=10')['classes']
        self.assertEqual(len(classes), 2)
        target = self.api('POST', 'targets', {'kch_id': 'BIO1005', 'preferred_do_jxb_id': classes[0]['do_jxb_id']}, 201)['target']
        rule = self.api('POST', 'rules', {'name': '其他', 'kklxdm': '06'}, 201)['rule']
        rules_url, targets_url = 'rules/' + rule['id'], 'targets/' + target['id']
        self.api('PUT', rules_url, {'name': '任选', 'max_picks': 2})
        self.assertFalse(self.api('POST', rules_url + '/toggle')['rule']['enabled'])
        self.assertFalse(self.api('POST', targets_url + '/toggle')['target']['enabled'])
        self.api('POST', targets_url + '/toggle')
        self.api('PUT', 'settings', {'max_total_picks': 1, 'midnight_slowdown_enabled': False})
        fallback = self.api('PUT', 'fallback-payloads', {'query_payload': 'kch_id=BIO1005&Cookie=secret-cookie'})
        self.assertEqual(fallback['fallback_payloads']['query_payload'], 'kch_id=BIO1005')
        self.api('POST', 'mock/trigger', {'action': 'seat_open'})
        self.api('POST', 'engine/start')
        self.api('POST', 'engine/stop')
        self.assertEqual(self.api('GET', 'status')['engine_state'], 'STOPPED')
        self.api('DELETE', rules_url)
        self.api('DELETE', targets_url)
        self.api('POST', 'logs/clear')
        self.assertEqual(self.api('GET', 'status')['logs'], [])
        self.api('POST', 'auth/logout')
        self.assertEqual(self.api('GET', 'status')['auth_state'], 'LOGGED_OUT')
        auth = self.api('POST', 'auth/login-start', {'username': 'mock-user', 'password': 'secret-password'})
        self.assertEqual(auth['auth_state'], 'AUTHENTICATED')
        self.assertNotIn('secret', self.state_path.read_text())

    def test_invalid_payload_and_cross_origin(self):
        self.api('POST', 'targets', {'credits': 'invalid'}, 400)
        self.api('PUT', 'settings', {'max_total_credits': -1}, 400)
        self.api('POST', 'mock/trigger', {'action': 'maintenance', 'count': 0}, 400)
        code, _, _ = self.request('POST', '/api/auth/login-start', {'username': 'u', 'password': 'p'}, {'Origin': 'http://other.invalid'})
        self.assertEqual(code, 403)
        code, _, _ = self.request('GET', '/api/status', headers={'Host': 'other.invalid'})
        self.assertEqual(code, 403)

    def test_live_mode_allows_engine_start_and_blocks_mock_trigger(self):
        self.engine.is_mock = False
        self.api('POST', 'auth/login-start', {'username': 'mock-user', 'password': 'mock-pass'})
        self.api('POST', 'engine/start')
        self.api('POST', 'engine/stop')
        self.api('POST', 'mock/trigger', {'action': 'seat_open'}, 404)

    def test_sync_browser_endpoint_and_status_flag(self):
        status = self.api('GET', 'status')
        self.assertIn('browser_open', status)
        self.assertFalse(status['browser_open'])
        self.api('POST', 'auth/sync-browser', {}, expected=409)
        with patch.object(self.engine.auth_manager, 'has_open_browser', return_value=True):
            self.assertTrue(self.api('GET', 'status')['browser_open'])
        with patch.object(self.engine.auth_manager, 'sync_from_browser', return_value=(True, '已同步')):
            res = self.api('POST', 'auth/sync-browser', {})
            self.assertTrue(res['ok'])

    def test_env_login_endpoint_and_status_visibility(self):
        status = self.api('GET', 'status')
        self.assertEqual(status['env_config'], {'credentials_configured': True, 'api_key_configured': True})
        self.assertNotIn('mock-pass', json.dumps(status))

        self.api('POST', 'auth/login-start', {'username': 'only-user', 'password': ''}, expected=400)

        res1 = self.api('POST', 'auth/login-start', {'use_env': True})
        self.assertEqual(res1['auth_state'], 'AUTHENTICATED')
        self.api('POST', 'auth/logout')

        res2 = self.api('POST', 'auth/login-start', {})
        self.assertEqual(res2['auth_state'], 'AUTHENTICATED')
        self.api('POST', 'auth/logout')

        self.engine.auth_manager._credentials = ('', '')
        status2 = self.api('GET', 'status')
        self.assertEqual(status2['env_config'], {'credentials_configured': False, 'api_key_configured': True})
        self.api('POST', 'auth/login-start', {'use_env': True}, expected=400)
        self.api('POST', 'auth/login-start', {}, expected=400)

    def test_real_loopback_server_and_shutdown(self):
        if self.server is None or not getattr(self, '_loopback_connect_allowed', False):
            self.skipTest('当前沙箱不允许真实回环套接字访问；其余测试通过内存 HTTP 请求执行')
        self.assertGreater(self.server.server_port, 0)
        self.api('GET', 'status')
        self.server.shutdown()
        self.assertFalse(self.server._serving.is_set())
        self.assertTrue(self.engine._closed.is_set())


class LiveReadOnlyTests(unittest.TestCase):
    def test_fixture_discovery_and_read_only_requests(self):
        client = LiveSJTUClient()
        index = '<input type="hidden" name="xklc" value="4"><input type="hidden" name="password" value="ignored"><a data-kklxdm="10" data-xkkz-id="round">通识</a>'
        display = '<select name="kcgs_list"><option value="24">自然</option></select>'
        search = '{"tmpList":[{"kch_id":"BIO1005","kcmc":"海洋","xf":"2","jxbrl":"40","yxzrs":"39","kcgs":"自然"}]}'
        classes = '[{"do_jxb_id":"id","jsxm":"王","sksj":"周三"}]'
        with patch.object(client, '_request', side_effect=[(Kind.SUCCESS, text, '') for text in (index, display, search, classes)]) as request:
            context = client.discover_context()
            tab = context['tabs'][0]
            self.assertEqual(context['hidden_inputs'], {'xklc': '4'})
            self.assertEqual(tab.kcgs_options, [{'code': '24', 'label': '自然'}])
            self.assertEqual(request.call_args_list[0].args, ('GET', SELECTION_INDEX_URL))
            self.assertEqual(request.call_args_list[1].args, ('POST', SELECTION_DISPLAY_URL))
            first = client.search_courses('10', 'round', 'BIO', ['24'])[1][0]
            self.assertEqual((first.credits, first.available, first.kcgs_code), (2, True, '24'))
            query_call = request.call_args
            self.assertEqual(query_call.args, ('POST', SELECTION_PART_DISPLAY_URL))
            self.assertIn(('kcgs_list[0]', '24'), query_call.kwargs['data'])
            first = client.query_teaching_classes('BIO1005', tab, 'kch_id=WRONG&filter_list%5B0%5D=WRONG&xklc=5')[1][0]
            self.assertEqual((first.do_jxb_id, first.teacher), ('id', '王'))
            self.assertEqual(request.call_args.args, ('POST', URL_GET_JXB_ID))
            form = dict(request.call_args.kwargs['data'])
            self.assertEqual((form['kch_id'], form['filter_list[0]'], form['xklc']), ('BIO1005', 'BIO1005', '5'))

    def test_live_selection_and_session_classification(self):
        client = LiveSJTUClient()
        client.discovered_hidden_inputs = {'xkxnm': '2026', 'xkxqm': '3', 'njdm_id': '2025', 'zyh_id': 'Z1'}
        tab = CourseTab('10', 'XKKZ1', '通识教育', xklc='4')
        calls = []

        class FakeSession:
            def __init__(self):
                self.headers = {}
                self.cookies = []
                self.trust_env = True

            def post(self, url, data=None, allow_redirects=True, timeout=None, headers=None):
                calls.append((url, dict(data), allow_redirects, timeout, dict(headers or {})))
                idx = len(calls)
                if idx == 1:
                    return SimpleNamespace(status_code=200, text='{"flag":"1","msg":"预检通过"}', headers={}, url=url)
                if idx == 2:
                    return SimpleNamespace(status_code=200, text='{"flag":"-1","msg":"人数已满"}', headers={}, url=url)
                if idx == 3:
                    return SimpleNamespace(status_code=302, text='', headers={'Location': 'https://jaccount.sjtu.edu.cn/jaccount/login'}, url=url)
                return SimpleNamespace(status_code=503, text='系统维护中', headers={}, url=url)

        fake_requests = SimpleNamespace(Session=FakeSession, RequestException=OSError)
        with patch.dict('sys.modules', {'requests': fake_requests}):
            kind1, flag1, msg1 = client.precheck_select(
                None, 'LIVE_DO_JXB', 'BIO1005', '海洋世界探秘', tab,
                'jxb_ids=OLD&bj=7&Cookie=secret',
            )
            kind2, flag2, msg2 = client.save_select(
                None, 'LIVE_DO_JXB', 'BIO1005', '海洋世界探秘', tab,
                'jxb_ids=OLD&sxbj=1&xxkbj=0&qz=0&jcxx_id=',
            )
            kind3, _, _ = client.precheck_select(None, 'LIVE_DO_JXB', 'BIO1005', '海洋世界探秘', tab)
            kind4, _, _ = client.save_select(None, 'LIVE_DO_JXB', 'BIO1005', '海洋世界探秘', tab)

        self.assertEqual((kind1, flag1, msg1), (Kind.SUCCESS, '1', '预检通过'))
        self.assertEqual((kind2, flag2, msg2), (Kind.BUSINESS_RETRY, '-1', '人数已满'))
        self.assertEqual(kind3, Kind.SESSION_EXPIRED)
        self.assertEqual(kind4, Kind.MAINTENANCE_OR_TRANSIENT)
        self.assertEqual(calls[0][0], URL_PRECHECK)
        self.assertFalse(calls[0][2])
        self.assertEqual((calls[0][1]['jxb_ids'], calls[0][1]['bj']), ('LIVE_DO_JXB', '7'))
        self.assertEqual(calls[1][0], URL_SAVE)
        self.assertFalse(calls[1][2])
        self.assertEqual((calls[1][1]['jxb_ids'], calls[1][1]['sxbj'], calls[1][1]['kcmc']), ('LIVE_DO_JXB', '1', '海洋世界探秘'))

    def test_selenium_sso_reauth_and_need_reauth_capture(self):
        import sys
        import types

        class FakeClient:
            def __init__(self):
                self.synced = []
                self.ping_result = (Kind.SUCCESS, '')

            def sync_cookies_from_list(self, cookies, user_agent):
                self.synced.append((list(cookies), user_agent))

            def keepalive_ping(self):
                return self.ping_result

        class FakeCaptcha:
            def __init__(self, png):
                self.screenshot_as_png = png
                self.size = {'width': 110, 'height': 36}

            def is_displayed(self):
                return True

            def get_attribute(self, name):
                return {
                    'id': 'captcha-img',
                    'class': '',
                    'src': 'https://jaccount.sjtu.edu.cn/jaccount/captcha?uuid=test',
                }.get(name)

            def click(self):
                pass

        class FakeDriver:
            def __init__(self, mode):
                self.mode = mode
                self.current_url = 'https://i.sjtu.edu.cn/xsxk/zzxkyzb_cxZzxkYzbIndex.html'
                self.scripts = []
                self.png = generate_mock_captcha_png()

            def get(self, url):
                if self.mode == 'sso_ok':
                    self.current_url = 'https://i.sjtu.edu.cn/xsxk/zzxkyzb_cxZzxkYzbIndex.html'
                else:
                    self.current_url = 'https://jaccount.sjtu.edu.cn/jaccount/jalogin'

            def find_elements(self, by, value):
                if self.mode == 'need_captcha':
                    if value in ('input-login-captcha', 'input-login-user') or 'captcha' in value:
                        return [FakeCaptcha(self.png)]
                return []

            def execute_script(self, script, *args):
                self.scripts.append(script)
                if 'navigator.userAgent' in script:
                    return 'FakeUA/1.0'
                return True

            def get_cookies(self):
                return [{'name': 'JSESSIONID', 'value': 'fresh-cookie', 'domain': 'i.sjtu.edu.cn', 'path': '/'}]

            def quit(self):
                pass

        fake_by = SimpleNamespace(ID='id', CSS_SELECTOR='css selector', XPATH='xpath')
        selenium_mod = types.ModuleType('selenium')
        webdriver_mod = types.ModuleType('selenium.webdriver')
        common_mod = types.ModuleType('selenium.webdriver.common')
        by_mod = types.ModuleType('selenium.webdriver.common.by')
        by_mod.By = fake_by
        support_mod = types.ModuleType('selenium.webdriver.support')
        ui_mod = types.ModuleType('selenium.webdriver.support.ui')

        class FakeWait:
            def __init__(self, driver, timeout):
                self.driver = driver

            def until(self, predicate):
                return predicate(self.driver)

        ui_mod.WebDriverWait = FakeWait

        with patch.dict(sys.modules, {
            'selenium': selenium_mod,
            'selenium.webdriver': webdriver_mod,
            'selenium.webdriver.common': common_mod,
            'selenium.webdriver.common.by': by_mod,
            'selenium.webdriver.support': support_mod,
            'selenium.webdriver.support.ui': ui_mod,
        }):
            client = FakeClient()
            manager = SeleniumAuthManager(client)
            manager._driver = FakeDriver('sso_ok')
            ok, png, _ = manager.attempt_sso_silent_reauth()
            self.assertTrue(ok)
            self.assertIsNone(png)
            self.assertEqual(manager.get_auth_state(), AuthState.AUTHENTICATED)
            self.assertEqual(client.synced[-1][0][0]['value'], 'fresh-cookie')

            synced_before = len(client.synced)
            self.assertTrue(manager.keepalive_browser())
            self.assertEqual(len(client.synced), synced_before)

            manager._driver = FakeDriver('need_captcha')
            ok2, png2, _ = manager.attempt_sso_silent_reauth()
            self.assertFalse(ok2)
            self.assertTrue(png2.startswith(b'\x89PNG\r\n\x1a\n'))
            self.assertEqual(manager.get_auth_state(), AuthState.NEED_REAUTH)
            manager.logout()
