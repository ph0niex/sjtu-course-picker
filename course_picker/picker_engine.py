"""Thread-safe orchestration for live and mock course picking."""

from collections import deque
from datetime import datetime
from decimal import Decimal
import random
from threading import Event, RLock, Thread, current_thread
from time import monotonic

from .models import AppState, AuthState, CourseTab, EngineState, LogEntry, ResponseKind as Kind


def _full(item):
    return item.capacity is not None and item.selected is not None and item.selected >= item.capacity


def _matches(value, keyword):
    return keyword.strip().casefold() in value.casefold()


class PickerEngine:
    def __init__(self, client, auth_manager, state_store, is_mock=False):
        self.client, self.auth_manager, self.state_store = client, auth_manager, state_store
        self.is_mock = is_mock
        self._lock, self._recovery_lock = RLock(), RLock()
        self._stop_event, self._wake_event, self._closed = Event(), Event(), Event()
        self._stop_event.set()
        self._picker_thread = self._keepalive_thread = None
        self.state = state_store.load()
        self.engine_state = EngineState.IDLE
        self.context = dict(hidden_inputs={}, tabs=[], error=None, response_kind=None)
        self.stats = dict(keepalive_count=0, sso_recovery_count=0, maintenance_retry_count=0)
        self.logs = deque(maxlen=250)
        self.consecutive_maintenance = 0
        self._retry_at = 0.0
        self._class_hints = {}
        self._refresh_targets = set()
        self._apply_timeout()
        if self.auth_manager.get_auth_state() == AuthState.AUTHENTICATED:
            self.complete_manual_reauth_and_resume()

    def _apply_timeout(self):
        if hasattr(self.client, 'timeout'):
            self.client.timeout = self.state.settings.request_timeout_seconds

    def _log(self, level, source, message):
        self.logs.append(LogEntry(datetime.now().astimezone().isoformat(timespec='seconds'), level, source, message))

    def snapshot(self):
        with self._lock:
            return dict(mode='mock' if self.is_mock else 'live', auth_state=self.auth_manager.get_auth_state(),
                        browser_open=self.auth_manager.has_open_browser(),
                        env_config=self.auth_manager.get_env_config_status(),
                        engine_state=self.engine_state, last_error=self.auth_manager.get_last_error() or self.context['error'],
                        stats=self.stats.copy(), context=self.context_snapshot(), state=self.state.to_dict(),
                        logs=[entry.to_dict() for entry in self.logs])

    def context_snapshot(self):
        with self._lock:
            return {**self.context, 'hidden_inputs': self.context['hidden_inputs'].copy(),
                    'tabs': [tab.to_dict() for tab in self.context['tabs']]}

    def clear_logs(self):
        with self._lock:
            self.logs.clear()

    def edit_state(self, edit):
        with self._lock:
            candidate = AppState.from_dict(self.state.to_dict())
            result = edit(candidate)
            self.state_store.save(candidate)
            self.state = candidate
            self._refresh_targets.intersection_update(target.id for target in candidate.targets)
            self._apply_timeout()
            self._wake_event.set()
            return result

    def refresh_context(self, *, _recovering=False):
        with self._lock:
            result = self.client.discover_context()
            if result['response_kind'] == Kind.SUCCESS or result['response_kind'] == Kind.SESSION_EXPIRED:
                self.context = result
            else:
                self.context = {**self.context, 'error': result['error'], 'response_kind': result['response_kind']}
            if not _recovering and self.engine_state != EngineState.RUNNING and result['response_kind'] == Kind.SESSION_EXPIRED:
                self._handle_session_expired('刷新上下文')
            return self.context_snapshot()

    def _tab(self, category, round_id):
        return next((tab for tab in self.context['tabs'] if tab.kklxdm == category and
                     (not round_id or tab.xkkz_id == round_id)), CourseTab(category, round_id, category))

    def search_courses(self, category, round_id='', keyword='', modules=None, page=1, page_size=30):
        with self._lock:
            tab = self._tab(category, round_id)
            result = self.client.search_courses(category, tab.xkkz_id, keyword, modules, page, page_size)
            if self.engine_state != EngineState.RUNNING and result[0] == Kind.SESSION_EXPIRED:
                self._handle_session_expired('课程查询')
            return result

    def query_teaching_classes(self, course_id, category, round_id=''):
        with self._lock:
            result = self.client.query_teaching_classes(course_id, self._tab(category, round_id),
                                                       self.state.fallback_payloads.query_payload)
            if self.engine_state != EngineState.RUNNING and result[0] == Kind.SESSION_EXPIRED:
                self._handle_session_expired('教学班查询')
            elif result[0] == Kind.SUCCESS:
                for item in result[1]:
                    if item.jxb_id:
                        self._class_hints[(course_id, item.do_jxb_id)] = item.jxb_id
            return result

    def _ensure_workers(self):
        prefix = 'mock' if self.is_mock else 'live'
        if self._picker_thread is None:
            self._picker_thread = Thread(target=self._picker_loop, name=f'{prefix}-picker', daemon=True)
            self._picker_thread.start()
        if self._keepalive_thread is None:
            self._keepalive_thread = Thread(target=self._keepalive_loop, name=f'{prefix}-keepalive', daemon=True)
            self._keepalive_thread.start()

    def start(self):
        with self._lock:
            if self._closed.is_set():
                return False, '控制台已关闭'
            if self.auth_manager.get_auth_state() != AuthState.AUTHENTICATED:
                return False, '请先登录'
            if self.engine_state == EngineState.RUNNING:
                return True, '捡课正在运行'
            self.engine_state = EngineState.RUNNING
            self._stop_event.clear()
            self._ensure_workers()
            self._wake_event.set()
            self._log('INFO', '引擎', '开始模拟捡课' if self.is_mock else '开始捡课')
            return True, '已启动演练' if self.is_mock else '已启动捡课'

    def stop(self):
        with self._lock:
            self._stop_event.set()
            self.engine_state = EngineState.STOPPED
            self._wake_event.set()
            self._log('INFO', '引擎', '已停止模拟捡课' if self.is_mock else '已停止捡课')

    def close(self):
        with self._lock:
            self.stop()
            self._closed.set()
            self._wake_event.set()
            self.auth_manager.logout()
        for thread in (self._picker_thread, self._keepalive_thread):
            if thread is not None and thread != current_thread():
                thread.join()

    def logout(self):
        with self._lock:
            self.stop()
            self.auth_manager.logout()
            self._clear_tokens()
            self._class_hints.clear()
            self.context = dict(hidden_inputs={}, tabs=[], error=None, response_kind=None)
            self.consecutive_maintenance, self._retry_at = 0, 0.0

    def _clear_tokens(self):
        self._refresh_targets.clear()
        for target in self.state.targets:
            target.current_do_jxb_id = ''

    def ensure_browser_watch(self):
        with self._lock:
            if not self._closed.is_set():
                self._ensure_workers()

    def sync_browser_auth(self):
        ok, message = self.auth_manager.sync_from_browser(non_blocking=False)
        if ok and not self._closed.is_set():
            self.complete_manual_reauth_and_resume()
            with self._lock:
                self._log('SUCCESS', '登录', message or '已从浏览器同步登录态')
        return ok, message

    def complete_manual_reauth_and_resume(self):
        with self._lock:
            if self._closed.is_set() or self.auth_manager.get_auth_state() != AuthState.AUTHENTICATED:
                return
            self._clear_tokens()
            self.refresh_context()
            self._ensure_workers()
            if self.engine_state == EngineState.NEED_REAUTH and not self._stop_event.is_set():
                self.engine_state = EngineState.RUNNING
                self._log('INFO', '登录', '登录成功，继续执行捡课任务')
            self._wake_event.set()

    def _handle_session_expired(self, source):
        with self._lock, self._recovery_lock:
            if self.auth_manager.get_auth_state() != AuthState.AUTHENTICATED:
                return False
            success, _, message = self.auth_manager.attempt_sso_silent_reauth()
            self._clear_tokens()
            if success:
                self.stats['sso_recovery_count'] += 1
                self._log('SUCCESS', source, message or '会话已自动续期，下一轮自动刷新教学班标识')
                if not self.context['tabs']:
                    self.refresh_context(_recovering=True)
                self._wake_event.set()
                return True
            if self.engine_state == EngineState.RUNNING:
                self.engine_state = EngineState.NEED_REAUTH
            self._log('WARNING', source, message or '会话已失效，自动重新登录未成功')
            return False

    def _midnight_scale(self):
        settings = self.state.settings
        return settings.midnight_multiplier if settings.midnight_slowdown_enabled and datetime.now().hour < 6 else 1.0

    def _after_response(self, kind, source):
        if kind == Kind.MAINTENANCE_OR_TRANSIENT:
            self.consecutive_maintenance += 1
            self.stats['maintenance_retry_count'] += 1
            delay = min(60.0, 2.0 * (2 ** min(self.consecutive_maintenance, 5))) * self._midnight_scale()
            self._retry_at = monotonic() + delay
            self._log('WARNING', source, f'服务暂不可用，{delay:g} 秒后重试')
            return False
        self.consecutive_maintenance, self._retry_at = 0, 0.0
        if kind == Kind.SESSION_EXPIRED:
            self._handle_session_expired(source)
            return False
        return True

    def _keepalive_once(self):
        with self._lock:
            if self.auth_manager.get_auth_state() != AuthState.AUTHENTICATED or monotonic() < self._retry_at:
                return
            kind, _ = self.client.keepalive_ping()
            self.stats['keepalive_count'] += 1
            if self._after_response(kind, '心跳'):
                self.auth_manager.keepalive_browser()
            self._wake_event.set()

    def _keepalive_loop(self):
        last = monotonic()
        last_browser_check = 0.0
        while not self._closed.wait(0.2):
            should_sync_browser = False
            with self._lock:
                if self.auth_manager.get_auth_state() != AuthState.AUTHENTICATED:
                    last = monotonic()
                    now = monotonic()
                    if self.auth_manager.has_open_browser() and now >= last_browser_check + 1.2:
                        last_browser_check = now
                        should_sync_browser = True
                elif monotonic() >= max(last + self.state.settings.keepalive_interval_seconds, self._retry_at):
                    self._keepalive_once()
                    last = monotonic() if not self.consecutive_maintenance else last
            if should_sync_browser and not self._closed.is_set():
                synced, message = self.auth_manager.sync_from_browser(non_blocking=True)
                if synced and not self._closed.is_set():
                    self.complete_manual_reauth_and_resume()
                    with self._lock:
                        self._log('SUCCESS', '登录', message or '已自动同步浏览器登录态')

    def _picker_loop(self):
        while True:
            with self._lock:
                if self._closed.is_set():
                    return
                self._wake_event.clear()
                delay = None
                if not self._stop_event.is_set() and self.engine_state == EngineState.RUNNING:
                    if self.auth_manager.get_auth_state() != AuthState.AUTHENTICATED:
                        self.engine_state = EngineState.NEED_REAUTH
                    else:
                        if monotonic() >= self._retry_at:
                            try:
                                self._run_cycle()
                            except Exception:
                                self.engine_state = EngineState.PAUSED
                                self._log('ERROR', '引擎', '捡课暂停：执行本轮或保存状态时发生异常')
                        settings = self.state.settings
                        delay = (max(0.0, self._retry_at - monotonic()) if self.consecutive_maintenance else
                                 random.uniform(settings.sleep_min_seconds, settings.sleep_max_seconds) * self._midnight_scale())
            self._wake_event.wait(delay)

    def _cap_reached(self):
        state, settings = self.state, self.state.settings
        return (state.picked_count >= settings.max_total_picks or
                0 < settings.max_total_credits <= state.picked_credits)

    def _fits(self, course_id, credits):
        cap = self.state.settings.max_total_credits
        return (not self._cap_reached() and course_id not in self.state.picked_course_ids
                and (not cap or Decimal(str(self.state.picked_credits)) + Decimal(str(credits)) <= Decimal(str(cap))))

    def _completed(self):
        self._stop_event.set()
        self.engine_state = EngineState.COMPLETED
        self._log('SUCCESS', '引擎', '已达上限，或没有剩余启用的任务')

    def _record(self, course_id, credits, *, target=None, rule=None):
        state = self.state
        if target:
            target.picked = True
        if rule:
            rule.picked_count += 1
            if rule.picked_count >= rule.max_picks:
                rule.enabled = False
        state.picked_count += 1
        state.picked_credits = float(Decimal(str(state.picked_credits)) + Decimal(str(credits)))
        state.picked_course_ids.append(course_id)
        self.state_store.save(state)
        self._log('SUCCESS', '引擎', f'{course_id} {"模拟选课成功" if self.is_mock else "选课成功"}')

    def _select(self, course_id, name, token, tab, *, target=None):
        source = '模拟选课' if self.is_mock else '选课提交'
        for operation, payload in ((self.client.precheck_select, self.state.fallback_payloads.request1_payload),
                                   (self.client.save_select, self.state.fallback_payloads.request2_payload)):
            kind, _, message = operation(target, token, course_id, name, tab, payload)
            if not self._after_response(kind, source) or kind != Kind.SUCCESS:
                return kind, message
        return kind, message

    @staticmethod
    def _interrupts_cycle(kind):
        return kind in (Kind.MAINTENANCE_OR_TRANSIENT, Kind.SESSION_EXPIRED)

    def _try_target(self, target):
        tab = self._tab(target.kklxdm, target.xkkz_id)
        interval = self.state.settings.refresh_jxb_every_n_attempts
        if (not target.current_do_jxb_id or target.id in self._refresh_targets
                or (interval and target.attempts % interval == 0)):
            kind, classes, message = self.query_teaching_classes(target.kch_id, tab.kklxdm, tab.xkkz_id)
            target.last_message = message or '正在查询教学班'
            self._after_response(kind, '教学班查询')
            if kind != Kind.SUCCESS:
                return kind
            self._refresh_targets.discard(target.id)
            stable_id = self._class_hints.get((target.kch_id, target.preferred_do_jxb_id))
            preferred = next((item for item in classes if item.do_jxb_id == target.preferred_do_jxb_id
                              or item.jxb_id == stable_id), None)
            eligible = [item for item in classes if _matches(item.teacher, target.teacher_hint)
                        and _matches(item.time_text, target.time_hint)]
            chosen = preferred or next((item for item in eligible if not _full(item)), None) or next(iter(eligible), None)
            if chosen is None:
                target.current_do_jxb_id = ''
                target.last_message = '未找到符合条件的教学班'
                return Kind.BUSINESS_RETRY
            target.current_do_jxb_id = chosen.do_jxb_id
            if chosen.credits:
                target.credits = chosen.credits
        if not self._fits(target.kch_id, target.credits):
            target.last_message = '加入该课会超过学分上限'
            return Kind.BUSINESS_RETRY
        target.attempts += 1
        kind, target.last_message = self._select(target.kch_id, target.kcmc, target.current_do_jxb_id, tab, target=target)
        if kind == Kind.TOKEN_STALE:
            target.current_do_jxb_id = ''
        elif kind == Kind.BUSINESS_RETRY and not target.preferred_do_jxb_id:
            self._refresh_targets.add(target.id)
        elif kind == Kind.SUCCESS:
            self._record(target.kch_id, target.credits, target=target)
        return kind

    @staticmethod
    def _rule_matches(course, rule):
        text = ' '.join((course.kcmc, course.kch_id, course.teacher, course.time_text))
        return ((not rule.kcgs_list or not course.kcgs_code or course.kcgs_code in rule.kcgs_list)
                and (not rule.include_keywords or any(_matches(text, word) for word in rule.include_keywords))
                and not any(_matches(text, word) for word in rule.exclude_keywords)
                and (not course.teacher or _matches(course.teacher, rule.teacher_keyword))
                and (not course.time_text or _matches(course.time_text, rule.time_keyword)))

    def _try_rule(self, rule):
        tab = self._tab(rule.kklxdm, rule.xkkz_id)
        only_open = rule.availability_policy == 'only_when_available'
        seen = set()
        for keyword in dict.fromkeys(rule.include_keywords or ['']):
            page = 1
            while rule.enabled and not self._cap_reached():
                kind, courses, message = self.search_courses(tab.kklxdm, tab.xkkz_id, keyword, rule.kcgs_list, page)
                rule.last_message = message or '等待符合规则的课程'
                self._after_response(kind, '批量查询')
                if kind != Kind.SUCCESS:
                    return kind
                fresh = [course for course in courses if course.kch_id not in seen]
                for course in fresh:
                    seen.add(course.kch_id)
                    if not rule.enabled or self._cap_reached():
                        return Kind.SUCCESS
                    if not self._fits(course.kch_id, course.credits) or not self._rule_matches(course, rule):
                        continue
                    if only_open and (course.available is False or _full(course)):
                        continue
                    kind, classes, message = self.query_teaching_classes(course.kch_id, tab.kklxdm, tab.xkkz_id)
                    self._after_response(kind, '教学班查询')
                    if self._interrupts_cycle(kind):
                        return kind
                    if kind != Kind.SUCCESS:
                        continue
                    for item in classes:
                        credits = item.credits or course.credits
                        if ((only_open and _full(item)) or not _matches(item.teacher, rule.teacher_keyword)
                                or not _matches(item.time_text, rule.time_keyword) or not self._fits(course.kch_id, credits)):
                            continue
                        kind, rule.last_message = self._select(course.kch_id, course.kcmc, item.do_jxb_id, tab)
                        if self._interrupts_cycle(kind):
                            return kind
                        if kind == Kind.SUCCESS:
                            self._record(course.kch_id, credits, rule=rule)
                            break
                if len(courses) < 30 or not fresh:
                    break
                page += 1
        return Kind.SUCCESS

    def _run_cycle(self):
        for target in self.state.targets:
            if self._cap_reached():
                break
            if target.enabled and not target.picked and target.kch_id not in self.state.picked_course_ids:
                if self._interrupts_cycle(self._try_target(target)):
                    return
        for rule in self.state.rules:
            if self._cap_reached():
                break
            if rule.enabled and rule.picked_count < rule.max_picks:
                if self._interrupts_cycle(self._try_rule(rule)):
                    return
        if self._cap_reached() or not (
                any(item.enabled and not item.picked and item.kch_id not in self.state.picked_course_ids for item in self.state.targets)
                or any(item.enabled and item.picked_count < item.max_picks for item in self.state.rules)):
            self._completed()

    def trigger_mock(self, action, *, course_id='BIO1005', count=2):
        with self._lock:
            if not self.is_mock:
                raise ValueError('真实模式不支持模拟事件')
            if action == 'seat_open':
                self.client.simulate_seat_open(course_id)
            elif action == 'maintenance' and type(count) is int and 1 <= count <= 100:
                self.client.simulate_maintenance(count)
            elif action in ('session_expired', 'force_reauth'):
                self.client.simulate_session_expired(sso_recoverable=action == 'session_expired')
                if self.engine_state != EngineState.RUNNING:
                    self._keepalive_once()
            else:
                raise ValueError('无效的模拟事件或次数')
            self._log('INFO', '演练', '已触发模拟事件')
            self._wake_event.set()
