"""Local course catalog and mock selection console."""

from typing import Any

__all__ = [
    "ImageRecognizer",
    "VisionConfigError",
    "VisionError",
    "recognize_image",
    "recognize_text",
]


def __getattr__(name: str) -> Any:
    # 延迟导入 vision，避免 `python -m course_picker.vision` 时重复加载，
    # 也避免在未安装 openai 的环境中提前触发可选依赖。
    if name in __all__:
        from . import vision

        return getattr(vision, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
