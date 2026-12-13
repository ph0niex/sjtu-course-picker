"""Offline Zhengfang simulation with rotating teaching-class tokens."""

from dataclasses import replace
from functools import lru_cache
import os
import struct
from threading import RLock
import zlib

from .auth_manager import BaseAuthManager
from .models import AuthState, CourseItem, CourseTab, ResponseKind as Kind, TeachingClass
from .sjtu_client import BaseSJTUClient


@lru_cache(maxsize=8)
def generate_mock_captcha_png(label_hint='MOCK'):
    glyphs = {'M': (17, 27, 21, 21, 17, 17, 17), 'O': (14, 17, 17, 17, 17, 17, 14),
              'C': (15, 16, 16, 16, 16, 16, 15), 'K': (17, 18, 20, 24, 20, 18, 17)}
    label = label_hint.upper()[:6] or 'MOCK'
    width, height, scale = 160, 56, 4
    left = (width - (len(label) * 6 - 1) * scale) // 2
    rows = bytearray()
    for row in range(height):
        rows.append(0)
        for column in range(width):
            x, y = (column - left) // scale, (row - 14) // scale
            on = (0 <= x < len(label) * 6 and 0 <= y < 7 and x % 6 < 5
                  and glyphs.get(label[x // 6], (31, 17, 17, 17, 17, 17, 31))[y] & (16 >> (x % 6)))
            rows.extend((42, 34, 97) if on else ((218, 222, 254) if (column + row) % 13 < 2 else (244, 246, 255)))

    def chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data))

    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(rows)) + chunk(b'IEND', b''))


class MockSJTUClient(BaseSJTUClient):
    def __init__(self):
        self._lock = RLock()
        self.session_epoch = 0
        self._expired = True
        self._recoverable = False
        self._maintenance = 0
        self._picked = set()
        modules = [{'code': code, 'label': label} for code, label in
                   [('23', '人文学科'), ('83', '社会科学'), ('24', '自然科学'), ('25', '工程技术')]]
        self._tabs = [CourseTab('10', 'MOCK_XKKZ_10', '通识教育', kcgs_options=modules),
                      CourseTab('05', 'MOCK_XKKZ_05', '体育'), CourseTab('06', 'MOCK_XKKZ_06', '任意选修')]
        self._courses = {}
        self._classes = {}
        for course_id, name, tab, module, credits, offerings in (
            ('BIO1005', '海洋世界探秘', '10', '24', 2, [('王老师', '周三 3–4节', 40, 40), ('陈老师', '周五 1–2节', 35, 35)]),
            ('PHIL1101', '逻辑学导论', '10', '23', 2, [('李老师', '周二 3–4节', 30, 28)]),
            ('PHYS1002', '宇宙探索', '10', '24', 2, [('赵老师', '周四 5–6节', 50, 50)]),
            ('SOC1201', '社会调查入门', '10', '83', 2, [('周老师', '周二 5–6节', 35, 30)]),
            ('ENG1202', '工程设计与实践', '10', '25', 3, [('林老师', '周三 7–8节', 45, 43)]),
            ('PE1012', '羽毛球', '05', '', 1, [('许老师', '周一 3–4节', 24, 24)]),
            ('ART1102', '数字摄影', '06', '', 1.5, [('吴老师', '周五 5–6节', 25, 18)]),
        ):
            self._courses[course_id] = CourseItem(course_id, name, credits, tab, f'MOCK_XKKZ_{tab}', module,
                                                  next((item['label'] for item in modules if item['code'] == module), ''))
            self._classes[course_id] = [TeachingClass(f'{course_id}-{index}', '', course_id, f'{name} {index}班',
                                                     teacher, '闵行校区', period, capacity, selected, credits)
                                        for index, (teacher, period, capacity, selected) in enumerate(offerings, 1)]

    def _gate(self):
        if self._maintenance:
            self._maintenance -= 1
            return Kind.MAINTENANCE_OR_TRANSIENT, '模拟 HTTP 503 维护'
        if self._expired:
            return Kind.SESSION_EXPIRED, '模拟会话过期'
        return Kind.SUCCESS, ''

    def _token(self, teaching_class):
        return f'MOCK-{self.session_epoch}-{teaching_class.jxb_id}'

    def sync_cookies_from_list(self, cookies, user_agent):
        with self._lock:
            self._expired = not bool(cookies)
            self._recoverable = False
            if cookies:
                self.session_epoch += 1

    def export_cookies(self):
        return []

    def authenticate(self, *, silent=False):
        with self._lock:
            if silent and self._expired and not self._recoverable:
                return False
            self.sync_cookies_from_list([{}], '')
            return True

    def keepalive_ping(self):
        with self._lock:
            return self._gate()

    def discover_context(self):
        with self._lock:
            kind, message = self._gate()
            tabs = [CourseTab.from_dict(tab.to_dict()) for tab in self._tabs] if kind == Kind.SUCCESS else []
            return dict(hidden_inputs={'xklc': '4'} if tabs else {}, tabs=tabs, error=message or None, response_kind=kind)

    def search_courses(self, kklxdm, xkkz_id, keyword='', kcgs_list=None, page=1, page_size=30):
        with self._lock:
            kind, message = self._gate()
            if kind != Kind.SUCCESS:
                return kind, [], message
            results = []
            for course in self._courses.values():
                if course.kklxdm != kklxdm or (xkkz_id and course.xkkz_id != xkkz_id):
                    continue
                if kcgs_list and course.kcgs_code not in kcgs_list:
                    continue
                classes = self._classes[course.kch_id]
                teacher = ' / '.join(item.teacher for item in classes)
                period = ' / '.join(item.time_text for item in classes)
                if keyword.strip().casefold() not in ' '.join((course.kcmc, course.kch_id, teacher, period)).casefold():
                    continue
                results.append(replace(course, teacher=teacher, time_text=period, capacity=sum(item.capacity for item in classes),
                                       selected=sum(item.selected for item in classes),
                                       available=any(item.selected < item.capacity for item in classes)))
            return kind, results[(page - 1) * page_size:page * page_size], ''

    def query_teaching_classes(self, course_id, tab_context=None, fallback_query_payload=''):
        with self._lock:
            kind, message = self._gate()
            if kind != Kind.SUCCESS:
                return kind, [], message
            course = self._courses.get(course_id)
            if course is None or (tab_context and tab_context.kklxdm != course.kklxdm):
                return Kind.BUSINESS_RETRY, [], '未找到该课程'
            return kind, [replace(item, do_jxb_id=self._token(item)) for item in self._classes[course_id]], ''

    def _check(self, jxb_id, kch_id, *, save):
        with self._lock:
            kind, message = self._gate()
            if kind != Kind.SUCCESS:
                return kind, None, message
            match = next((item for item in self._classes.get(kch_id, ()) if self._token(item) == jxb_id), None)
            if match is None:
                return Kind.TOKEN_STALE, '-1', '模拟教学班标识已过期'
            if kch_id in self._picked or match.selected >= match.capacity:
                return Kind.BUSINESS_RETRY, '-1', '该课已选或暂无名额'
            if save:
                match.selected += 1
                self._picked.add(kch_id)
            return Kind.SUCCESS, '1', '模拟选课成功' if save else '模拟预检通过'

    def precheck_select(self, target, jxb_id, kch_id, kcmc, tab_context=None, fallback_payload=''):
        return self._check(jxb_id, kch_id, save=False)

    def save_select(self, target, jxb_id, kch_id, kcmc, tab_context=None, fallback_payload=''):
        return self._check(jxb_id, kch_id, save=True)

    def simulate_seat_open(self, course_id='BIO1005'):
        with self._lock:
            classes = self._classes.get(course_id)
            if not classes:
                raise ValueError('未知模拟课程')
            full = next((item for item in classes if item.selected >= item.capacity), None)
            if full is not None:
                full.selected -= 1

    def simulate_session_expired(self, sso_recoverable=True):
        with self._lock:
            self._expired, self._recoverable = True, sso_recoverable

    def simulate_maintenance(self, count=2):
        with self._lock:
            self._maintenance = count


