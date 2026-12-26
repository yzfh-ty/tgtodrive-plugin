"""Telegram Bot API 客户端（基于 requests，支持代理与敏感信息脱敏）。"""
from __future__ import annotations

import html
import json
import re
import time
from typing import Any

import requests

_BOT_TOKEN_RE = re.compile(r"(bot)([0-9]{5,}:[A-Za-z0-9_-]{10,})")
_BEARER_RE = re.compile(r"(Bearer\s+)([A-Za-z0-9._~+/=-]{8,})", re.IGNORECASE)


def redact_secrets(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """脱敏日志或异常中的 Bot Token 与 Bearer Token。"""
    if not text:
        return ""
    masked = _BOT_TOKEN_RE.sub(r"\1***", str(text))
    masked = _BEARER_RE.sub(r"\1***", masked)
    for secret in extra_secrets:
        if secret and len(secret) >= 6:
            masked = masked.replace(secret, "***")
    return masked


def escape_html(value: Any) -> str:
    """安全转义 Telegram HTML 模式文本。"""
    return html.escape("" if value is None else str(value), quote=True)


def split_text_chunks(text: str, max_len: int = 3900) -> list[str]:
    """按行拆分长消息，避免超出 Telegram 4096 字符限制。"""
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in text.splitlines(keepends=True):
        if len(line) > max_len:
            if current:
                chunks.append("".join(current).rstrip())
                current = []
                current_len = 0
            for idx in range(0, len(line), max_len):
                chunks.append(line[idx : idx + max_len])
            continue
        if current_len + len(line) > max_len and current:
            chunks.append("".join(current).rstrip())
            current = [line]
            current_len = len(line)
        else:
            current.append(line)
            current_len += len(line)
    if current:
        chunks.append("".join(current).rstrip())
    return chunks or [text[:max_len]]


def parse_chat_target(raw: str) -> tuple[str, int | None]:
    """解析广播目标，支持 `chat_id`、`@channel` 或 `chat_id:topic_id`。"""
    text = raw.strip()
    if not text:
        return "", None
    if ":" in text and not text.startswith("@"):
        head, tail = text.rsplit(":", 1)
        if tail.isdigit():
            return head.strip(), int(tail)
    return text, None


class TelegramAPIError(RuntimeError):
    """Telegram Bot API 调用异常（已脱敏）。"""

    def __init__(self, message: str, status_code: int | None = None, error_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


class TelegramBotClient:
    """轻量级 Telegram Bot API 封装，无后台线程，便于插件单进程可控运行。"""

    def __init__(
        self,
        bot_token: str,
        api_base: str = "https://api.telegram.org",
        proxy_url: str = "",
        connect_timeout: float = 10.0,
        read_timeout: float = 30.0,
    ) -> None:
        token = (bot_token or "").strip()
        if not token or ":" not in token:
            raise ValueError("Telegram Bot Token 无效，请在插件设置或环境变量 TG_USER_BOT_TOKEN 中配置")
        self._token = token
        self._base_url = f"{api_base.rstrip('/')}/bot{token}"
        self._connect_timeout = max(2.0, float(connect_timeout))
        self._read_timeout = max(5.0, float(read_timeout))
        self._session = requests.Session()
        if proxy_url and proxy_url.strip():
            proxy = proxy_url.strip()
            self._session.proxies = {"http": proxy, "https": proxy}

    def close(self) -> None:
        self._session.close()

    def _call(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        read_timeout: float | None = None,
    ) -> Any:
        url = f"{self._base_url}/{method}"
        timeout = (self._connect_timeout, read_timeout if read_timeout is not None else self._read_timeout)
        for attempt in range(2):
            try:
                resp = self._session.post(
                    url,
                    json=payload or {},
                    timeout=timeout,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                raise TelegramAPIError(
                    f"Telegram API 网络请求失败（{method}）：{redact_secrets(str(exc), (self._token,))}"
                ) from None

            try:
                data = resp.json()
            except ValueError:
                raise TelegramAPIError(
                    f"Telegram API 返回非 JSON 响应（{method}，HTTP {resp.status_code}）",
                    status_code=resp.status_code,
                ) from None

            if isinstance(data, dict) and data.get("ok"):
                return data.get("result")

            err_code = data.get("error_code") if isinstance(data, dict) else None
            if (err_code == 429 or resp.status_code == 429) and attempt == 0:
                params = data.get("parameters") if isinstance(data, dict) else None
                retry_after = params.get("retry_after", 2) if isinstance(params, dict) else 2
                try:
                    wait_sec = max(1.0, min(float(retry_after), 10.0))
                except (TypeError, ValueError):
                    wait_sec = 2.0
                time.sleep(wait_sec)
                continue

            desc = redact_secrets(str(data.get("description") if isinstance(data, dict) else data), (self._token,))
            raise TelegramAPIError(
                f"Telegram API 调用失败（{method}，code={err_code or resp.status_code}）：{desc}",
                status_code=resp.status_code,
                error_code=err_code,
            )
        raise TelegramAPIError(f"Telegram API 调用失败（{method}）")

    def get_me(self) -> dict[str, Any]:
        result = self._call("getMe")
        return result if isinstance(result, dict) else {}

    def set_my_commands(
        self,
        commands: list[dict[str, str]],
        scope: dict[str, Any] | None = None,
    ) -> bool:
        payload: dict[str, Any] = {"commands": commands}
        if scope:
            payload["scope"] = scope
        return bool(self._call("setMyCommands", payload))

    def get_updates(
        self,
        offset: int | None = None,
        timeout: int = 20,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        poll_timeout = max(0, min(int(timeout), 50))
        payload: dict[str, Any] = {
            "timeout": poll_timeout,
            "limit": max(1, min(int(limit), 100)),
            "allowed_updates": ["message", "callback_query"],
        }
        if offset is not None:
            payload["offset"] = int(offset)
        result = self._call("getUpdates", payload, read_timeout=poll_timeout + 15.0)
        return result if isinstance(result, list) else []

    def send_message(
        self,
        chat_id: int | str,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str = "HTML",
        disable_web_page_preview: bool = True,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
    ) -> dict[str, Any]:
        chunks = split_text_chunks(text)
        last_res: dict[str, Any] = {}
        for idx, chunk in enumerate(chunks):
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "text": chunk,
                "disable_web_page_preview": disable_web_page_preview,
            }
            if parse_mode:
                payload["parse_mode"] = parse_mode
            if message_thread_id is not None:
                payload["message_thread_id"] = int(message_thread_id)
            if idx == 0 and reply_to_message_id is not None:
                payload["reply_to_message_id"] = int(reply_to_message_id)
            if idx == len(chunks) - 1 and reply_markup:
                payload["reply_markup"] = reply_markup
            res = self._call("sendMessage", payload)
            if isinstance(res, dict):
                last_res = res
        return last_res

    def send_photo(
        self,
        chat_id: int | str,
        photo_url: str,
        caption: str,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str = "HTML",
        message_thread_id: int | None = None,
    ) -> dict[str, Any]:
        """发送带海报的消息；如果图片拉取失败或说明超长，自动降级为纯文本消息。"""
        if not photo_url or len(caption) > 1000:
            return self.send_message(
                chat_id=chat_id,
                text=caption,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
                message_thread_id=message_thread_id,
            )
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "photo": photo_url,
            "caption": caption,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup:
            payload["reply_markup"] = reply_markup
        if message_thread_id is not None:
            payload["message_thread_id"] = int(message_thread_id)
        try:
            res = self._call("sendPhoto", payload)
            return res if isinstance(res, dict) else {}
        except TelegramAPIError:
            return self.send_message(
                chat_id=chat_id,
                text=caption,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
                message_thread_id=message_thread_id,
            )

    def edit_message_text(
        self,
        chat_id: int | str,
        message_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str = "HTML",
        disable_web_page_preview: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": int(message_id),
            "text": text[:4090],
            "disable_web_page_preview": disable_web_page_preview,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            res = self._call("editMessageText", payload)
            return res if isinstance(res, dict) else {}
        except TelegramAPIError as exc:
            if "message is not modified" in str(exc).lower():
                return {}
            raise

    def answer_callback_query(
        self,
        callback_query_id: str,
        text: str = "",
        show_alert: bool = False,
    ) -> bool:
        payload: dict[str, Any] = {
            "callback_query_id": callback_query_id,
            "show_alert": bool(show_alert),
        }
        if text:
            payload["text"] = text[:190]
        try:
            return bool(self._call("answerCallbackQuery", payload))
        except TelegramAPIError:
            return False


def build_inline_keyboard(rows: list[list[dict[str, str]]]) -> dict[str, Any]:
    """构造 Telegram InlineKeyboardMarkup。"""
    clean_rows = [row for row in rows if row]
    return {"inline_keyboard": clean_rows}


def serialize_json_compact(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))
