"""Local HTTP console with a same-origin JSON API."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
import json
from pathlib import Path
import re
from threading import Event
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from .config import clean_fallback
from .models import AuthState, CategoryRule, ExactTarget, FallbackPayloads, PickerSettings, ResponseKind

INDEX = Path(__file__).with_name('static') / 'index.html'


class _APIError(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def setup(self):
        self.request.settimeout(15)
        super().setup()

    def _send(self, status, data, mime='application/json; charset=utf-8'):
        if isinstance(data, dict):
            data = json.dumps(data, ensure_ascii=False, allow_nan=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self'; connect-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(data)

    def _protect(self):
        authority = self.headers.get('Host', '')
        if authority.lower() not in self.server.allowed_hosts:
            raise _APIError(403, '仅允许本机访问')
        origin = self.headers.get('Origin')
        if origin and origin.lower() != f'http://{authority.lower()}':
            raise _APIError(403, '不允许跨站请求')
        if self.headers.get('Sec-Fetch-Site') in ('cross-site', 'same-site'):
            raise _APIError(403, '不允许跨站请求')

    def _json(self):
        if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) > 1:
            raise _APIError(400, '无效的请求长度')
        size = int(self.headers.get('Content-Length', '0'))
        if not 0 <= size <= 131072:
            raise _APIError(400, '请求内容过大或长度无效')
        if size and self.headers.get_content_type() != 'application/json':
            raise _APIError(400, '请求必须使用 JSON')
        data = json.loads(self.rfile.read(size)) if size else {}
        if not isinstance(data, dict):
            raise _APIError(400, '需要 JSON 对象')
        return data

    def _handle(self):
        try:
            self._protect()
            url = urlsplit(self.path)
            payload = self._json() if self.command in ('POST', 'PUT') else {}
            status, result, *mime = self._route(url.path, parse_qs(url.query, max_num_fields=100), payload)
            self._send(status, result, *mime)
        except _APIError as error:
            self._send(error.status, {'error': error.message})
        except (ValueError, TypeError, OverflowError):
            self._send(400, {'error': '请求字段缺失、格式错误或超出范围'})
        except NotImplementedError:
            self._send(409, {'error': '当前模式不支持该操作'})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception:
            self._send(500, {'error': '本地服务无法完成请求'})

    do_GET = do_POST = do_PUT = do_DELETE = _handle

    def _route(self, path, query, body):
        engine = self.server.engine
        auth = engine.auth_manager
        method = self.command
        route = method, path
        if route == ('GET', '/'):
            return 200, INDEX.read_bytes(), 'text/html; charset=utf-8'
        if route == ('GET', '/api/status'):
            return 200, engine.snapshot()
        if route == ('POST', '/api/auth/login-start'):
            username, password = body.get('username', ''), body.get('password', '')
            use_env = bool(body.get('use_env', False))
            if not isinstance(username, str) or not isinstance(password, str):
                raise _APIError(400, '请输入账号和密码')
            if use_env or (not username.strip() and not password):
                if not auth.get_env_config_status().get('credentials_configured'):
                    raise _APIError(400, '请输入账号和密码，或在 .env 中配置 SJTU_USERNAME 和 SJTU_PASSWORD')
                state, _, message = auth.start_env_login()
            elif not username.strip() or not password:
                raise _APIError(400, '请输入账号和密码')
            else:
                state, _, message = auth.start_credential_login(username, password)
            if state != AuthState.ERROR:
                engine.complete_manual_reauth_and_resume()
            elif auth.has_open_browser():
                engine.ensure_browser_watch()
            return self._auth_result(auth.get_auth_state() == AuthState.AUTHENTICATED, auth, message)
        if route == ('POST', '/api/auth/sync-browser'):
            ok, message = engine.sync_browser_auth()
            return self._auth_result(ok, auth, message)
        if route == ('POST', '/api/auth/logout'):
            engine.logout()
            return 200, {'ok': True, 'auth_state': AuthState.LOGGED_OUT}
        if route == ('POST', '/api/context/refresh'):
            self._require_auth(auth)
            result = engine.refresh_context()
            return (200 if result['response_kind'] == ResponseKind.SUCCESS else 409), result
        if route in (('GET', '/api/courses/search'), ('GET', '/api/courses/classes')):
            self._require_auth(auth)
            category, round_id = self._first(query, 'kklxdm', '10'), self._first(query, 'xkkz_id')
            if path.endswith('/classes'):
                course_id = self._first(query, 'kch_id').strip()
                if not course_id:
                    raise _APIError(400, '缺少课程代码')
                kind, items, message = engine.query_teaching_classes(course_id, category, round_id)
                key = 'classes'
            else:
                page = int(self._first(query, 'page', '1'))
                size = int(self._first(query, 'page_size', '30'))
                if not 1 <= page <= 1000 or not 1 <= size <= 100:
                    raise _APIError(400, '分页参数超出范围')
                modules = [code for value in query.get('kcgs', []) for code in value.split(',') if code]
                kind, items, message = engine.search_courses(category, round_id, self._first(query, 'keyword'), modules, page, size)
                key = 'courses'
            return (200 if kind == ResponseKind.SUCCESS else 409), dict(response_kind=kind, **{key: [item.to_dict() for item in items]}, message=message)
        if path in ('/api/targets', '/api/rules') and method == 'POST':
            key, model = ('targets', ExactTarget) if path.endswith('targets') else ('rules', CategoryRule)
            forbidden = ('id', 'picked', 'attempts', 'last_message', 'current_do_jxb_id', 'picked_count')
            item = model.from_dict(dict({name: value for name, value in body.items() if name not in forbidden}, id=uuid4().hex))
            engine.edit_state(lambda state: getattr(state, key).append(item))
            return 201, {key.removesuffix('s'): item.to_dict()}
        match = re.fullmatch(r'/api/(targets|rules)/([a-zA-Z0-9_-]+)(/toggle)?', path)
        if match:
            key, identifier, toggle = match.groups()
            if (toggle and method == 'POST') or (not toggle and (method == 'DELETE' or (method == 'PUT' and key == 'rules'))):
                def mutate(state):
                    items = getattr(state, key)
                    for index, item in enumerate(items):
                        if item.id != identifier:
                            continue
                        if toggle:
                            item.enabled = not item.enabled
                        elif method == 'DELETE':
                            items.pop(index)
                        else:
                            overrides = {name: value for name, value in body.items() if name not in ('id', 'picked_count', 'last_message')}
                            item = items[index] = CategoryRule.from_dict({**item.to_dict(), **overrides})
                        if key == 'rules' and item.picked_count >= item.max_picks:
                            item.enabled = False
                        return {'ok': True, key.removesuffix('s'): item.to_dict()}
                    raise _APIError(404, '未找到该任务')
                return 200, engine.edit_state(mutate)
        if route == ('PUT', '/api/settings'):
            def update(state):
                state.settings = PickerSettings.from_dict({**state.settings.to_dict(), **body})
                return {'settings': state.settings.to_dict()}
            return 200, engine.edit_state(update)
        if route == ('PUT', '/api/fallback-payloads'):
            def update(state):
                state.fallback_payloads = clean_fallback(FallbackPayloads.from_dict({**state.fallback_payloads.to_dict(), **body}))
                return {'fallback_payloads': state.fallback_payloads.to_dict()}
            return 200, engine.edit_state(update)
        if route == ('POST', '/api/engine/start'):
            success, message = engine.start()
            if not success:
                raise _APIError(409, message)
            return 200, {'ok': True, 'message': message}
        if route == ('POST', '/api/engine/stop'):
            engine.stop()
            return 200, {'ok': True}
        if route == ('POST', '/api/logs/clear'):
            engine.clear_logs()
            return 200, {'ok': True}
        if route == ('POST', '/api/mock/trigger') and engine.is_mock:
            engine.trigger_mock(body.get('action', body.get('event', body.get('type'))),
                                course_id=body.get('course_id', 'BIO1005'), count=body.get('count', 2))
            return 200, {'ok': True}
        raise _APIError(404, '未找到该接口')

    @staticmethod
    def _auth_result(success, auth, message):
        return (200 if success else 409), dict(ok=success, auth_state=auth.get_auth_state(), message=message)

    @staticmethod
    def _first(query, key, default=''):
        return query.get(key, [default])[0]

    @staticmethod
    def _require_auth(auth):
        if auth.get_auth_state() != AuthState.AUTHENTICATED:
            raise _APIError(409, '请先登录')


class CoursePickerWebServer:
    def __init__(self, engine, host='127.0.0.1', port=8765):
        if host.lower() == 'localhost':
            host = '127.0.0.1'
        address = ip_address(host)
        if address.version != 4 or not address.is_loopback:
            raise ValueError('控制台仅支持本机 IPv4 回环地址（如 127.0.0.1）')
        self.engine = engine
        self._http = ThreadingHTTPServer((host, port), _Handler)
        self._http.engine = engine
        self._http.allowed_hosts = {f'{name}:{self.server_port}' if self.server_port != 80 else name
                                    for name in (host, 'localhost', '127.0.0.1')}
        self._serving = Event()

    @property
    def server_port(self):
        return self._http.server_port

    def serve_forever(self):
        self._serving.set()
        try:
            self._http.serve_forever(poll_interval=0.1)
        finally:
            self._serving.clear()

    def shutdown(self):
        if self._serving.is_set():
            self._http.shutdown()
        self.server_close()

    def server_close(self):
        self._http.server_close()
        self.engine.close()
