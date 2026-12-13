import json
from pathlib import Path
import tempfile
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from course_picker.config import StateStore
from course_picker.mock_sjtu import MockAuthManager, MockSJTUClient
from course_picker.models import (AppState, AuthState, CategoryRule, EngineState, ExactTarget,
                                  FallbackPayloads, PickerSettings)
from course_picker.picker_engine import PickerEngine


def wait_for(condition, timeout=2):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        result = condition()
        if result:
            return result
        sleep(0.005)
    raise AssertionError('等待引擎状态超时')


class EngineTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.store = StateStore(Path(workspace.name) / 'state.json')
        self.client = MockSJTUClient()
        self.auth = MockAuthManager(self.client)
        self.engine = PickerEngine(self.client, self.auth, self.store, is_mock=True)
        self.addCleanup(self.engine.close)
        self.change_settings()
        self.auth.start_credential_login('mock-user', 'mock-pass')
        self.engine.complete_manual_reauth_and_resume()

    def change_settings(self, **overrides):
        settings = dict(sleep_min_seconds=0.01, sleep_max_seconds=0.01, midnight_slowdown_enabled=False,
                        max_total_picks=5, max_total_credits=15)
        settings.update(overrides)
        self.engine.edit_state(lambda state: setattr(state, 'settings', PickerSettings(**settings)))

    def add_target(self, course='BIO1005', **overrides):
        self.engine.edit_state(lambda state: state.targets.append(ExactTarget(course.lower(), course, **overrides)))

    def add_rule(self, **overrides):
        self.engine.edit_state(lambda state: state.rules.append(CategoryRule('rule', '模拟规则', **overrides)))

    def state(self):
        return self.engine.snapshot()['state']

    def test_exact_target_runs_and_persists(self):
        self.add_target(teacher_hint='王老师')
        self.assertTrue(self.engine.start()[0])
        wait_for(lambda: self.state()['targets'][0]['attempts'])
        self.assertFalse(self.state()['targets'][0]['picked'])
        self.engine.trigger_mock('seat_open')
        wait_for(lambda: self.engine.snapshot()['engine_state'] == EngineState.COMPLETED)
        self.assertEqual(self.state()['picked_credits'], 2)
        self.assertEqual(self.store.load().picked_course_ids, ['BIO1005'])

    def test_filters_and_only_available(self):
        self.add_rule(kcgs_list=['24'], include_keywords=['不匹配', 'bio1005', '探索'],
                      exclude_keywords=['宇宙'], teacher_keyword='王', time_keyword='周三')
        with patch.object(self.client, 'precheck_select', wraps=self.client.precheck_select) as precheck:
            self.engine.start()
            # Wait for the request, not for an arbitrary polling interval.
            wait_for(lambda: self.state()['rules'][0]['last_message'])
            self.assertEqual(precheck.call_count, 0)
            self.engine.trigger_mock('seat_open')
            self.engine.trigger_mock('seat_open', course_id='PHYS1002')
            wait_for(lambda: self.state()['picked_count'] == 1)
            self.assertEqual(precheck.call_count, 1)
        result = self.state()
        self.assertEqual(result['picked_course_ids'], ['BIO1005'])
        self.assertFalse(result['rules'][0]['enabled'])
        self.assertEqual(self.store.load().rules[0].picked_count, 1)

    def test_rule_filter_dimensions_independently(self):
        _, rows, _ = self.client.search_courses('10', '', 'BIO1005')
        course = rows[0]
        for overrides in ({'kcgs_list': ['23']}, {'include_keywords': ['没有']}, {'exclude_keywords': ['BIO']},
                          {'teacher_keyword': '李'}, {'time_keyword': '周一'}):
            with self.subTest(overrides=overrides):
                self.assertFalse(self.engine._rule_matches(course, CategoryRule('x', '规则', **overrides)))

    def test_always_try_even_when_full(self):
        self.add_rule(include_keywords=['BIO1005'], availability_policy='always_try')
        self.engine.start()
        wait_for(lambda: '暂无名额' in self.state()['rules'][0]['last_message'])
        self.assertEqual(self.state()['picked_count'], 0)

    def test_count_cap(self):
        self.change_settings(max_total_picks=1)
        self.add_target('ENG1202')
        self.add_rule(max_picks=4)
        self.engine.start()
        wait_for(lambda: self.engine.snapshot()['engine_state'] == EngineState.COMPLETED)
        self.assertEqual(self.state()['picked_course_ids'], ['ENG1202'])

    def test_credit_cap_skips_courses_that_would_exceed(self):
        self.change_settings(max_total_credits=2)
        self.add_target('ENG1202')
        self.add_rule(max_picks=4)
        self.engine.start()
        wait_for(lambda: self.engine.snapshot()['engine_state'] == EngineState.COMPLETED)
        self.assertEqual(self.state()['picked_course_ids'], ['PHIL1101'])
        self.assertEqual(self.state()['picked_credits'], 2)

    def test_silent_sso_rotates_and_refreshes_preferred_class(self):
        _, classes, _ = self.engine.query_teaching_classes('BIO1005', '10')
        old = classes[0].do_jxb_id
        self.add_target(preferred_do_jxb_id=old)
        self.engine.start()
        wait_for(lambda: self.state()['targets'][0]['current_do_jxb_id'] == old)
        epoch = self.client.session_epoch
        self.engine.trigger_mock('session_expired')
        fresh = wait_for(lambda: (token := self.state()['targets'][0]['current_do_jxb_id']) and token != old and token)
        self.assertEqual(self.client.session_epoch, epoch + 1)
        self.assertTrue(fresh.endswith(classes[0].jxb_id))
        self.assertEqual(self.engine.snapshot()['stats']['sso_recovery_count'], 1)
        self.engine.trigger_mock('seat_open')
        wait_for(lambda: self.state()['picked_count'] == 1)

    def test_maintenance_backoff_delays_then_recovers(self):
        # Use a controllable clock for the shared backoff deadline.
        now = [100.0]
        with patch('course_picker.picker_engine.monotonic', side_effect=lambda: now[0]):
            self.add_target('PHIL1101')
            self.engine.trigger_mock('maintenance', count=2)
            self.engine.start()
            wait_for(lambda: self.engine.snapshot()['stats']['maintenance_retry_count'] == 1)
            self.assertEqual(self.engine._retry_at, 104.0)
            with self.engine._lock:
                now[0] = 103.0
                self.engine._keepalive_once()
                self.assertEqual(self.engine.snapshot()['stats']['maintenance_retry_count'], 1)
                now[0] = 104.0
                self.engine._wake_event.set()
            wait_for(lambda: self.engine.snapshot()['stats']['maintenance_retry_count'] == 2)
            self.assertEqual(self.engine._retry_at, 112.0)
            with self.engine._lock:
                now[0] = 112.0
                self.engine._wake_event.set()
            wait_for(lambda: self.state()['picked_count'] == 1)
            self.assertEqual(self.engine.consecutive_maintenance, 0)

    def test_forced_reauth_auto_relogin_then_resumes(self):
        self.add_target()
        self.engine.start()
        wait_for(lambda: self.state()['targets'][0]['attempts'])
        self.engine.trigger_mock('force_reauth')
        # 后端自动重新登录：无需人工提交验证码，直接恢复会话并继续捡课
        wait_for(lambda: self.engine.snapshot()['stats']['sso_recovery_count'] == 1)
        self.assertEqual(self.auth.get_auth_state(), AuthState.AUTHENTICATED)
        self.assertEqual(self.engine.snapshot()['engine_state'], EngineState.RUNNING)
        self.engine.trigger_mock('seat_open')
        wait_for(lambda: self.state()['picked_count'] == 1)

    def test_keepalive_can_recover_while_not_picking(self):
        self.change_settings(keepalive_interval_seconds=0.01)
        self.client.simulate_session_expired()
        wait_for(lambda: self.engine.snapshot()['stats']['sso_recovery_count'] == 1)
        self.assertGreaterEqual(self.engine.snapshot()['stats']['keepalive_count'], 1)
        self.assertEqual(self.engine.snapshot()['engine_state'], EngineState.IDLE)

    def test_live_mode_runs_and_recovers_via_sso(self):
        live = PickerEngine(self.client, self.auth, self.store, is_mock=False)
        self.addCleanup(live.close)
        live.edit_state(lambda state: state.targets.append(ExactTarget('bio', 'BIO1005', teacher_hint='王老师')))
        live.edit_state(lambda state: setattr(state, 'settings', PickerSettings(
            sleep_min_seconds=0.01, sleep_max_seconds=0.01, midnight_slowdown_enabled=False,
            max_total_picks=5, max_total_credits=15,
        )))
        started, _ = live.start()
        self.assertTrue(started)
        wait_for(lambda: live.snapshot()['state']['targets'][0]['current_do_jxb_id'])
        old = live.snapshot()['state']['targets'][0]['current_do_jxb_id']
        self.client.simulate_session_expired(sso_recoverable=True)
        fresh = wait_for(lambda: (token := live.snapshot()['state']['targets'][0]['current_do_jxb_id']) and token != old and token)
        self.assertNotEqual(fresh, old)
        self.assertEqual(live.snapshot()['stats']['sso_recovery_count'], 1)
        self.client.simulate_seat_open('BIO1005')
        wait_for(lambda: live.snapshot()['engine_state'] == EngineState.COMPLETED)
        self.assertEqual(live.snapshot()['state']['picked_course_ids'], ['BIO1005'])

    def test_browser_watch_syncs_after_initial_error(self):
        class WatchAuth(MockAuthManager):
            def __init__(self, client):
                super().__init__(client)
                self._state = AuthState.ERROR
                self.browser_logged_in = False

            def has_open_browser(self):
                return True

            def sync_from_browser(self, *, non_blocking=False):
                if not self.browser_logged_in:
                    return False, '尚未完成登录'
                self.client.authenticate()
                self._state = AuthState.AUTHENTICATED
                self._last_error = ''
                return True, '已自动同步浏览器登录态'

        client = MockSJTUClient()
        auth = WatchAuth(client)
        engine = PickerEngine(client, auth, self.store, is_mock=False)
        self.addCleanup(engine.close)
        self.assertTrue(engine.snapshot()['browser_open'])
        engine.ensure_browser_watch()
        auth.browser_logged_in = True
        wait_for(lambda: engine.snapshot()['auth_state'] == AuthState.AUTHENTICATED, timeout=3)
        self.assertTrue(engine.snapshot()['context']['tabs'])


class StateTests(unittest.TestCase):
    def test_round_trip_and_scrub(self):
        with tempfile.TemporaryDirectory() as workspace:
            path = Path(workspace) / 'state.json'
            store = StateStore(path)
            state = AppState(targets=[ExactTarget('a', 'BIO1005', current_do_jxb_id='ephemeral')],
                             fallback_payloads=FallbackPayloads('kch_id=BIO1005&password=secret&Cookie=private&JSESSIONID=private'))
            state.password = 'secret'
            state.targets[0].cookies = ['private']
            store.save(state)
            self.assertEqual(set(Path(workspace).iterdir()), {path})
            contents = path.read_text()
            for token in ('secret', 'private', 'ephemeral'):
                self.assertNotIn(token, contents)
            decoded = json.loads(contents)
            decoded['password'] = 'another-secret'
            path.write_text(json.dumps(decoded))
            loaded = store.load()
            self.assertEqual(loaded.targets[0].kch_id, 'BIO1005')
            self.assertEqual(loaded.fallback_payloads.query_payload, 'kch_id=BIO1005')
            self.assertNotIn('password', loaded.to_dict())
            path.write_text('{bad JSON')
            self.assertEqual(store.load(), AppState())
