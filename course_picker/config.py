"""Site constants and atomic persistence of non-authentication settings."""

import json
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import parse_qsl, urlencode

from .models import AppState, FallbackPayloads

PORTAL_HOME_URL = 'https://i.sjtu.edu.cn'
SELECTION_INDEX_URL = f'{PORTAL_HOME_URL}/xsxk/zzxkyzb_cxZzxkYzbIndex.html?gnmkdm=N253512&layout=default'
SELECTION_DISPLAY_URL = f'{PORTAL_HOME_URL}/xsxk/zzxkyzb_cxZzxkYzbDisplay.html?gnmkdm=N253512'
SELECTION_PART_DISPLAY_URL = f'{PORTAL_HOME_URL}/xsxk/zzxkyzb_cxZzxkYzbPartDisplay.html?gnmkdm=N253512'
URL_GET_JXB_ID = f'{PORTAL_HOME_URL}/xsxk/zzxkyzbjk_cxJxbWithKchZzxkYzb.html?gnmkdm=N253512'
URL_PRECHECK = f'{PORTAL_HOME_URL}/xsxk/zzxkyzb_cxXkTitleMsg.html?gnmkdm=N253512'
URL_SAVE = f'{PORTAL_HOME_URL}/xsxk/zzxkyzbjk_xkBcZyZzxkYzb.html?gnmkdm=N253512'
DEFAULT_STATE_PATH = Path(__file__).resolve().parent / 'data' / 'state.json'
DEFAULT_DOTENV_PATH = Path(__file__).resolve().parent.parent / '.env'


def read_dotenv(path=DEFAULT_DOTENV_PATH):
    """读取 .env 文件中的键值对，不修改环境变量。"""
    env_path = Path(path)
    if not env_path.is_file():
        return {}
    try:
        lines = env_path.read_text(encoding='utf-8').splitlines()
    except OSError:
        return {}
    result = {}
    for line in lines:
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, _, value = line.partition('=')
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            result[key] = value
    return result


def load_dotenv(path=DEFAULT_DOTENV_PATH, *, override=False, keys=None):
    """加载 .env 中的非空配置到 os.environ；默认不覆盖已有非空变量。"""
    values = read_dotenv(path)
    allowed = set(keys) if keys is not None else None
    loaded = {}
    for key, value in values.items():
        if allowed is not None and key not in allowed:
            continue
        if not value:
            continue
        if override or not os.environ.get(key):
            os.environ[key] = value
        loaded[key] = value
    return loaded

FORM_KEYS = frozenset('''rwlx xkly bklx_id sfkkjyxdxnxq kzkcgs xqh_id jg_id zyh_id zyfx_id
    txbsfrl njdm_id bh_id xbm xslbdm mzm xz ccdm xsbj sfkknj gnjkxdnj sfkkzy kzybkxy
    sfznkx zdkxms sfkxq bhbcyxkjxb sfkcfx bbhzxjxb kkbk kkbkdj bklbkcj xkxnm xkxqm
    xkxskcgskg rlkz cdrlkz cxcykclxxskg rlzlkz kklxdm kch_id kcmc jxbzcxskg zxgbxkkg
    xklc xkkz_id cxbj fxbj bj sxbj xxkbj qz jcxx_id jxb_ids kcgs_list filter_list
    pageNumber pageSize queryModel.showCount queryModel.currentPage'''.split())


def is_course_field(key):
    return key in FORM_KEYS or re.fullmatch(r'(?:kcgs_list|filter_list)\[\d*\]', key) is not None


def clean_fallback(payloads):
    return FallbackPayloads(**{
        name: urlencode([(key, value) for key, value in parse_qsl(text.strip(), keep_blank_values=True)
                         if is_course_field(key) and not re.search(
                             r'(?:^|[;\s])(?:cookie|password|passwd|jsessionid|authorization)\s*[:=]',
                             value, re.IGNORECASE)])
        for name, text in payloads.to_dict().items()
    })


class StateStore:
    def __init__(self, state_path=DEFAULT_STATE_PATH):
        self.state_path = Path(state_path)

    def load(self):
        try:
            state = AppState.from_dict(json.loads(self.state_path.read_text(encoding='utf-8')))
            state.fallback_payloads = clean_fallback(state.fallback_payloads)
            for target in state.targets:
                target.current_do_jxb_id = ''
                target.last_message = ''
            for rule in state.rules:
                rule.last_message = ''
            return state
        except (OSError, ValueError, TypeError, OverflowError):
            return AppState()

    def save(self, state):
        data = AppState.from_dict(state.to_dict()).to_dict()
        data['fallback_payloads'] = clean_fallback(state.fallback_payloads).to_dict()
        for target in data['targets']:
            target.update(current_do_jxb_id='', last_message='')
        for rule in data['rules']:
            rule['last_message'] = ''
        text = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.state_path.parent,
                                             prefix='.state-', delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.state_path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
