"""Serializable models shared by the UI, store, and clients."""

from dataclasses import asdict, dataclass, field, fields
from enum import StrEnum
import math
from typing import Any


class AuthState(StrEnum):
    LOGGED_OUT = 'LOGGED_OUT'
    AUTHENTICATED = 'AUTHENTICATED'
    NEED_REAUTH = 'NEED_REAUTH'
    ERROR = 'ERROR'


class EngineState(StrEnum):
    IDLE = 'IDLE'
    RUNNING = 'RUNNING'
    PAUSED = 'PAUSED'
    NEED_REAUTH = 'NEED_REAUTH'
    STOPPED = 'STOPPED'
    COMPLETED = 'COMPLETED'


class ResponseKind(StrEnum):
    SUCCESS = 'SUCCESS'
    BUSINESS_RETRY = 'BUSINESS_RETRY'
    SESSION_EXPIRED = 'SESSION_EXPIRED'
    TOKEN_STALE = 'TOKEN_STALE'
    MAINTENANCE_OR_TRANSIENT = 'MAINTENANCE_OR_TRANSIENT'


class Model:
    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise ValueError('需要 JSON 对象')
        clean = {}
        for item in fields(cls):
            if item.name not in data:
                continue
            value = data[item.name]
            if item.type is float:
                valid = type(value) in (int, float) and math.isfinite(value)
            elif item.type in (str, bool, int):
                valid = type(value) is item.type
            elif item.type == list[str]:
                valid = isinstance(value, list) and all(isinstance(part, str) for part in value)
            else:
                valid = True
            if not valid:
                raise ValueError(f'字段格式错误：{item.name}')
            clean[item.name] = value
        return cls(**clean)


@dataclass
class CourseTab(Model):
    kklxdm: str
    xkkz_id: str
    label: str
    rwlx: str = '2'
    rlkz: str = '0'
    cdrlkz: str = '0'
    rlzlkz: str = '1'
    xklc: str = ''
    kcgs_options: list[dict[str, str]] = field(default_factory=list)
    extra_fields: dict[str, str] = field(default_factory=dict)


@dataclass
class TeachingClass(Model):
    jxb_id: str
    do_jxb_id: str
    kch_id: str
    jxbmc: str = ''
    teacher: str = ''
    place: str = ''
    time_text: str = ''
    capacity: int | None = None
    selected: int | None = None
    credits: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class CourseItem(Model):
    kch_id: str
    kcmc: str
    credits: float = 0.0
    kklxdm: str = ''
    xkkz_id: str = ''
    kcgs_code: str = ''
    kcgs_label: str = ''
    teacher: str = ''
    time_text: str = ''
    capacity: int | None = None
    selected: int | None = None
    available: bool | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class ExactTarget(Model):
    id: str
    kch_id: str
    kcmc: str = ''
    credits: float = 0.0
    kklxdm: str = '10'
    xkkz_id: str = ''
    preferred_do_jxb_id: str = ''
    current_do_jxb_id: str = ''
    teacher_hint: str = ''
    time_hint: str = ''
    enabled: bool = True
    picked: bool = False
    attempts: int = 0
    last_message: str = ''

    def __post_init__(self):
        if not self.id or not self.kch_id.strip() or self.credits < 0 or self.attempts < 0:
            raise ValueError('无效的精确目标')


@dataclass
class CategoryRule(Model):
    id: str
    name: str
    kklxdm: str = '10'
    xkkz_id: str = ''
    kcgs_list: list[str] = field(default_factory=list)
    include_keywords: list[str] = field(default_factory=list)
    exclude_keywords: list[str] = field(default_factory=list)
    teacher_keyword: str = ''
    time_keyword: str = ''
    availability_policy: str = 'only_when_available'
    max_picks: int = 1
    picked_count: int = 0
    enabled: bool = True
    last_message: str = ''

    def __post_init__(self):
        if not self.id or not self.name.strip() or self.max_picks < 1 or self.picked_count < 0:
            raise ValueError('无效的批量规则')
        if self.availability_policy not in ('only_when_available', 'always_try'):
            raise ValueError('无效的名额策略')
        for key in ('kcgs_list', 'include_keywords', 'exclude_keywords'):
            setattr(self, key, [part.strip() for part in getattr(self, key) if part.strip()])


@dataclass
class PickerSettings(Model):
    sleep_min_seconds: float = 0.8
    sleep_max_seconds: float = 1.8
    request_timeout_seconds: float = 10.0
    keepalive_interval_seconds: float = 180.0
    refresh_jxb_every_n_attempts: int = 0
    midnight_slowdown_enabled: bool = True
    midnight_multiplier: float = 2.0
    max_total_picks: int = 2
    max_total_credits: float = 6.0

    def __post_init__(self):
        if not (0 < self.sleep_min_seconds <= self.sleep_max_seconds <= 3600
                and 0 < self.request_timeout_seconds <= 120
                and 0 < self.keepalive_interval_seconds <= 86400
                and 1 <= self.midnight_multiplier <= 20
                and min(self.max_total_picks, self.max_total_credits, self.refresh_jxb_every_n_attempts) >= 0):
            raise ValueError('设置超出范围，或最短间隔大于最长间隔')


@dataclass
class FallbackPayloads(Model):
    query_payload: str = ''
    request1_payload: str = ''
    request2_payload: str = ''


@dataclass
class LogEntry(Model):
    timestamp: str
    level: str
    source: str
    message: str


@dataclass
class AppState(Model):
    targets: list[ExactTarget] = field(default_factory=list)
    rules: list[CategoryRule] = field(default_factory=list)
    settings: PickerSettings = field(default_factory=PickerSettings)
    fallback_payloads: FallbackPayloads = field(default_factory=FallbackPayloads)
    picked_count: int = 0
    picked_credits: float = 0.0
    picked_course_ids: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data):
        state = super().from_dict(data)
        for key, model in (('targets', ExactTarget), ('rules', CategoryRule)):
            items = getattr(state, key)
            if not isinstance(items, list):
                raise ValueError('目标和规则必须是列表')
            setattr(state, key, [model.from_dict(item) for item in items])
        state.settings = PickerSettings.from_dict(data.get('settings', {}))
        state.fallback_payloads = FallbackPayloads.from_dict(data.get('fallback_payloads', {}))
        if state.picked_count < 0 or state.picked_credits < 0:
            raise ValueError('选课统计不能为负数')
        return state
