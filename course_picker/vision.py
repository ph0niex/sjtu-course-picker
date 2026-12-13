"""通用识图封装：把本地图片或网络图片交给 DeepSeek 多模态模型。

典型用法（项目内直接调用）::

    from course_picker.vision import recognize_image, recognize_text

    print(recognize_image("uuid_screenshot.png", "图片里有什么文字？"))
    print(recognize_text("uuid_screenshot.png"))  # 只提取文字

命令行用法::

    python -m course_picker.vision uuid_screenshot.png --prompt "图片里有什么文字？"
    python -m course_picker.vision uuid_screenshot.png --text

API Key 优先使用参数，其次读取环境变量 ``DEEPSEEK_API_KEY``。
``openai`` 只在真正发起请求时导入，因此未安装时也不影响项目其余功能。
"""

from __future__ import annotations

import argparse
import base64
import mimetypes
import os
import sys
import threading
from pathlib import Path
from typing import Any, Literal

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_PROMPT = "请描述这张图片的内容。"
TEXT_PROMPT = (
    "请提取图片中出现的全部文字，按自然阅读顺序原样输出。"
    "保留原有换行与标点，不要翻译、解释或添加 Markdown 代码块；"
    "图片中没有文字时输出空内容。"
)
API_KEY_ENV = "DEEPSEEK_API_KEY"

ImageSource = str | os.PathLike[str] | bytes | bytearray
Detail = Literal["low", "high", "original"]


class VisionError(RuntimeError):
    """识图过程中的统一异常。"""


class VisionConfigError(VisionError):
    """API Key、依赖或参数配置有误。"""


def _is_url(source: str) -> bool:
    return source.lower().startswith(("http://", "https://", "data:"))


def _build_image_url(image_source: ImageSource, *, mime_type: str | None = None) -> str:
    """把图片路径、字节或 URL 转成接口需要的 URL / base64 data URI。"""
    if isinstance(image_source, (bytes, bytearray)):
        data = bytes(image_source)
        if not data:
            raise ValueError("图片字节为空")
        resolved_mime = mime_type or "image/png"
        return f"data:{resolved_mime};base64,{base64.b64encode(data).decode('ascii')}"

    if isinstance(image_source, os.PathLike):
        path = Path(image_source).expanduser()
    elif isinstance(image_source, str):
        if _is_url(image_source):
            return image_source
        path = Path(image_source).expanduser()
    else:
        raise TypeError("image_source 只支持路径、URL、bytes 或 bytearray")

    if not path.is_file():
        raise FileNotFoundError(f"图片文件不存在: {path}")

    resolved_mime = mime_type or mimetypes.guess_type(path.name)[0] or "image/png"
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{resolved_mime};base64,{encoded}"


def _resolve_api_key(api_key: str | None) -> str:
    resolved = (api_key or os.environ.get(API_KEY_ENV) or "").strip()
    if not resolved:
        raise VisionConfigError(
            f"未提供 DeepSeek API Key：请设置环境变量 {API_KEY_ENV}，"
            "或在调用时传入 api_key 参数。"
        )
    return resolved


def _load_openai() -> Any:
    try:
        from openai import OpenAI
    except ImportError as exc:  # pragma: no cover - 依赖缺失时的提示
        raise VisionConfigError(
            "缺少 openai 依赖，请先安装：pip install openai"
        ) from exc
    return OpenAI


def _extract_text(response: Any) -> str:
    try:
        content = response.choices[0].message.content
    except (AttributeError, IndexError, TypeError) as exc:
        raise VisionError("识图接口返回了无法解析的结果") from exc
    return (content or "").strip()


