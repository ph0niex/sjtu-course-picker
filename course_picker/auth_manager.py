"""Authentication manager; credentials and CAPTCHA stay in memory.

检测到登录失效后优先走 jAccount SSO 静默续期；需要验证码时，若本地保存了
账号密码（网页登录时记忆，或环境变量 SJTU_USERNAME / SJTU_PASSWORD），则用
DeepSeek 视觉模型自动识别验证码并在后端自动重新登录。
"""

from abc import ABC, abstractmethod
import os
from pathlib import Path
import re
from threading import Event, RLock
from urllib.parse import urlsplit

from .config import PORTAL_HOME_URL, SELECTION_INDEX_URL, load_dotenv
from .models import AuthState, ResponseKind
from course_picker import VisionError, recognize_image

_ENV_AUTH_KEYS = ('DEEPSEEK_API_KEY', 'SJTU_USERNAME', 'SJTU_PASSWORD')

class BaseAuthManager(ABC):
    def __init__(self, client):
        self.client = client
        self._lock = RLock()
        self._state = AuthState.LOGGED_OUT
        self._captcha_png = None
        self._last_error = ''

    def get_auth_state(self):
        with self._lock:
            return self._state

    def get_last_error(self):
        with self._lock:
            return self._last_error

    @abstractmethod
    def start_credential_login(self, username, password): ...

    @abstractmethod
    def attempt_sso_silent_reauth(self): ...

    @abstractmethod
    def keepalive_browser(self): ...

    @abstractmethod
    def logout(self): ...

    def has_open_browser(self):
        return False

    def sync_from_browser(self, *, non_blocking=False):
        return False, '当前模式不支持同步浏览器登录态'

    def get_env_config_status(self):
        return {'credentials_configured': False, 'api_key_configured': False}

    def start_env_login(self):
        return AuthState.ERROR, None, '未配置环境变量账号密码'


