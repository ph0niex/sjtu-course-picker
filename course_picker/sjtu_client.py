"""SJTU transport interface and read-only website adapter."""

from abc import ABC, abstractmethod
import math
import re
from threading import RLock

from .config import (PORTAL_HOME_URL, SELECTION_DISPLAY_URL, SELECTION_INDEX_URL,
                     SELECTION_PART_DISPLAY_URL, URL_GET_JXB_ID, URL_PRECHECK, URL_SAVE,
                     is_course_field)
from .html_parser import (_strip_non_content_html, _visible_html_text, classify_http_response,
                          extract_jxb_list, parse_course_tabs, parse_hidden_inputs,
                          parse_json_rows, parse_kcgs_modules, parse_payload_form_multi)
from .models import CourseItem, CourseTab, ResponseKind, TeachingClass


class BaseSJTUClient(ABC):
    @abstractmethod
    def sync_cookies_from_list(self, cookies, user_agent): ...

    @abstractmethod
    def export_cookies(self): ...

    @abstractmethod
    def keepalive_ping(self): ...

    @abstractmethod
    def discover_context(self): ...

    @abstractmethod
    def search_courses(self, kklxdm, xkkz_id, keyword='', kcgs_list=None, page=1, page_size=30): ...

    @abstractmethod
    def query_teaching_classes(self, course_id, tab_context=None, fallback_query_payload=''): ...

    @abstractmethod
    def precheck_select(self, target, jxb_id, kch_id, kcmc, tab_context=None, fallback_payload=''): ...

    @abstractmethod
    def save_select(self, target, jxb_id, kch_id, kcmc, tab_context=None, fallback_payload=''): ...


def _text(row, *keys):
    return next((str(row[key]) for key in keys if isinstance(row.get(key), (str, int, float))
                 and str(row[key]).strip()), '')


def _number(row, *keys, as_type=int):
    try:
        number = as_type(_text(row, *keys))
        return number if number >= 0 and math.isfinite(number) else None
    except (ValueError, OverflowError):
        return None


def _catalog_fields(row):
    return dict(teacher=_text(row, 'jsxx', 'jsxm', 'teacher'), time_text=_text(row, 'sksj', 'time_text'),
                capacity=_number(row, 'jxbrl', 'capacity'), selected=_number(row, 'yxzrs', 'selected'),
                credits=_number(row, 'xf', 'credits', as_type=float) or 0.0)


def _read_response(response, *, page=False, selection=False):
    kind, flag, message = classify_http_response(response.status_code, response.text,
                                                 response.headers.get('Location', ''), response.url)
    if selection:
        return kind, flag, message
    if (page and response.status_code == 200 and kind == ResponseKind.MAINTENANCE_OR_TRANSIENT
            and flag is None and message == '无法识别的响应格式'):
        if (parse_hidden_inputs(response.text) or parse_course_tabs(response.text)
                or parse_kcgs_modules(response.text)):
            return ResponseKind.SUCCESS, None, ''
        visible = _visible_html_text(_strip_non_content_html(response.text))
        if re.search(r'不属于选课|不在选课|未开放选课|暂未开放', visible):
            return ResponseKind.SUCCESS, None, ''
    if not page and response.status_code == 200 and message == '无法识别的响应格式':
        try:
            parse_json_rows(response.text)
            return ResponseKind.SUCCESS, None, ''
        except ValueError:
            if extract_jxb_list(response.text):
                return ResponseKind.SUCCESS, None, ''
    if kind == ResponseKind.BUSINESS_RETRY:
        message = '教务系统未返回可用数据'
    if kind == ResponseKind.TOKEN_STALE:
        message = '教务系统不接受当前查询参数'
    return kind, flag, message if kind != ResponseKind.SUCCESS else ''