class ImageRecognizer:
    """可复用的识图客户端，适合连续处理多张图片。

    构造时不会立即连接网络；首次调用 :meth:`recognize` 时才创建客户端。
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        model: str = DEFAULT_MODEL,
        timeout: float = 60.0,
        max_retries: int = 2,
        detail: Detail | None = None,
        max_tokens: int | None = None,
    ) -> None:
        self._api_key = api_key
        self.base_url = base_url
        self.model = model
        self.timeout = timeout
        self.max_retries = max_retries
        self.default_detail = detail
        self.default_max_tokens = max_tokens
        self._client: Any | None = None
        self._lock = threading.Lock()

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        with self._lock:
            if self._client is None:
                openai_cls = _load_openai()
                self._client = openai_cls(
                    api_key=_resolve_api_key(self._api_key),
                    base_url=self.base_url,
                    timeout=self.timeout,
                    max_retries=self.max_retries,
                )
            return self._client

    def recognize(
        self,
        image_source: ImageSource,
        prompt: str = DEFAULT_PROMPT,
        *,
        model: str | None = None,
        detail: Detail | None = None,
        max_tokens: int | None = None,
        mime_type: str | None = None,
    ) -> str:
        """识别一张图片，返回模型回答（已去除首尾空白）。"""
        prompt = prompt.strip()
        if not prompt:
            raise ValueError("prompt 不能为空")

        # 先校验图片，路径错误可以立即暴露，不必等待网络请求。
        image_url = _build_image_url(image_source, mime_type=mime_type)

        resolved_detail = detail if detail is not None else self.default_detail
        resolved_max_tokens = (
            max_tokens if max_tokens is not None else self.default_max_tokens
        )
        image_url_payload: dict[str, Any] = {"url": image_url}
        if resolved_detail is not None:
            image_url_payload["detail"] = resolved_detail

        request_kwargs: dict[str, Any] = {
            "model": model or self.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": image_url_payload},
                    ],
                }
            ],
        }
        if resolved_max_tokens is not None:
            request_kwargs["max_tokens"] = resolved_max_tokens

        try:
            response = self._get_client().chat.completions.create(**request_kwargs)
        except VisionError:
            raise
        except Exception as exc:
            raise VisionError(f"识图请求失败：{exc}") from exc
        return _extract_text(response)

    def recognize_text(
        self,
        image_source: ImageSource,
        *,
        model: str | None = None,
        detail: Detail | None = None,
        max_tokens: int | None = None,
        mime_type: str | None = None,
        prompt: str = TEXT_PROMPT,
    ) -> str:
        """OCR 模式：只提取图片中的文字。"""
        return self.recognize(
            image_source,
            prompt,
            model=model,
            detail=detail,
            max_tokens=max_tokens,
            mime_type=mime_type,
        )

    def close(self) -> None:
        """释放底层 HTTP 连接；之后仍可继续调用（会重新创建客户端）。"""
        with self._lock:
            client, self._client = self._client, None
        close = getattr(client, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    def __enter__(self) -> ImageRecognizer:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def recognize_image(
    image_source: ImageSource,
    prompt: str = DEFAULT_PROMPT,
    *,
    model: str = DEFAULT_MODEL,
    api_key: str | None = None,
    base_url: str = DEFAULT_BASE_URL,
    detail: Detail | None = None,
    max_tokens: int | None = None,
    timeout: float = 60.0,
    max_retries: int = 2,
    mime_type: str | None = None,
) -> str:
    """一次性识图快捷函数；批量处理请复用 :class:`ImageRecognizer`。"""
    recognizer = ImageRecognizer(
        api_key=api_key,
        base_url=base_url,
        model=model,
        timeout=timeout,
        max_retries=max_retries,
        detail=detail,
        max_tokens=max_tokens,
    )
    try:
        return recognizer.recognize(
            image_source,
            prompt,
            mime_type=mime_type,
        )
    finally:
        recognizer.close()


def recognize_text(
    image_source: ImageSource,
    *,
    model: str = DEFAULT_MODEL,
    api_key: str | None = None,
    base_url: str = DEFAULT_BASE_URL,
    detail: Detail | None = None,
    max_tokens: int | None = None,
    timeout: float = 60.0,
    max_retries: int = 2,
    mime_type: str | None = None,
) -> str:
    """一次性的 OCR 快捷函数：只提取图片中的文字。"""
    recognizer = ImageRecognizer(
        api_key=api_key,
        base_url=base_url,
        model=model,
        timeout=timeout,
        max_retries=max_retries,
        detail=detail,
        max_tokens=max_tokens,
    )
    try:
        return recognizer.recognize_text(
            image_source,
            mime_type=mime_type,
        )
    finally:
        recognizer.close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m course_picker.vision",
        description="使用 DeepSeek 多模态接口识别本地图片或网络图片。",
    )
    parser.add_argument("image", help="本地图片路径，或 http(s)/data URL")
    parser.add_argument("--prompt", help="自定义提问；默认描述图片内容")
    parser.add_argument("--text", action="store_true", help="OCR 模式：只提取图片中的文字")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"模型名（默认 {DEFAULT_MODEL}）")
    parser.add_argument("--api-key", help=f"API Key；默认读取环境变量 {API_KEY_ENV}")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="API 地址")
    parser.add_argument(
        "--detail",
        choices=("low", "high", "original"),
        help="图片细节级别（部分模型支持）",
    )
    parser.add_argument("--max-tokens", type=int, help="回答的最大 token 数")
    parser.add_argument("--timeout", type=float, default=60.0, help="请求超时秒数（默认 60）")
    parser.add_argument("--max-retries", type=int, default=2, help="失败重试次数（默认 2）")
    parser.add_argument("--mime-type", help="本地文件或字节图片的 MIME 类型")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    recognizer = ImageRecognizer(
        api_key=args.api_key,
        base_url=args.base_url,
        model=args.model,
        timeout=args.timeout,
        max_retries=args.max_retries,
    )
    try:
        if args.text:
            answer = recognizer.recognize_text(
                args.image,
                detail=args.detail,
                max_tokens=args.max_tokens,
                mime_type=args.mime_type,
            )
        else:
            answer = recognizer.recognize(
                args.image,
                args.prompt or DEFAULT_PROMPT,
                detail=args.detail,
                max_tokens=args.max_tokens,
                mime_type=args.mime_type,
            )
    except (VisionError, OSError, ValueError) as exc:
        print(f"识图失败：{exc}", file=sys.stderr)
        return 1
    finally:
        recognizer.close()
    print(answer)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
