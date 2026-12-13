from types import SimpleNamespace
import unittest

from course_picker.html_parser import (classify_http_response, extract_jxb_list, parse_course_tabs,
                                       parse_flag_and_message, parse_hidden_inputs, parse_kcgs_modules,
                                       parse_payload_form, parse_payload_form_multi)
from course_picker.models import ResponseKind as Kind
from course_picker.sjtu_client import _read_response


class ParserTests(unittest.TestCase):
    def test_hidden_name_id_entities_and_blank(self):
        html = '''<input name="student" type="hidden" value="a&amp;b">
                  <input type="HIDDEN" id="round"><input type="text" name="ignore" value="x">'''
        self.assertEqual(parse_hidden_inputs(html), {'student': 'a&b', 'round': ''})

    def test_tabs_across_formats_and_duplicates(self):
        html = '''<li onclick="queryCourse(this,'10','round1','2','0','0','1','4')"><a>通识 <em>教育</em></a></li>
                  <a data-kklxdm="10" data-xkkz-id="round1">重复</a>
                  <a data-kklxdm="05" data-xkkz-id="round2">体育</a>'''
        first, second = parse_course_tabs(html)
        self.assertEqual((first.kklxdm, first.xkkz_id, first.label, first.xklc), ('10', 'round1', '通识 教育', '4'))
        self.assertEqual((second.kklxdm, second.label), ('05', '体育'))
        fallback = '<input type=hidden id=firstKklxdm value=06><input type=hidden id=firstXkkzId value=round>'
        self.assertEqual(parse_course_tabs(fallback)[0].xkkz_id, 'round')

    def test_modules_select_checkbox_and_links(self):
        html = '''<select name="kcgs_list"><option value="">全部<option value="23">人文</select>
                  <label for="m2">社会</label><input id="m2" type="checkbox" name="kcgs_list[0]" value="83">
                  <div id="kcgs"><a data-value="24">自然</a><a onclick="kcgsFilter('25')">工程</a></div>'''
        self.assertEqual(parse_kcgs_modules(html), [dict(code=code, label=label) for code, label in
                         [('23', '人文'), ('83', '社会'), ('24', '自然'), ('25', '工程')]])

    def test_payload_forms_repeated_values_and_utf8(self):
        raw = ' kcgs_list%5B0%5D=23&kcgs_list%5B0%5D=83&blank=&key=%E6%B5%B7+BIO '
        self.assertEqual(parse_payload_form_multi(raw), [('kcgs_list[0]', '23'), ('kcgs_list[0]', '83'),
                                                        ('blank', ''), ('key', '海 BIO')])
        self.assertEqual(parse_payload_form(raw)['kcgs_list[0]'], '83')

    def test_teaching_class_json_and_fallback(self):
        for variant in ('[{"do_jxb_id":"a"}]', '{"tmpList":[{"do_jxb_id":"a"}]}',
                        '{"do_jxb_id":"a"}', 'prefix {"do_jxb_id" : "a"}'):
            with self.subTest(variant=variant):
                self.assertEqual(extract_jxb_list(variant), [{'do_jxb_id': 'a'}])
        self.assertEqual(extract_jxb_list('[]'), [])
        self.assertEqual(parse_flag_and_message("response = {flag:'-1', tsxx:'无名额'}"), ('-1', '无名额'))

    def test_classification(self):
        cases = [((302, '', 'https://jaccount.sjtu.edu.cn/login'), Kind.SESSION_EXPIRED, None),
                 ((200, '<html><input id="input-login-user"></html>'), Kind.SESSION_EXPIRED, None),
                 ((200, '<!doctype html><body>请重新登录'), Kind.SESSION_EXPIRED, None),
                 ((403, ''), Kind.SESSION_EXPIRED, None), ((503, ''), Kind.MAINTENANCE_OR_TRANSIENT, None),
                 ((200, '系统维护'), Kind.MAINTENANCE_OR_TRANSIENT, None),
                 ((200, '<html>未知页面</html>'), Kind.MAINTENANCE_OR_TRANSIENT, None),
                 ((200, '{"flag":"1","msg":"成功"}'), Kind.SUCCESS, '1'),
                 ((200, '{"flag":"-1","message":"无名额"}'), Kind.BUSINESS_RETRY, '-1'),
                 ((200, '{"flag":"-1","tsxx":"教学班信息不存在"}'), Kind.TOKEN_STALE, '-1'),
                 ((200, '<html><body><a id="authJwglxtLoginURL">login</a></body></html>'), Kind.SESSION_EXPIRED, None),
                 ((200, '<html><body>portal</body></html>', '', 'https://i.sjtu.edu.cn/xtgl/login_slogin.html'), Kind.SESSION_EXPIRED, None)]
        for arguments, kind, flag in cases:
            with self.subTest(arguments=arguments):
                self.assertEqual(classify_http_response(*arguments)[:2], (kind, flag))

    def test_logged_in_selection_html_with_script_login_text_is_not_expired(self):
        selection_html = '''<!doctype html><html><head><script>
            function onTimeout() { alert("登录超时，请重新登录"); location.href = "/login?cas=1"; }
        </script></head><body>
            <input type="hidden" name="xkxnm" value="2026">
            <a data-kklxdm="10" data-xkkz-id="round1">通识教育</a>
        </body></html>'''
        response = SimpleNamespace(status_code=200, text=selection_html, headers={},
                                   url='https://i.sjtu.edu.cn/xsxk/zzxkyzb_cxZzxkYzbIndex.html')
        self.assertEqual(_read_response(response, page=True)[0], Kind.SUCCESS)

        off_season_html = '''<!doctype html><html><head><script>
            var loginUrl = "/login"; // 登录超时
        </script></head><body><div>当前不属于选课阶段</div></body></html>'''
        off_season = SimpleNamespace(status_code=200, text=off_season_html, headers={},
                                     url='https://i.sjtu.edu.cn/xsxk/zzxkyzb_cxZzxkYzbIndex.html')
        self.assertEqual(_read_response(off_season, page=True)[0], Kind.SUCCESS)