class LiveSJTUClient(BaseSJTUClient):
    def __init__(self, timeout=10.0):
        self.timeout = timeout
        self._session = None
        self._lock = RLock()
        self.discovered_hidden_inputs = {}
        self._tabs = {}

    def _get_session(self):
        import requests

        if self._session is None:
            self._session = requests.Session()
            self._session.trust_env = False
            self._session.headers.update({'Accept-Language': 'zh-CN,zh;q=0.9', 'Referer': SELECTION_INDEX_URL})
        return self._session

    def sync_cookies_from_list(self, cookies, user_agent):
        with self._lock:
            if not cookies and self._session is None:
                return
            session = self._get_session()
            session.cookies.clear()
            if not cookies:
                self.discovered_hidden_inputs.clear()
                self._tabs.clear()
            for cookie in cookies:
                domain = (cookie.get('domain') or 'i.sjtu.edu.cn').strip()
                if domain.lstrip('.').lower() not in ('i.sjtu.edu.cn', 'sjtu.edu.cn'):
                    continue
                if isinstance(cookie.get('name'), str) and isinstance(cookie.get('value'), str):
                    session.cookies.set(cookie['name'], cookie['value'], domain=domain,
                                        path=cookie.get('path') or '/', secure=bool(cookie.get('secure', True)),
                                        expires=cookie.get('expiry'))
            if user_agent:
                session.headers['User-Agent'] = user_agent

    def export_cookies(self):
        with self._lock:
            if self._session is None:
                return []
            return [dict(name=cookie.name, value=cookie.value, domain=cookie.domain,
                         path=cookie.path, secure=cookie.secure,
                         **({'expiry': cookie.expires} if cookie.expires is not None else {}))
                    for cookie in self._session.cookies]

    def _request_full(self, method, url, *, data=None, page=False, selection=False):
        try:
            import requests
        except ImportError:
            return ResponseKind.MAINTENANCE_OR_TRANSIENT, None, None, '请求失败：缺少 requests 依赖'
        try:
            session = self._get_session()
            if method == 'GET':
                response = session.get(url, allow_redirects=False, timeout=self.timeout)
            else:
                headers = {'Origin': PORTAL_HOME_URL, 'X-Requested-With': 'XMLHttpRequest'}
                if not page:
                    headers['Accept'] = 'application/json, text/javascript, */*; q=0.01'
                response = session.post(url, data=data, allow_redirects=False, timeout=self.timeout, headers=headers)
            kind, flag, message = _read_response(response, page=page, selection=selection)
            return kind, flag, response.text if kind == ResponseKind.SUCCESS else None, message
        except requests.RequestException as exc:
            return ResponseKind.MAINTENANCE_OR_TRANSIENT, None, None, f'教务系统连接失败或超时: {exc}'

    def _request(self, method, url, *, data=None, page=False):
        kind, _, text, message = self._request_full(method, url, data=data, page=page, selection=False)
        return kind, text, message

    def _form(self, tab, fallback=''):
        form = dict.fromkeys(('xkly', 'bklx_id', 'sfkkjyxdxnxq', 'kzkcgs', 'cxbj', 'fxbj', 'jxbzcxskg', 'zxgbxkkg'), '0')
        form.update(self.discovered_hidden_inputs)
        if tab:
            form.update(tab.extra_fields)
            form.update({key: getattr(tab, key) for key in ('kklxdm', 'xkkz_id', 'rwlx', 'rlkz', 'cdrlkz', 'rlzlkz', 'xklc')
                         if getattr(tab, key)})
        overrides = [(key, value) for key, value in parse_payload_form_multi(fallback) if is_course_field(key)]
        return [(key, value) for key, value in form.items() if key not in dict(overrides) and is_course_field(key)] + overrides

    def keepalive_ping(self):
        with self._lock:
            kind, _, message = self._request('GET', SELECTION_INDEX_URL, page=True)
            return kind, message

    def discover_context(self):
        with self._lock:
            kind, html, message = self._request('GET', SELECTION_INDEX_URL, page=True)
            if kind != ResponseKind.SUCCESS:
                return dict(hidden_inputs={}, tabs=[], error=message, response_kind=kind)
            hidden = parse_hidden_inputs(html)
            self.discovered_hidden_inputs = {key: val for key, val in hidden.items() if is_course_field(key)}
            tabs = parse_course_tabs(html)
            index_modules = parse_kcgs_modules(html)
            warnings = []
            for tab in tabs:
                kind, display, message = self._request('POST', SELECTION_DISPLAY_URL, data=self._form(tab), page=True)
                if kind == ResponseKind.SESSION_EXPIRED:
                    return dict(hidden_inputs={}, tabs=[], error=message, response_kind=kind)
                if display is not None:
                    tab.extra_fields = {key: val for key, val in parse_hidden_inputs(display).items() if is_course_field(key)}
                elif message and message not in warnings:
                    warnings.append(message)
                tab.kcgs_options = parse_kcgs_modules(display or '') or (index_modules if tab.kklxdm == '10' or len(tabs) == 1 else [])
            self._tabs = {(tab.kklxdm, tab.xkkz_id): tab for tab in tabs}
            return dict(hidden_inputs=self.discovered_hidden_inputs.copy(), tabs=tabs,
                        error='；'.join(warnings) or (None if tabs else '未发现开放的选课类别'),
                        response_kind=ResponseKind.SUCCESS)

    def search_courses(self, kklxdm, xkkz_id, keyword='', kcgs_list=None, page=1, page_size=30):
        with self._lock:
            tab = self._tabs.get((kklxdm, xkkz_id)) or CourseTab(kklxdm, xkkz_id, kklxdm)
            data = [(key, value) for key, value in self._form(tab)
                    if not key.startswith(('filter_list', 'kcgs_list'))]
            data += [('queryModel.currentPage', page), ('queryModel.showCount', page_size)]
            if keyword:
                data.append(('filter_list[0]', keyword))
            data.extend((f'kcgs_list[{index}]', code) for index, code in enumerate(kcgs_list or []))
            kind, text, message = self._request('POST', SELECTION_PART_DISPLAY_URL, data=data)
            if kind != ResponseKind.SUCCESS:
                return kind, [], message
            try:
                rows = parse_json_rows(text)
            except ValueError:
                return ResponseKind.MAINTENANCE_OR_TRANSIENT, [], '无法识别课程列表'
            courses = []
            for row in rows:
                course_id = _text(row, 'kch_id', 'kch')
                if not course_id:
                    continue
                values = _catalog_fields(row)
                capacity, selected = values['capacity'], values['selected']
                module = _text(row, 'kcgs_code', 'kcgsdm', 'kcgs')
                label = _text(row, 'kcgs_label', 'kcgsmc')
                if module and not label:
                    for option in tab.kcgs_options:
                        if module in (option['code'], option['label']):
                            module, label = option['code'], option['label']
                            break
                courses.append(CourseItem(course_id, _text(row, 'kcmc'), kklxdm=kklxdm, xkkz_id=xkkz_id,
                                          kcgs_code=module, kcgs_label=label,
                                          available=None if capacity is None or selected is None else selected < capacity,
                                          **values))
            return kind, courses, message

    def query_teaching_classes(self, course_id, tab_context=None, fallback_query_payload=''):
        with self._lock:
            data = [(key, value) for key, value in self._form(tab_context, fallback_query_payload)
                    if key != 'kch_id' and not key.startswith('filter_list')]
            data.extend([('kch_id', course_id), ('filter_list[0]', course_id)])
            kind, text, message = self._request('POST', URL_GET_JXB_ID, data=data)
            if kind != ResponseKind.SUCCESS:
                return kind, [], message
            return kind, [TeachingClass(_text(row, 'jxb_id') or token, token, course_id,
                                       jxbmc=_text(row, 'jxbmc'), place=_text(row, 'jxdd', 'cdmc', 'place'),
                                       **_catalog_fields(row)) for row in extract_jxb_list(text)
                          if (token := _text(row, 'do_jxb_id'))], message

    def _selection_form(self, tab_context, fallback_payload, defaults, *, jxb_id, kch_id, extra=None):
        merged = dict(defaults)
        for key, value in self._form(tab_context, fallback_payload):
            merged[key] = value
        if extra:
            for key, value in extra.items():
                if value is not None:
                    merged[key] = value
        merged['jxb_ids'] = jxb_id
        merged['kch_id'] = kch_id
        return merged

    def precheck_select(self, target, jxb_id, kch_id, kcmc, tab_context=None, fallback_payload=''):
        with self._lock:
            defaults = {'xkxnm': '', 'xkxqm': '', 'bj': '7', 'njdm_id': '', 'zyh_id': '',
                        'kklxdm': tab_context.kklxdm if tab_context else '10'}
            data = self._selection_form(tab_context, fallback_payload, defaults, jxb_id=jxb_id, kch_id=kch_id)
            kind, flag, _, message = self._request_full('POST', URL_PRECHECK, data=data, selection=True)
            return kind, flag, message

    def save_select(self, target, jxb_id, kch_id, kcmc, tab_context=None, fallback_payload=''):
        with self._lock:
            defaults = {'rwlx': '2', 'rlkz': '0', 'cdrlkz': '0', 'rlzlkz': '1', 'sxbj': '1',
                        'xxkbj': '0', 'qz': '0', 'cxbj': '0', 'xkkz_id': tab_context.xkkz_id if tab_context else '',
                        'njdm_id': '', 'zyh_id': '', 'kklxdm': tab_context.kklxdm if tab_context else '10',
                        'xklc': tab_context.xklc if tab_context else '', 'xkxnm': '', 'xkxqm': '', 'jcxx_id': ''}
            extra = {'kcmc': kcmc} if kcmc else None
            data = self._selection_form(tab_context, fallback_payload, defaults, jxb_id=jxb_id, kch_id=kch_id, extra=extra)
            kind, flag, _, message = self._request_full('POST', URL_SAVE, data=data, selection=True)
            return kind, flag, message
