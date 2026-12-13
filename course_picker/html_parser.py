"""Parse the portal's HTML, form data, and response envelopes."""

import json
import re
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlsplit

from .models import CourseTab, ResponseKind


class _Node:
    def __init__(self, tag, attrs=(), parent=None):
        self.tag = tag
        self.attrs = {key: value or '' for key, value in attrs}
        self.parent = parent
        self.children = []

    def text(self):
        return ''.join(child if isinstance(child, str) else child.text() for child in self.children).strip()

    def ancestors(self):
        node = self.parent
        while node is not None:
            yield node
            node = node.parent


class _Document(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.current = _Node('')
        self.nodes = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == 'option' and self.current.tag == 'option':
            self.handle_endtag('option')
        node = _Node(tag, attrs, self.current)
        self.current.children.append(node)
        self.nodes.append(node)
        if tag not in {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}:
            self.current = node

    def handle_endtag(self, tag):
        for node in (self.current, *self.current.ancestors()):
            if node.tag == tag:
                self.current = node.parent
                return

    def handle_data(self, data):
        self.current.children.append(data)


def parse_hidden_inputs(html):
    result = {}
    for node in _Document(html).nodes:
        attrs = node.attrs
        if node.tag == 'input' and attrs.get('type', '').lower() == 'hidden':
            key = attrs.get('name') or attrs.get('id')
            if key:
                result[key] = attrs.get('value', '')
    return result


def parse_course_tabs(html):
    tabs = {}
    for node in _Document(html).nodes:
        attrs = node.attrs
        codes = (attrs.get('data-kklxdm'), attrs.get('data-xkkz-id') or attrs.get('data-xkkz_id'))
        call = re.search(r'\bqueryCourse\s*\(\s*this\s*,([^)]*)\)', attrs.get('onclick', ''))
        arguments = []
        if call:
            arguments = re.findall(r'''['"]([^'"]*)['"]|(?<=,)\s*(\d+)\s*(?=,|$)''', ',' + call[1])
            arguments = [number or quoted for quoted, number in arguments]
            if len(arguments) >= 2:
                codes = tuple(arguments[:2])
        if all(codes):
            options = dict(zip(('rwlx', 'rlkz', 'cdrlkz', 'rlzlkz', 'xklc'), arguments[2:]))
            for key in ('rwlx', 'rlkz', 'cdrlkz', 'rlzlkz', 'xklc'):
                if f'data-{key}' in attrs:
                    options[key] = attrs[f'data-{key}']
            tabs.setdefault(codes, CourseTab(*codes, node.text() or attrs.get('title') or codes[0], **options))
    if not tabs:
        hidden = parse_hidden_inputs(html)
        first = hidden.get('firstKklxdm'), hidden.get('firstXkkzId')
        if all(first):
            return [CourseTab(*first, '当前选课类别', **{key: hidden[key] for key in
                    ('rwlx', 'rlkz', 'cdrlkz', 'rlzlkz', 'xklc') if key in hidden})]
    return list(tabs.values())


def parse_kcgs_modules(html):
    nodes = _Document(html).nodes
    labels = {node.attrs['for']: node.text() for node in nodes if node.tag == 'label' and 'for' in node.attrs}
    result = {}
    for node in nodes:
        attrs = node.attrs
        parents = list(node.ancestors())
        code = label = ''
        if node.tag == 'option' and any(parent.tag == 'select' and 'kcgs_list' in
                                        (parent.attrs.get('name'), parent.attrs.get('id')) for parent in parents):
            code, label = attrs.get('value', ''), node.text()
        elif node.tag == 'input' and attrs.get('type', '').lower() == 'checkbox' and re.fullmatch(
                r'kcgs_list(?:\[\d*\])?', attrs.get('name', '')):
            code = attrs.get('value', '')
            label = labels.get(attrs.get('id')) or next((parent.text() for parent in parents if parent.tag == 'label'), '')
        elif node.tag == 'a' and any('kcgs' in ' '.join(item.attrs.values()).lower() for item in (node, *parents)):
            code = attrs.get('data-value', '')
            if not code:
                match = re.search(r'''kcgs\w*\s*\([^)]*?['"]([^'"]+)['"]''', attrs.get('onclick', ''), re.I)
                code = match[1] if match else ''
            label = node.text()
        if code:
            result.setdefault(code, label or attrs.get('title') or code)
    return [{'code': code, 'label': label} for code, label in result.items()]


def parse_payload_form_multi(payload_text):
    return parse_qsl(payload_text.strip(), keep_blank_values=True)


def parse_payload_form(payload_text):
    return dict(parse_payload_form_multi(payload_text))


def parse_json_rows(text):
    value = json.loads(text)
    if isinstance(value, dict):
        for key in ('tmpList', 'items', 'rows', 'data'):
            if isinstance(value.get(key), list):
                return [row for row in value[key] if isinstance(row, dict)]
        if 'do_jxb_id' in value or 'kch_id' in value:
            return [value]
    if isinstance(value, list):
        return [row for row in value if isinstance(row, dict)]
    raise ValueError('未知的数据列表格式')


def extract_jxb_list(response_text):
    try:
        return parse_json_rows(response_text)
    except ValueError:
        return [{'do_jxb_id': token} for token in re.findall(r'"do_jxb_id"\s*:\s*"([^"]*)"', response_text)]


def parse_flag_and_message(text):
    try:
        value = json.loads(text)
    except ValueError:
        flag = re.search(r'''\bflag['"]?\s*[:=]\s*['"]?(-?\d+)''', text)
        msg = re.search(r'''\b(?:msg|message|tsxx)['"]?\s*[:=]\s*(['"])(.*?)\1''', text, re.S)
        return (flag[1] if flag else None), (msg[2] if msg else '')
    if not isinstance(value, dict):
        return None, ''
    flag = value.get('flag')
    return (None if flag is None else str(flag)), str(value.get('msg') or value.get('message') or value.get('tsxx') or '')


_SELECTION_HIDDEN_MARKERS = frozenset({
    'xkxnm', 'xkxqm', 'firstKklxdm', 'firstXkkzId', 'xkkz_id', 'njdm_id', 'zyh_id', 'xklc', 'kklxdm',
})


def _strip_non_content_html(text):
    stripped = re.sub(r'<script\b[^>]*>.*?</script>|<style\b[^>]*>.*?</style>|<!--.*?-->', ' ', text, flags=re.I | re.S)
    return stripped


def _visible_html_text(markup):
    return re.sub(r'<[^>]+>', ' ', markup)


def _has_selection_page_markers(text):
    if parse_course_tabs(text) or parse_kcgs_modules(text):
        return True
    hidden = parse_hidden_inputs(text)
    return any(key in hidden for key in _SELECTION_HIDDEN_MARKERS)


def classify_http_response(status_code, text, location_header='', final_url=''):
    html = bool(re.match(r'\s*(?:<!doctype\s+html|<html\b|<head\b|<body\b|<form\b)', text, re.I)
                or '<html' in text[:500].lower())
    if status_code in (301, 302, 303, 307, 308) and re.search(r'jaccount|login|auth|cas', location_header, re.I):
        return ResponseKind.SESSION_EXPIRED, None, f'HTTP {status_code} 重定向至登录页'
    parsed_final = urlsplit(final_url)
    if (status_code in (401, 403)
            or parsed_final.hostname == 'jaccount.sjtu.edu.cn'
            or re.search(r'(?:^|/)(?:jaccountlogin|login(?:_slogin)?(?:\.html)?)(?:$|/)', parsed_final.path, re.I)):
        return ResponseKind.SESSION_EXPIRED, None, '会话已失效或被重定向至登录页'
    markup = _strip_non_content_html(text)
    if re.search(r'input-login-user|input-login-captcha', markup, re.I):
        return ResponseKind.SESSION_EXPIRED, None, '会话已失效或被重定向至登录页'
    if html:
        if re.search(r'\bid\s*=\s*["\']?authJwglxtLoginURL\b', markup, re.I):
            return ResponseKind.SESSION_EXPIRED, None, '会话已失效或被重定向至登录页'
        if not _has_selection_page_markers(text):
            visible = _visible_html_text(markup)
            if (re.search(r'统一身份认证|登录超时|请重新登录', visible, re.I)
                    or re.search(r'<form\b[^>]*\baction\s*=\s*["\'][^"\']*(?:jaccount|/login|\bcas\b)', markup, re.I)):
                return ResponseKind.SESSION_EXPIRED, None, '会话已失效或被重定向至登录页'
    if not 200 <= status_code < 300 or re.search(r'系统维护|维护中|服务暂不可用|502 Bad Gateway|503 Service|504 Gateway', text, re.I):
        return ResponseKind.MAINTENANCE_OR_TRANSIENT, None, f'系统维护或瞬时异常 (HTTP {status_code})'
    flag, message = parse_flag_and_message(text)
    if flag == '1':
        return ResponseKind.SUCCESS, flag, message or '选课成功'
    if re.search(r'教学班信息不存在|非法请求|do_jxb_id|参数错误', message, re.I):
        return ResponseKind.TOKEN_STALE, flag, message
    if flag is not None:
        return ResponseKind.BUSINESS_RETRY, flag, message
    return ResponseKind.MAINTENANCE_OR_TRANSIENT, None, '无法识别的响应格式'