class SeleniumAuthManager(BaseAuthManager):
    def __init__(self, client, dotenv_path=None):
        super().__init__(client)
        self._driver = None
        self._cancel = Event()
        self._dotenv_path = Path(dotenv_path) if dotenv_path else None
        self._dotenv_mtime = None
        self._credentials = self._get_env_credentials()
        self._last_sync_error = ''
        self._last_handles = ()

    def _reload_dotenv_if_needed(self):
        if not self._dotenv_path or not self._dotenv_path.is_file():
            return
        try:
            mtime = self._dotenv_path.stat().st_mtime
        except OSError:
            return
        if self._dotenv_mtime is None:
            load_dotenv(self._dotenv_path, override=False, keys=_ENV_AUTH_KEYS)
            self._dotenv_mtime = mtime
        elif mtime != self._dotenv_mtime:
            load_dotenv(self._dotenv_path, override=True, keys=_ENV_AUTH_KEYS)
            self._dotenv_mtime = mtime

    def _get_env_credentials(self):
        self._reload_dotenv_if_needed()
        return ((os.environ.get('SJTU_USERNAME') or '').strip(),
                os.environ.get('SJTU_PASSWORD') or '')

    def get_env_config_status(self):
        with self._lock:
            username, password = self._get_env_credentials()
            return {
                'credentials_configured': bool(username and password),
                'api_key_configured': bool((os.environ.get('DEEPSEEK_API_KEY') or '').strip()),
            }

    def start_env_login(self):
        with self._lock:
            username, password = self._get_env_credentials()
            if not username or not password:
                self._state, self._captcha_png = AuthState.ERROR, None
                self._last_error = '未在 .env 或环境变量中配置 SJTU_USERNAME 和 SJTU_PASSWORD'
                return AuthState.ERROR, None, self._last_error
            return self.start_credential_login(username, password)

    def _close(self):
        self._cancel.set()
        if self._driver is not None:
            try:
                self._driver.quit()
            except Exception:
                pass
            finally:
                self._driver = None

    def _open(self):
        from selenium import webdriver
        from selenium.webdriver.common.by import By

        self.logout()
        self._cancel = Event()
        options = webdriver.ChromeOptions()
        options.add_argument('--incognito')
        options.add_experimental_option('prefs', {'credentials_enable_service': False,
                                                   'profile.password_manager_enabled': False})
        self._driver = webdriver.Chrome(options=options)
        self._driver.set_page_load_timeout(25)
        self._driver.get(PORTAL_HOME_URL)
        links = self._driver.find_elements(By.ID, 'authJwglxtLoginURL')
        if links:
            links[0].click()

    def _trusted_login_page(self):
        url = urlsplit(self._driver.current_url)
        return url.scheme == 'https' and url.hostname in ('i.sjtu.edu.cn', 'jaccount.sjtu.edu.cn')

    def _login_elements_visible(self):
        """登录表单字段是否可见；隐藏元素不算，避免误判为未登录。

        只检查账号/验证码输入框：门户首页即使已登录也可能保留
        ``#authJwglxtLoginURL`` 这个 SSO 入口，不能拿它判断登录态。
        """
        from selenium.webdriver.common.by import By

        for name in ('input-login-user', 'input-login-captcha'):
            if any(item.is_displayed() for item in self._driver.find_elements(By.ID, name)):
                return True
        return False

    def _login_form_present(self):
        from selenium.webdriver.common.by import By

        return any(item.is_displayed() for item in self._driver.find_elements(By.ID, 'input-login-user'))

    def _find_captcha_image(self):
        """定位真正的验证码图片，排除左侧二维码、图标等干扰元素。"""
        from selenium.webdriver.common.by import By

        selectors = (
            "img#captcha-img",
            "img[id*='captcha' i]",
            "img[src*='captcha' i]",
            "img[src*='uuid' i]",
        )
        for selector in selectors:
            for item in self._driver.find_elements(By.CSS_SELECTOR, selector):
                if not item.is_displayed():
                    continue
                identity = ' '.join(filter(None, (
                    item.get_attribute('id'),
                    item.get_attribute('class'),
                    item.get_attribute('src'),
                ))).lower()
                # 二维码/图标不是验证码，直接跳过
                if 'qr' in identity or 'icon' in identity:
                    continue
                size = item.size or {}
                if size.get('width', 0) < 40 or size.get('height', 0) < 16:
                    continue
                return item
        # 最后按已知 id / 旧版 XPath 兜底
        fallback = self._driver.find_elements(
            By.XPATH,
            "//*[@id='captcha-img'] | /html/body/div/div[2]/div/div[2]/div[2]/div[2]/form[2]/div/div[3]/div/img",
        )
        return next((item for item in fallback if item.is_displayed()), None)

    def _capture(self, *, refresh=False):
        from selenium.webdriver.support.ui import WebDriverWait

        if not self._trusted_login_page():
            raise ValueError('不可信登录页面')
        wait = WebDriverWait(self._driver, 8)
        image = wait.until(lambda driver: self._find_captcha_image())
        if refresh:
            image.click()
        self._captcha_png = wait.until(lambda driver: (current := self._find_captcha_image()) and
                                       driver.execute_script('return arguments[0].complete && arguments[0].naturalWidth > 0', current)
                                       and current.screenshot_as_png)
        return self._captcha_png

    def has_open_browser(self):
        return self._driver is not None

    @staticmethod
    def _is_login_or_callback_url(url_parts):
        if url_parts.scheme != 'https' or url_parts.hostname != 'i.sjtu.edu.cn':
            return True
        return bool(re.search(
            r'(?:^|/)(?:jaccountlogin|login(?:_slogin)?(?:\.html)?|oauth|cas)(?:$|/)',
            url_parts.path,
            re.I,
        ))

    def _login_entry_visible(self):
        from selenium.webdriver.common.by import By

        return any(item.is_displayed() for item in self._driver.find_elements(By.ID, 'authJwglxtLoginURL'))

    def _page_ready(self):
        try:
            state = self._driver.execute_script('return document.readyState')
        except Exception:
            return False
        return state != 'loading'

    def _on_authenticated_portal(self):
        url = urlsplit(self._driver.current_url)
        if self._is_login_or_callback_url(url):
            return False
        if not self._page_ready() or self._login_elements_visible():
            return False
        if url.path in ('', '/') and self._login_entry_visible():
            return False
        return True

    def _select_portal_window(self, *, scan_all=False):
        try:
            handles = getattr(self._driver, 'window_handles', None)
        except Exception:
            self._close()
            return False

        if not isinstance(handles, (list, tuple)) or not handles:
            try:
                _ = self._driver.current_url
                return True
            except Exception:
                self._close()
                return False

        current_alive = True
        try:
            if self._on_authenticated_portal():
                self._last_handles = tuple(handles)
                return True
        except Exception:
            current_alive = False

        if not current_alive:
            try:
                self._driver.switch_to.window(handles[-1])
            except Exception:
                self._close()
                return False

        if len(handles) > 1 and (scan_all or tuple(handles) != self._last_handles):
            original = getattr(self._driver, 'current_window_handle', None)
            for handle in reversed(handles):
                try:
                    self._driver.switch_to.window(handle)
                    if self._on_authenticated_portal():
                        self._last_handles = tuple(handles)
                        return True
                except Exception:
                    continue
            if original in handles:
                try:
                    self._driver.switch_to.window(original)
                except Exception:
                    pass

        self._last_handles = tuple(handles)
        return True

    def _sync_if_authenticated(self, navigate=True):
        self._last_sync_error = ''
        if not self._on_authenticated_portal():
            return False
        if navigate and not urlsplit(self._driver.current_url).path.endswith('cxZzxkYzbIndex.html'):
            self._driver.get(SELECTION_INDEX_URL)
        if not self._on_authenticated_portal():
            return False
        self.client.sync_cookies_from_list(self._driver.get_cookies(),
                                           self._driver.execute_script('return navigator.userAgent'))
        kind, ping_message = self.client.keepalive_ping()
        if kind == ResponseKind.SESSION_EXPIRED:
            self._last_sync_error = ping_message or '教务系统判定会话已失效'
            return False
        # SUCCESS 或维护/网络瞬时异常：浏览器已停在选课页且没有登录表单，
        # 说明浏览器会话仍然有效，不应因页面解析/维护波动误判为登录失败；
        # 维护与退避由捡课引擎统一处理。
        self._state, self._captcha_png, self._last_error = AuthState.AUTHENTICATED, None, ''
        return True

    def sync_from_browser(self, *, non_blocking=False):
        acquired = self._lock.acquire(blocking=not non_blocking)
        if not acquired:
            return False, ''
        try:
            if self._state == AuthState.AUTHENTICATED:
                return True, '已登录'
            if self._driver is None:
                return False, '未检测到已打开的登录浏览器，请先点击自动登录'
            if not self._select_portal_window(scan_all=not non_blocking):
                return False, '登录浏览器已关闭，请重新点击自动登录'
            if self._sync_if_authenticated(navigate=True):
                return True, '已从浏览器同步登录态'
            if self._last_sync_error:
                return False, f'浏览器已在教务页面，但会话校验未通过：{self._last_sync_error}'
            return False, '浏览器尚未完成登录，请在 Chrome 中登录到教务系统后再试'
        finally:
            self._lock.release()

    def _fail(self, message):
        self._close()
        self.client.sync_cookies_from_list([], '')
        self._state, self._captcha_png, self._last_error = AuthState.ERROR, None, message
        return message

    def start_credential_login(self, username, password):
        with self._lock:
            self._reload_dotenv_if_needed()
            self._credentials = (username.strip(), password)
            success, _, message = self._auto_credential_reauth()
            if success:
                self._state, self._captcha_png, self._last_error = AuthState.AUTHENTICATED, None, ''
                return AuthState.AUTHENTICATED, None, message
            self._state, self._captcha_png = AuthState.ERROR, None
            self._last_error = message
            return AuthState.ERROR, None, message

    def attempt_sso_silent_reauth(self):
        with self._lock:
            if self._driver is None:
                return self._auto_credential_reauth()
            try:
                from selenium.webdriver.common.by import By
                from selenium.webdriver.support.ui import WebDriverWait

                self._driver.get(PORTAL_HOME_URL)
                links = self._driver.find_elements(By.ID, 'authJwglxtLoginURL')
                if links:
                    links[0].click()

                def settled(driver):
                    if self._sync_if_authenticated(navigate=True):
                        return 'authenticated'
                    if self._login_elements_visible():
                        return 'login_required'
                    return False

                outcome = WebDriverWait(self._driver, 10).until(settled)
                if outcome == 'authenticated':
                    return True, None, 'SSO 静默续期成功'
                return self._auto_credential_reauth()
            except Exception:
                return self._auto_credential_reauth()

    def keepalive_browser(self):
        with self._lock:
            if self._driver is None or self._state != AuthState.AUTHENTICATED:
                return False
            try:
                if not self._on_authenticated_portal():
                    return False
                self._driver.execute_script(
                    'fetch("/xsxk/zzxkyzb_cxZzxkYzbIndex.html?gnmkdm=N253512&layout=default", {credentials: "include"}).catch(() => {});'
                )
                return True
            except Exception:
                return False

    def logout(self):
        with self._lock:
            self._close()
            self.client.sync_cookies_from_list([], '')
            self._state, self._captcha_png, self._last_error = AuthState.LOGGED_OUT, None, ''

    def _fallback_need_reauth(self, message):
        """自动重登不可用时回退：置 NEED_REAUTH 并尝试截取验证码供展示。"""
        self.client.sync_cookies_from_list([], '')
        self._state = AuthState.NEED_REAUTH
        self._last_error = message
        try:
            self._capture()
        except Exception:
            self._captcha_png = None
        return False, self._captcha_png, self._last_error

    def _recognize_captcha_text(self):
        """用 DeepSeek 视觉模型识别内存中的验证码 PNG，只保留 ASCII 字母数字。"""
        if not self._captcha_png:
            return ''
        self._reload_dotenv_if_needed()
        if not os.environ.get('DEEPSEEK_API_KEY'):
            self._last_error = '未设置 DEEPSEEK_API_KEY，无法自动识别验证码'
            return ''
        try:
            text = recognize_image(
                self._captcha_png,
                prompt='这是一张登录验证码图片。请只输出图片中的验证码字符（字母和数字），'
                       '不要输出解释、空格、标点或其他内容；'
                       '如果图片是二维码、图标或没有验证码文字，请只输出空字符串。',
                mime_type='image/png',
            )
        except VisionError as exc:
            self._last_error = f'验证码自动识别失败：{exc}'
            return ''
        # 过滤模型可能输出的占位词/无关词，再只保留 ASCII 字母数字
        text = re.sub(r'(?i)\b(?:unknown|unknow|none|null|empty|n/?a)\b', '', text)
        code = ''.join(ch for ch in text if ch.isascii() and ch.isalnum())
        if not code or code.lower() in {'qrcode', 'unknown', 'none', 'null', 'empty', 'na'} or 'qrcode' in code.lower():
            self._last_error = '验证码识别结果无效（疑似二维码/占位图）'
            return ''
        self._last_error = ''
        return code

    def _auto_credential_reauth(self):
        """用已记录的账号密码自动重新登录，含验证码自动识别与重试。"""
        username, password = self._credentials
        if not username or not password:
            return self._fallback_need_reauth('没有可用的账号密码，无法自动重新登录')

        from selenium.common.exceptions import TimeoutException
        from selenium.webdriver.common.by import By
        from selenium.webdriver.common.keys import Keys
        from selenium.webdriver.support.ui import WebDriverWait

        last_error = '自动重新登录失败'
        for attempt in range(1, 4):
            try:
                if self._driver is not None:
                    self._select_portal_window(scan_all=True)
                if self._driver is None:
                    try:
                        self._open()
                    except Exception as exc:
                        last_error = f'无法启动浏览器自动重登：{exc}'
                        break

                # 上一次提交可能其实已经登录成功：先确认，避免把已登录会话误判为失败
                if self._sync_if_authenticated():
                    self._state = AuthState.AUTHENTICATED
                    return True, None, '已登录'

                # 不在登录表单上（例如浏览器停在选课页）时，回到门户登录入口
                if not self._login_form_present():
                    self._driver.get(PORTAL_HOME_URL)
                    links = self._driver.find_elements(By.ID, 'authJwglxtLoginURL')
                    if links:
                        links[0].click()

                    def entry_settled(browser):
                        if self._sync_if_authenticated():
                            return 'authenticated'
                        if self._login_form_present():
                            return 'login_form'
                        return False

                    # 等待 SSO 完成跳转或出现账号密码登录表单
                    if WebDriverWait(self._driver, 8).until(entry_settled) == 'authenticated':
                        self._state = AuthState.AUTHENTICATED
                        return True, None, 'SSO 已登录'

                user = WebDriverWait(self._driver, 8).until(
                    lambda browser: browser.find_element(By.ID, 'input-login-user'))
                user.clear()
                user.send_keys(username)
                secret = self._driver.find_element(By.ID, 'input-login-pass')
                secret.clear()
                secret.send_keys(password)

                self._capture()
                code = self._recognize_captcha_text()
                if not code:
                    last_error = self._last_error or '验证码识别失败'
                    if self._last_error and 'DEEPSEEK_API_KEY' in self._last_error:
                        break
                    # 换一张验证码再试，避免对同一张图反复识别
                    try:
                        self._capture(refresh=True)
                    except Exception:
                        pass
                    continue

                captcha = self._driver.find_element(By.ID, 'input-login-captcha')
                captcha.clear()
                captcha.send_keys(code)
                form = captcha.find_element(By.XPATH, './ancestor::form')
                buttons = form.find_elements(By.CSS_SELECTOR, 'button[type=submit], input[type=submit]')
                if buttons:
                    buttons[0].click()
                else:
                    captcha.send_keys(Keys.ENTER)
                WebDriverWait(self._driver, 10).until(
                    lambda browser: self._sync_if_authenticated())
                self._captcha_png = None
                return True, None, '已自动重新登录'
            except TimeoutException:
                if self._last_sync_error:
                    last_error = f'验证码错误或登录未完成（第 {attempt} 次）：{self._last_sync_error}'
                else:
                    last_error = f'验证码错误或登录未完成（第 {attempt} 次），自动重试'
            except Exception as exc:
                last_error = f'自动重新登录失败：{exc}'

        if self._driver is not None and self._select_portal_window(scan_all=True) and self._sync_if_authenticated():
            self._captcha_png = None
            return True, None, '已登录'

        self.client.sync_cookies_from_list([], '')
        self._state = AuthState.NEED_REAUTH
        self._captcha_png = None
        self._last_error = last_error
        return False, None, last_error