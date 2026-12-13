import os
import sys
import types
import unittest
from types import SimpleNamespace
from unittest import mock

from course_picker.auth_manager import SeleniumAuthManager
from course_picker.mock_sjtu import generate_mock_captcha_png
from course_picker.models import AuthState, ResponseKind


class _FakeClient:
    def __init__(self):
        self.synced = []

    def sync_cookies_from_list(self, cookies, user_agent):
        self.synced.append((list(cookies), user_agent))

    def keepalive_ping(self):
        return (ResponseKind.SUCCESS, '')


class _Input:
    def __init__(self):
        self.value = ''

    def clear(self):
        self.value = ''

    def send_keys(self, text):
        self.value += text


class _CaptchaImage:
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


class _SubmitButton:
    def __init__(self, driver):
        self.driver = driver

    def click(self):
        self.driver.submitted = True


class _Form:
    def __init__(self, driver):
        self.driver = driver

    def find_elements(self, by, value):
        return [_SubmitButton(self.driver)]


class _CaptchaInput(_Input):
    def __init__(self, driver):
        super().__init__()
        self.driver = driver

    def find_element(self, by, value):
        if value == './ancestor::form':
            return _Form(self.driver)
        raise AssertionError(f'unexpected find_element: {value}')


class _FakeDriver:
    def __init__(self):
        self.png = generate_mock_captcha_png()
        self.submitted = False
        self.user = _Input()
        self.password = _Input()
        self.captcha = _CaptchaInput(self)

    @property
    def current_url(self):
        if self.submitted:
            return 'https://i.sjtu.edu.cn/xsxk/zzxkyzb_cxZzxkYzbIndex.html'
        return 'https://jaccount.sjtu.edu.cn/jaccount/jalogin'

    def get(self, url):
        pass

    def find_element(self, by, value):
        if value == 'input-login-user':
            return self.user
        if value == 'input-login-pass':
            return self.password
        if value == 'input-login-captcha':
            return self.captcha
        raise AssertionError(f'unexpected find_element: {value}')

    def find_elements(self, by, value):
        if value in ('input-login-user', 'input-login-captcha'):
            return [] if self.submitted else [_CaptchaImage(self.png)]
        if 'captcha' in value:
            return [_CaptchaImage(self.png)]
        return []

    def execute_script(self, script, *args):
        return True

    def get_cookies(self):
        return [{'name': 'JSESSIONID', 'value': 'auto-cookie', 'domain': 'i.sjtu.edu.cn', 'path': '/'}]

    def quit(self):
        pass


class _FakeWait:
    def __init__(self, driver, timeout):
        self.driver = driver

    def until(self, predicate):
        return predicate(self.driver)