class MockAuthManager(BaseAuthManager):
    def __init__(self, client):
        super().__init__(client)
        # 模拟环境默认有账号密码，方便直接演示自动重新登录；
        # 也可以用环境变量 SJTU_USERNAME / SJTU_PASSWORD 覆盖。
        self._credentials = (os.environ.get('SJTU_USERNAME') or 'mock-user',
                             os.environ.get('SJTU_PASSWORD') or 'mock-pass')

    def get_env_config_status(self):
        with self._lock:
            username, password = self._credentials
            return {
                'credentials_configured': bool(username and password),
                'api_key_configured': True,
            }

    def start_env_login(self):
        with self._lock:
            username, password = self._credentials
            if not username or not password:
                return AuthState.ERROR, None, '未配置环境变量账号密码'
            return self.start_credential_login(username, password)

    def start_credential_login(self, username, password):
        with self._lock:
            self._credentials = (username.strip(), password)
            self.client.authenticate()
            self._state, self._captcha_png, self._last_error = AuthState.AUTHENTICATED, None, ''
            return AuthState.AUTHENTICATED, None, '模拟登录成功（验证码自动识别为 MOCK）'

    def attempt_sso_silent_reauth(self):
        with self._lock:
            if self.client.authenticate(silent=True):
                self._state, self._captcha_png, self._last_error = AuthState.AUTHENTICATED, None, ''
                return True, None, '模拟 SSO 续期成功'
            return self._auto_credential_reauth()

    def _auto_credential_reauth(self):
        """模拟后端自动重新登录：把验证码当作已被自动识别为 MOCK。"""
        with self._lock:
            username, password = self._credentials
            if not username or not password:
                self._state = AuthState.NEED_REAUTH
                self._captcha_png = generate_mock_captcha_png()
                self._last_error = '没有可用的账号密码，无法自动重新登录'
                return False, self._captcha_png, self._last_error
            self.client.authenticate()
            self._state, self._captcha_png, self._last_error = AuthState.AUTHENTICATED, None, ''
            return True, None, f'模拟自动重新登录成功（账号 {username}，验证码自动识别为 MOCK）'

    def keepalive_browser(self):
        return self.get_auth_state() == AuthState.AUTHENTICATED

    def logout(self):
        with self._lock:
            self.client.sync_cookies_from_list([], '')
            self._state, self._captcha_png, self._last_error = AuthState.LOGGED_OUT, None, ''