class AutoReauthTests(unittest.TestCase):
    @staticmethod
    def _selenium_modules():
        by = SimpleNamespace(ID='id', CSS_SELECTOR='css selector', XPATH='xpath')
        keys = SimpleNamespace(ENTER='enter')
        exceptions = types.ModuleType('selenium.common.exceptions')
        exceptions.TimeoutException = TimeoutError
        ui = types.ModuleType('selenium.webdriver.support.ui')
        ui.WebDriverWait = _FakeWait
        by_mod = types.ModuleType('selenium.webdriver.common.by')
        by_mod.By = by
        keys_mod = types.ModuleType('selenium.webdriver.common.keys')
        keys_mod.Keys = keys
        support_mod = types.ModuleType('selenium.webdriver.support')
        common_mod = types.ModuleType('selenium.webdriver.common')
        webdriver_mod = types.ModuleType('selenium.webdriver')
        selenium_mod = types.ModuleType('selenium')
        return {
            'selenium': selenium_mod,
            'selenium.webdriver': webdriver_mod,
            'selenium.webdriver.common': common_mod,
            'selenium.webdriver.common.by': by_mod,
            'selenium.webdriver.common.keys': keys_mod,
            'selenium.webdriver.support': support_mod,
            'selenium.webdriver.support.ui': ui,
            'selenium.common': types.ModuleType('selenium.common'),
            'selenium.common.exceptions': exceptions,
        }

    def test_login_elements_visible_ignores_hidden(self):
        class Element:
            def __init__(self, shown):
                self.shown = shown

            def is_displayed(self):
                return self.shown

        class Driver:
            def __init__(self, shown):
                self.shown = shown

            def find_elements(self, by, value):
                return [Element(self.shown)]

        manager = SeleniumAuthManager(_FakeClient())
        with mock.patch.dict(sys.modules, self._selenium_modules()):
            manager._driver = Driver(False)
            self.assertFalse(manager._login_elements_visible())
            manager._driver = Driver(True)
            self.assertTrue(manager._login_elements_visible())

    def test_auto_credential_reauth_succeeds_with_ocr(self):
        client = _FakeClient()
        manager = SeleniumAuthManager(client)
        manager._driver = _FakeDriver()
        manager._credentials = ('student', 'secret')
        with mock.patch.dict(sys.modules, self._selenium_modules()):
            with mock.patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'sk-test'}):
                with mock.patch('course_picker.auth_manager.recognize_image',
                                return_value=' A1B2 ') as recognize:
                    ok, png, message = manager._auto_credential_reauth()
        self.assertTrue(ok)
        self.assertIsNone(png)
        self.assertEqual(message, '已自动重新登录')
        self.assertEqual(manager.get_auth_state(), AuthState.AUTHENTICATED)
        recognize.assert_called_once()
        self.assertEqual(manager._driver.user.value, 'student')
        self.assertEqual(manager._driver.password.value, 'secret')
        self.assertEqual(manager._driver.captcha.value, 'A1B2')
        self.assertTrue(client.synced)
        self.assertEqual(client.synced[-1][0][0]['value'], 'auto-cookie')

    def test_auto_credential_reauth_without_credentials_falls_back(self):
        manager = SeleniumAuthManager(_FakeClient())
        manager._driver = _FakeDriver()
        manager._credentials = ('', '')
        with mock.patch.dict(sys.modules, self._selenium_modules()):
            ok, png, message = manager._auto_credential_reauth()
        self.assertFalse(ok)
        self.assertEqual(manager.get_auth_state(), AuthState.NEED_REAUTH)
        self.assertTrue(png.startswith(b'\x89PNG\r\n\x1a\n'))
        self.assertIn('没有可用的账号密码', message)

    def test_sync_if_authenticated_rejects_callback_login_entry_and_loading(self):
        class ProbeDriver:
            def __init__(self, url, ready='complete', elements=None):
                self.current_url = url
                self.ready = ready
                self.elements = elements or {}
                self.navigated = []

            def get(self, url):
                self.navigated.append(url)

            def find_elements(self, by, value):
                return self.elements.get(value, [])

            def execute_script(self, script, *args):
                if 'document.readyState' in script:
                    return self.ready
                return 'UA'

            def get_cookies(self):
                return []

        class Visible:
            def is_displayed(self):
                return True

        manager = SeleniumAuthManager(_FakeClient())
        with mock.patch.dict(sys.modules, self._selenium_modules()):
            for driver in (
                ProbeDriver('https://i.sjtu.edu.cn/jaccountlogin?code=abc'),
                ProbeDriver('https://i.sjtu.edu.cn/xtgl/login_slogin.html'),
                ProbeDriver('https://i.sjtu.edu.cn/', elements={'authJwglxtLoginURL': [Visible()]}),
                ProbeDriver('https://i.sjtu.edu.cn/xsxk/zzxkyzb_cxZzxkYzbIndex.html', ready='loading'),
            ):
                manager._driver = driver
                self.assertFalse(manager._sync_if_authenticated())
                self.assertEqual(driver.navigated, [])

    def test_sync_from_browser_recovers_after_manual_login_and_multi_tab(self):
        class TabDriver:
            def __init__(self):
                self.window_handles = ['tab-login', 'tab-portal']
                self.current_window_handle = 'tab-login'
                self.urls = {
                    'tab-login': 'https://jaccount.sjtu.edu.cn/jaccount/jalogin',
                    'tab-portal': 'https://i.sjtu.edu.cn/xsxk/zzxkyzb_cxZzxkYzbIndex.html',
                }
                self.switch_to = SimpleNamespace(window=self._switch)

            def _switch(self, handle):
                self.current_window_handle = handle

            @property
            def current_url(self):
                return self.urls[self.current_window_handle]

            def get(self, url):
                self.urls[self.current_window_handle] = url

            def find_elements(self, by, value):
                return []

            def execute_script(self, script, *args):
                if 'document.readyState' in script:
                    return 'complete'
                return 'UA'

            def get_cookies(self):
                return [{'name': 'JSESSIONID', 'value': 'manual-cookie', 'domain': 'i.sjtu.edu.cn', 'path': '/'}]

        client = _FakeClient()
        manager = SeleniumAuthManager(client)
        manager._driver = TabDriver()
        manager._state = AuthState.ERROR
        with mock.patch.dict(sys.modules, self._selenium_modules()):
            ok, message = manager.sync_from_browser()
        self.assertTrue(ok)
        self.assertIn('同步', message)
        self.assertEqual(manager.get_auth_state(), AuthState.AUTHENTICATED)
        self.assertEqual(client.synced[-1][0][0]['value'], 'manual-cookie')

    def test_sync_from_browser_non_blocking_when_locked_and_handles_closed_driver(self):
        import threading

        class DeadDriver:
            @property
            def window_handles(self):
                raise RuntimeError('no such window')

            def quit(self):
                pass

        manager = SeleniumAuthManager(_FakeClient())
        manager._driver = DeadDriver()
        locked = threading.Event()
        release = threading.Event()

        def hold_lock():
            with manager._lock:
                locked.set()
                release.wait(timeout=2)

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()
        try:
            self.assertTrue(locked.wait(timeout=2))
            self.assertEqual(manager.sync_from_browser(non_blocking=True), (False, ''))
        finally:
            release.set()
            holder.join(timeout=2)

        with mock.patch.dict(sys.modules, self._selenium_modules()):
            ok, message = manager.sync_from_browser()
        self.assertFalse(ok)
        self.assertIn('已关闭', message)
        self.assertIsNone(manager._driver)

    def test_auto_credential_reauth_recovers_after_final_attempt_success(self):
        class LateSuccessDriver(_FakeDriver):
            def __init__(self):
                super().__init__()
                self.check_count = 0

            @property
            def current_url(self):
                self.check_count += 1
                if self.check_count > 10:
                    self.submitted = True
                return super().current_url

        client = _FakeClient()
        manager = SeleniumAuthManager(client)
        manager._driver = LateSuccessDriver()
        manager._credentials = ('student', 'secret')
        with mock.patch.dict(sys.modules, self._selenium_modules()):
            with mock.patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'sk-test'}):
                with mock.patch('course_picker.auth_manager.recognize_image', return_value=''):
                    ok, _, message = manager._auto_credential_reauth()
        self.assertTrue(ok)
        self.assertEqual(message, '已登录')
        self.assertEqual(manager.get_auth_state(), AuthState.AUTHENTICATED)

    def test_dotenv_status_login_and_reload(self):
        from pathlib import Path
        import tempfile

        with tempfile.TemporaryDirectory() as workspace:
            env_path = Path(workspace) / '.env'
            env_path.write_text(
                'DEEPSEEK_API_KEY=sk-from-dotenv\n'
                'SJTU_USERNAME=env_user\n'
                'SJTU_PASSWORD="env_pass"\n',
                encoding='utf-8',
            )
            env_backup = {k: v for k, v in os.environ.items() if k not in ('DEEPSEEK_API_KEY', 'SJTU_USERNAME', 'SJTU_PASSWORD')}
            with mock.patch.dict(os.environ, env_backup, clear=True):
                client = _FakeClient()
                manager = SeleniumAuthManager(client, dotenv_path=env_path)
                manager._driver = _FakeDriver()
                self.assertEqual(
                    manager.get_env_config_status(),
                    {'credentials_configured': True, 'api_key_configured': True},
                )
                with mock.patch.dict(sys.modules, self._selenium_modules()):
                    with mock.patch('course_picker.auth_manager.recognize_image', return_value='A1B2'):
                        state, png, message = manager.start_env_login()
                self.assertEqual(state, AuthState.AUTHENTICATED)
                self.assertIsNone(png)
                self.assertEqual(message, '已自动重新登录')
                self.assertEqual(manager._driver.user.value, 'env_user')
                self.assertEqual(manager._driver.password.value, 'env_pass')

                # Modify .env and bump mtime so reload overrides cached values
                env_path.write_text(
                    'DEEPSEEK_API_KEY=sk-updated\n'
                    'SJTU_USERNAME=env_user_2\n'
                    'SJTU_PASSWORD=env_pass_2\n',
                    encoding='utf-8',
                )
                stat = env_path.stat()
                os.utime(env_path, (stat.st_atime + 5, stat.st_mtime + 5))
                manager._driver = _FakeDriver()
                with mock.patch.dict(sys.modules, self._selenium_modules()):
                    with mock.patch('course_picker.auth_manager.recognize_image', return_value='C3D4'):
                        state2, _, _ = manager.start_env_login()
                self.assertEqual(state2, AuthState.AUTHENTICATED)
                self.assertEqual(os.environ.get('DEEPSEEK_API_KEY'), 'sk-updated')
                self.assertEqual(manager._driver.user.value, 'env_user_2')
                self.assertEqual(manager._driver.password.value, 'env_pass_2')

    def test_start_env_login_fails_when_missing(self):
        env_backup = {k: v for k, v in os.environ.items() if k not in ('DEEPSEEK_API_KEY', 'SJTU_USERNAME', 'SJTU_PASSWORD')}
        with mock.patch.dict(os.environ, env_backup, clear=True):
            manager = SeleniumAuthManager(_FakeClient())
            state, png, message = manager.start_env_login()
        self.assertEqual(state, AuthState.ERROR)
        self.assertIsNone(png)
        self.assertIn('SJTU_USERNAME', message)


if __name__ == '__main__':
    unittest.main()
