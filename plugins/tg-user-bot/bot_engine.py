"""TgtoDrive 普通用户 Telegram 交互引擎（完结直搜 RE0/观影转存 + 连载求片通知管理员 + 入库广播提醒）。"""
from __future__ import annotations

import dataclasses
import re
import time
from typing import Any, Callable

from storage import ACTIVE_STATUSES, BotStorage
from tg_api import (
    TelegramAPIError,
    TelegramBotClient,
    build_inline_keyboard,
    escape_html,
    parse_chat_target,
    redact_secrets,
)
from tgto_client import TgtoAPIError, TgtoDriveClient, evaluate_completion_status

STATUS_LABELS = {
    "requested": "⏳ 已通知管理员",
    "transferred": "☁️ 已转存（等待入库）",
    "watching": "📌 已添加（等待入库）",
    "in_library": "✅ 已入库",
    "cancelled": "🗑 已取消/暂不收录",
}


def parse_csv_tokens(raw: str) -> list[str]:
    """解析逗号、空格、分号或换行分隔的 ID 列表。"""
    if not raw:
        return []
    parts = re.split(r"[\s,;，；]+", str(raw).strip())
    return list(dict.fromkeys(p.strip() for p in parts if p.strip()))


@dataclasses.dataclass
class BotConfig:
    admin_user_ids: set[str]
    allowed_user_ids: set[str]
    broadcast_chat_ids: list[str]
    access_mode: str = "whitelist"  # whitelist | public
    tgto_web_url: str = ""
    preferred_provider: str = "115"  # 115 | 123 | guangya | ""
    resource_sources: list[str] = dataclasses.field(default_factory=list)
    max_re0_points: int = 50
    notify_admin_on_user_transfer: bool = True
    ingest_source: str = "emby_first"  # emby_first | both | emby | organize
    broadcast_to_whitelist_users: bool = True
    broadcast_to_admins: bool = False
    notify_subscribers_dm: bool = True
    notify_tv_each_episode: bool = True
    notify_initial_items: bool = False
    poll_timeout_sec: int = 20
    ingest_check_interval: int = 60
    sub_check_interval: int = 300
    max_run_seconds: int = 0
    max_subscriptions_per_user: int = 20


class UserBotEngine:
    """单线程事件循环 + 协作式入库监测引擎。"""

    def __init__(
        self,
        tg: TelegramBotClient,
        tgto: TgtoDriveClient,
        storage: BotStorage,
        config: BotConfig,
        log: Callable[[str], None] = print,
    ) -> None:
        self.tg = tg
        self.tgto = tgto
        self.storage = storage
        self.config = config
        self.log = log
        self.bot_username = ""
        self.metrics: dict[str, int] = {
            "updates_processed": 0,
            "searches": 0,
            "resource_searches": 0,
            "transfers_submitted": 0,
            "subscriptions_created": 0,
            "ingests_notified": 0,
            "errors": 0,
        }

    # ---------- Role & Access ----------

    def is_admin(self, user_id: str | int) -> bool:
        return str(user_id) in self.config.admin_user_ids

    def is_allowed(self, user_id: str | int) -> bool:
        uid = str(user_id)
        if self.is_admin(uid):
            return True
        if self.config.access_mode == "public":
            return True
        if uid in self.config.allowed_user_ids:
            return True
        return self.storage.is_whitelisted(uid)

    def _send_unauthorized_notice(self, chat_id: str, user_id: str) -> None:
        kb = (
            build_inline_keyboard([[{"text": "🙋 申请加入白名单", "callback_data": f"reqacc:{user_id}"}]])
            if self.config.admin_user_ids
            else None
        )
        self.tg.send_message(
            chat_id,
            f"⛔ 你当前不在白名单内，暂无权限操作或提交订阅请求。\n"
            f"请将你的 TG ID <code>{escape_html(user_id)}</code> 发给管理员，或点击下方按钮申请开通。",
            reply_markup=kb,
        )

    # ---------- Startup Setup ----------

    def setup_bot_profile(self) -> dict[str, Any]:
        me = self.tg.get_me()
        self.bot_username = str(me.get("username") or "")
        user_commands = [
            {"command": "start", "description": "开始使用与快捷菜单"},
            {"command": "search", "description": "搜索电影或剧集，如 /search 沙丘"},
            {"command": "subs", "description": "查看或取消我的求片/入库提醒"},
            {"command": "latest", "description": "查看最近入库影视"},
            {"command": "myid", "description": "查看我的 Telegram ID"},
            {"command": "help", "description": "查看使用帮助"},
        ]
        admin_commands = user_commands + [
            {"command": "pending", "description": "管理员：查看待处理的求片请求"},
            {"command": "allsubs", "description": "管理员：查看全部待入库求片/提醒"},
            {"command": "allow", "description": "管理员：添加白名单，如 /allow 123456"},
            {"command": "revoke", "description": "管理员：移出白名单，如 /revoke 123456"},
            {"command": "users", "description": "管理员：查看管理员与白名单列表"},
            {"command": "check", "description": "管理员：立即执行一次入库巡检"},
            {"command": "status", "description": "管理员：查看运行状态"},
            {"command": "broadcast", "description": "管理员：发送广播公告"},
        ]
        try:
            self.tg.set_my_commands(user_commands)
        except TelegramAPIError as exc:
            self.log(f"[warn] 注册默认命令菜单失败：{exc}")

        for admin_id in self.config.admin_user_ids:
            if admin_id.lstrip("-").isdigit():
                try:
                    self.tg.set_my_commands(
                        admin_commands,
                        scope={"type": "chat", "chat_id": int(admin_id)},
                    )
                except TelegramAPIError:
                    pass
        return me

    # ---------- Lifecycle Runners ----------

    def run_connectivity_check(self) -> dict[str, Any]:
        me = self.tg.get_me()
        self.bot_username = str(me.get("username") or "")
        caps = self.tgto.get_capabilities()
        emby_items: list[dict[str, Any]] = []
        emby_error = ""
        try:
            emby_items = self.tgto.get_emby_latest(limit=5)
        except TgtoAPIError as exc:
            emby_error = str(exc)

        org_items: list[dict[str, Any]] = []
        org_error = ""
        try:
            org_items = self.tgto.get_organize_history(limit=5)
        except TgtoAPIError as exc:
            org_error = str(exc)

        sources = caps.get("resource_sources") if isinstance(caps.get("resource_sources"), list) else []
        return {
            "bot_id": str(me.get("id", "")),
            "bot_username": self.bot_username,
            "bot_name": str(me.get("first_name", "")),
            "tgto_mode": str(caps.get("mode", "")),
            "resource_sources": [
                str(s.get("key") or s.get("label") or "") for s in sources if isinstance(s, dict)
            ],
            "emby_latest_count": len(emby_items),
            "emby_latest_sample": [i["title"] for i in emby_items[:3]],
            "emby_error": emby_error,
            "organize_history_count": len(org_items),
            "organize_sample": [i["title"] for i in org_items[:3]],
            "organize_error": org_error,
            "storage_stats": self.storage.get_stats(),
        }

    def run_once(self, poll_timeout: int = 0) -> dict[str, Any]:
        self.setup_bot_profile()
        self.poll_updates_once(timeout=poll_timeout)
        self.check_ingests()
        self.check_pending_in_emby()
        self.storage.prune_expired_actions()
        self.storage.prune_old_seen()
        return self.build_summary("once")

    def run_daemon(self, should_stop: Callable[[], bool]) -> dict[str, Any]:
        self.setup_bot_profile()
        self.log(f"[info] Telegram Bot @{self.bot_username or 'unknown'} 已启动长驻轮询模式")
        start_ts = time.monotonic()
        next_ingest_ts = 0.0
        next_sub_ts = time.monotonic() + 20.0
        next_prune_ts = time.monotonic() + 300.0
        backoff = 2.0
        poll_success_log = "[info] Telegram 首次轮询成功"

        while not should_stop():
            if self.config.max_run_seconds > 0 and (time.monotonic() - start_ts) >= self.config.max_run_seconds:
                self.log("[info] 已达到本次最大运行时长，平滑退出")
                break

            try:
                self.poll_updates_once(timeout=self.config.poll_timeout_sec)
                if poll_success_log:
                    self.log(poll_success_log)
                    poll_success_log = ""
                backoff = 2.0
            except TelegramAPIError as exc:
                poll_success_log = "[info] Telegram 轮询已恢复"
                self.metrics["errors"] += 1
                self.log(f"[error] 拉取 Telegram 消息失败：{exc}")
                self._sleep_interruptible(backoff, should_stop)
                backoff = min(backoff * 2.0, 30.0)
                continue

            now_mono = time.monotonic()
            if now_mono >= next_ingest_ts and not should_stop():
                try:
                    self.check_ingests()
                except Exception as exc:  # noqa: BLE001
                    self.metrics["errors"] += 1
                    self.log(f"[error] 入库巡检异常：{redact_secrets(str(exc))}")
                next_ingest_ts = time.monotonic() + max(15, self.config.ingest_check_interval)

            if now_mono >= next_sub_ts and not should_stop():
                try:
                    self.check_pending_in_emby()
                except Exception as exc:  # noqa: BLE001
                    self.metrics["errors"] += 1
                    self.log(f"[error] Emby 入库状态核对异常：{redact_secrets(str(exc))}")
                next_sub_ts = time.monotonic() + max(60, self.config.sub_check_interval)

            if now_mono >= next_prune_ts:
                self.storage.prune_expired_actions()
                self.storage.prune_old_seen()
                next_prune_ts = time.monotonic() + 600.0

        self.log("[info] Telegram Bot 已停止运行")
        return self.build_summary("daemon")

    @staticmethod
    def _sleep_interruptible(seconds: float, should_stop: Callable[[], bool]) -> None:
        end_at = time.monotonic() + max(0.2, seconds)
        while time.monotonic() < end_at and not should_stop():
            time.sleep(min(0.5, max(0.05, end_at - time.monotonic())))

    def build_summary(self, mode: str) -> dict[str, Any]:
        return {
            "mode": mode,
            "bot_username": self.bot_username,
            "metrics": dict(self.metrics),
            "storage_stats": self.storage.get_stats(),
        }

    # ---------- Telegram Update Handling ----------

    def poll_updates_once(self, timeout: int = 0) -> int:
        offset = self.storage.get_update_offset()
        updates = self.tg.get_updates(offset=offset, timeout=timeout, limit=50)
        count = 0
        for upd in updates:
            upd_id = upd.get("update_id")
            if isinstance(upd_id, int):
                self.storage.set_update_offset(upd_id + 1)
            try:
                self._handle_update(upd)
                count += 1
                self.metrics["updates_processed"] += 1
            except Exception as exc:  # noqa: BLE001
                self.metrics["errors"] += 1
                self.log(f"[error] 处理消息 update_id={upd_id} 失败：{redact_secrets(str(exc))}")
        return count

    def _handle_update(self, upd: dict[str, Any]) -> None:
        if "callback_query" in upd and isinstance(upd["callback_query"], dict):
            self._handle_callback_query(upd["callback_query"])
            return
        msg = upd.get("message")
        if isinstance(msg, dict):
            self._handle_message(msg)

    def _handle_message(self, msg: dict[str, Any]) -> None:
        text = str(msg.get("text") or "").strip()
        if not text:
            return
        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        chat_id = str(chat.get("id") or "")
        chat_type = str(chat.get("type") or "")
        user_id = str(sender.get("id") or "")
        username = str(sender.get("username") or "")
        first_name = str(sender.get("first_name") or "")
        if not chat_id or not user_id:
            return

        self.storage.touch_user(user_id, username, first_name, chat_id)

        if text.startswith("/"):
            cmd_token, _, rest = text.partition(" ")
            cmd_name = cmd_token[1:].split("@", 1)[0].lower()
            target_bot = cmd_token.split("@", 1)[1].lower() if "@" in cmd_token else ""
            if target_bot and self.bot_username and target_bot != self.bot_username.lower():
                return
            arg = rest.strip()

            if cmd_name == "myid":
                self._cmd_myid(chat_id, chat_type, user_id, username)
                return

            if not self.is_allowed(user_id):
                self._send_unauthorized_notice(chat_id, user_id)
                return

            if cmd_name in ("start", "help"):
                self._cmd_start(chat_id, user_id, first_name)
            elif cmd_name in ("search", "s"):
                if not arg:
                    self.tg.send_message(chat_id, "🔎 请输入片名，例如：<code>/search 沙丘</code>")
                else:
                    self._cmd_search(chat_id, user_id, arg)
            elif cmd_name == "subs":
                self._cmd_my_subs(chat_id, user_id)
            elif cmd_name == "latest":
                self._cmd_latest(chat_id)
            elif cmd_name == "pending":
                self._require_admin(chat_id, user_id, lambda: self._cmd_admin_pending(chat_id))
            elif cmd_name == "allsubs":
                self._require_admin(chat_id, user_id, lambda: self._cmd_admin_allsubs(chat_id))
            elif cmd_name == "allow":
                self._require_admin(chat_id, user_id, lambda: self._cmd_admin_allow(chat_id, user_id, arg))
            elif cmd_name == "revoke":
                self._require_admin(chat_id, user_id, lambda: self._cmd_admin_revoke(chat_id, arg))
            elif cmd_name == "users":
                self._require_admin(chat_id, user_id, lambda: self._cmd_admin_users(chat_id))
            elif cmd_name == "check":
                self._require_admin(chat_id, user_id, lambda: self._cmd_admin_check(chat_id))
            elif cmd_name == "status":
                self._require_admin(chat_id, user_id, lambda: self._cmd_admin_status(chat_id))
            elif cmd_name == "broadcast":
                self._require_admin(chat_id, user_id, lambda: self._cmd_admin_broadcast(chat_id, arg))
            else:
                if chat_type == "private":
                    self.tg.send_message(chat_id, "❓ 未识别的命令，发送 /help 查看可用功能。")
            return

        # 私聊直接发片名即可搜索，群聊不打扰普通聊天
        if chat_type == "private":
            if not self.is_allowed(user_id):
                self._send_unauthorized_notice(chat_id, user_id)
                return
            self._cmd_search(chat_id, user_id, text)

    def _require_admin(self, chat_id: str, user_id: str, fn: Callable[[], None]) -> None:
        if not self.is_admin(user_id):
            self.tg.send_message(chat_id, "🔒 该命令仅限管理员使用。")
            return
        fn()

    # ---------- Command Handlers ----------

    def _cmd_myid(self, chat_id: str, chat_type: str, user_id: str, username: str) -> None:
        role = "管理员" if self.is_admin(user_id) else ("白名单用户" if self.is_allowed(user_id) else "未授权用户")
        lines = [
            "🆔 <b>身份信息</b>",
            f"• 你的用户 ID：<code>{escape_html(user_id)}</code>",
            f"• 当前会话 ID：<code>{escape_html(chat_id)}</code>（{escape_html(chat_type)}）",
            f"• 用户名：{escape_html('@' + username if username else '未设置')}",
            f"• 当前角色：<b>{role}</b>",
        ]
        self.tg.send_message(chat_id, "\n".join(lines))

    def _cmd_start(self, chat_id: str, user_id: str, first_name: str) -> None:
        admin = self.is_admin(user_id)
        role_badge = "👑 管理员" if admin else "👤 白名单用户"
        lines = [
            f"👋 你好，<b>{escape_html(first_name or '朋友')}</b>（{role_badge}）",
            "",
            "我可以帮你搜片查库、直搜完结资源或向管理员提交追更求片，并在入库后第一时间通知你：",
            "• <b>直接发送片名</b> 或 <code>/search 片名</code> — 搜索影视与 Emby 入库状态",
            "  ├ 已上映电影 / 已完结剧集：可直接通过 RE0 / 观影搜索并转存到网盘",
            "  └ 连载中剧集 / 未上映电影：提交求片通知管理员在主程序添加订阅",
            "• <code>/subs</code> — 查看或取消我的求片 / 入库提醒",
            "• <code>/latest</code> — 查看最近入库的影视内容",
            "• <code>/myid</code> — 查看自己的 Telegram ID 与当前群组 ID",
        ]
        if admin:
            lines.extend(
                [
                    "",
                    "<b>管理员命令：</b>",
                    "• <code>/pending</code> — 查看待处理的求片请求",
                    "• <code>/allsubs</code> — 查看全部待入库求片/提醒",
                    "• <code>/allow 用户ID</code> — 将用户加入白名单",
                    "• <code>/revoke 用户ID</code> — 将用户移出白名单",
                    "• <code>/users</code> — 查看管理员与白名单列表",
                    "• <code>/check</code> — 立即触发一次入库巡检",
                    "• <code>/status</code> — 查看运行与连接状态",
                    "• <code>/broadcast 内容</code> — 向广播群/频道发送公告",
                ]
            )
        kb = build_inline_keyboard(
            [
                [
                    {"text": "🆕 最近入库", "callback_data": "nav:latest"},
                    {"text": "📌 我的求片/提醒", "callback_data": "nav:subs"},
                ],
                ([{"text": "👑 待处理求片", "callback_data": "nav:pending"}] if admin else []),
            ]
        )
        self.tg.send_message(chat_id, "\n".join(lines), reply_markup=kb)

    def _cmd_search(self, chat_id: str, user_id: str, keyword: str) -> None:
        self.metrics["searches"] += 1
        try:
            items = self.tgto.search_media(keyword)
        except TgtoAPIError as exc:
            self.tg.send_message(chat_id, f"⚠️ 搜索暂时失败：{escape_html(str(exc))}")
            return

        if not items:
            self.tg.send_message(chat_id, f"🔍 没有找到与「<b>{escape_html(keyword)}</b>」相关的影视作品，请尝试更准确的片名。")
            return

        top_items = items[:8]
        emby_cards = self.tgto.check_emby_cards(top_items)
        lines = [f"🔍 <b>搜索结果：</b>{escape_html(keyword)}", "点击下方按钮查看详情、直搜资源或提交求片：\n"]
        rows: list[list[dict[str, str]]] = []
        for idx, item in enumerate(top_items, 1):
            tid = item.get("tmdb_id")
            mtype = item["media_type"]
            card = emby_cards.get(f"{mtype}:{tid}") or emby_cards.get(str(tid)) if tid is not None else None
            in_emby = item.get("in_emby") or self.tgto.is_card_in_emby(card)
            item["in_emby"] = bool(in_emby)
            badge = "✅已入库" if in_emby else "🆕未入库"
            type_cn = "剧集" if mtype == "tv" else "电影"
            year_part = f" ({item['year']})" if item.get("year") else ""
            rating_part = f" ⭐{item['rating']}" if item.get("rating") else ""
            lines.append(
                f"{idx}. <b>{escape_html(item['title'])}</b>{escape_html(year_part)} [{type_cn}]{rating_part} · {badge}"
            )
            token = self.storage.put_action("media_detail", user_id, item, ttl_seconds=43200)
            btn_text = f"{idx}. {'✅' if in_emby else '🎬'} {item['title'][:22]}"
            rows.append([{"text": btn_text, "callback_data": f"md:{token}"}])

        self.tg.send_message(chat_id, "\n".join(lines), reply_markup=build_inline_keyboard(rows))

    def _cmd_my_subs(self, chat_id: str, user_id: str) -> None:
        subs = self.storage.list_user_subscriptions(user_id, include_done=True, limit=15)
        if not subs:
            self.tg.send_message(chat_id, "📭 你还没有任何求片或入库提醒记录。\n直接发送片名搜索即可开始！")
            return

        lines = ["📌 <b>我的求片 / 入库提醒</b>\n"]
        rows: list[list[dict[str, str]]] = []
        for sub in subs:
            type_cn = "剧集" if sub["media_type"] == "tv" else "电影"
            year_str = f" ({sub['year']})" if sub.get("year") else ""
            status_cn = STATUS_LABELS.get(sub["status"], sub["status"])
            note = f" — {escape_html(sub['last_note'])}" if sub.get("last_note") else ""
            lines.append(
                f"• <b>#{sub['id']} {escape_html(sub['title'])}</b>{escape_html(year_str)} [{type_cn}]\n"
                f"  状态：{status_cn}{note}"
            )
            if sub["status"] in ACTIVE_STATUSES:
                rows.append(
                    [{"text": f"🗑 取消 #{sub['id']} {sub['title'][:18]}", "callback_data": f"subc:{sub['id']}"}]
                )
        self.tg.send_message(
            chat_id,
            "\n".join(lines),
            reply_markup=build_inline_keyboard(rows) if rows else None,
        )

    def _cmd_latest(self, chat_id: str) -> None:
        items = self._fetch_latest_items(limit=10)
        if not items:
            self.tg.send_message(chat_id, "📭 暂时没有获取到最近入库记录，请确认 TgtoDrive 已配置 Emby 看板或存在整理记录。")
            return
        lines = ["🆕 <b>最近入库影视</b>\n"]
        for idx, item in enumerate(items[:10], 1):
            lines.append(f"{idx}. {self._format_ingest_brief(item)}")
        self.tg.send_message(chat_id, "\n".join(lines))

    def _cmd_admin_pending(self, chat_id: str) -> None:
        subs = self.storage.list_subscriptions_by_statuses(("requested",), limit=15)
        if not subs:
            self.tg.send_message(chat_id, "✅ 当前没有待处理的求片/订阅请求。")
            return
        for sub in subs:
            self._send_admin_request_card(chat_id, sub)

    def _cmd_admin_allsubs(self, chat_id: str) -> None:
        subs = self.storage.list_subscriptions_by_statuses(ACTIVE_STATUSES, limit=25)
        if not subs:
            self.tg.send_message(chat_id, "📭 当前没有待入库的求片或入库提醒。")
            return
        lines = ["📋 <b>全部待入库求片 / 提醒</b>\n"]
        rows: list[list[dict[str, str]]] = []
        for sub in subs:
            user_tag = f"@{sub['tg_username']}" if sub.get("tg_username") else f"ID:{sub['tg_user_id']}"
            status_cn = STATUS_LABELS.get(sub["status"], sub["status"])
            lines.append(
                f"• <b>#{sub['id']} {escape_html(sub['title'])}</b> ({escape_html(sub.get('year') or '-')}) "
                f"· {status_cn} · 申请人：{escape_html(user_tag)}"
            )
            if sub["status"] == "requested":
                rows.append([{"text": f"✅ 标记 #{sub['id']} {sub['title'][:14]} 已添加", "callback_data": f"added:{sub['id']}"}])
        self.tg.send_message(
            chat_id,
            "\n".join(lines),
            reply_markup=build_inline_keyboard(rows[:10]) if rows else None,
        )

    def _cmd_admin_allow(self, chat_id: str, admin_id: str, arg: str) -> None:
        targets = parse_csv_tokens(arg)
        if not targets:
            self.tg.send_message(chat_id, "📝 用法：<code>/allow TG用户ID</code>（支持多个，空格或逗号分隔）")
            return
        added: list[str] = []
        for uid in targets:
            if not uid.lstrip("-").isdigit():
                continue
            self.storage.add_whitelist(uid, added_by=admin_id)
            added.append(uid)
            try:
                self.tg.send_message(uid, "✅ 管理员已将你加入白名单，现在可以发送 /start 或直接发片名搜片了！")
            except TelegramAPIError:
                pass
        if not added:
            self.tg.send_message(chat_id, "⚠️ 请提供有效的数字 TG 用户 ID。")
            return
        self.tg.send_message(chat_id, f"✅ 已加入白名单：<code>{escape_html(', '.join(added))}</code>")

    def _cmd_admin_revoke(self, chat_id: str, arg: str) -> None:
        targets = parse_csv_tokens(arg)
        if not targets:
            self.tg.send_message(chat_id, "📝 用法：<code>/revoke TG用户ID</code>")
            return
        removed: list[str] = []
        in_static: list[str] = []
        for uid in targets:
            if self.storage.remove_whitelist(uid):
                removed.append(uid)
            if uid in self.config.allowed_user_ids:
                in_static.append(uid)
        lines: list[str] = []
        if removed:
            lines.append(f"🗑 已从动态白名单移除：<code>{escape_html(', '.join(removed))}</code>")
        if in_static:
            lines.append(
                f"⚠️ 以下 ID 仍写在插件设置的 <code>allowed_user_ids</code> 中，请同步在插件配置页删除：<code>{escape_html(', '.join(in_static))}</code>"
            )
        if not lines:
            lines.append("ℹ️ 指定用户不在白名单中。")
        self.tg.send_message(chat_id, "\n".join(lines))

    def _cmd_admin_users(self, chat_id: str) -> None:
        dyn = self.storage.list_whitelist()
        lines = [
            "👥 <b>权限与白名单列表</b>",
            f"• 访问模式：<code>{escape_html(self.config.access_mode)}</code>",
            f"• 管理员（{len(self.config.admin_user_ids)}）：<code>{escape_html(', '.join(sorted(self.config.admin_user_ids)) or '未设置')}</code>",
            f"• 表单静态白名单（{len(self.config.allowed_user_ids)}）：<code>{escape_html(', '.join(sorted(self.config.allowed_user_ids)) or '无')}</code>",
            f"• 动态白名单（{len(dyn)}）：",
        ]
        rows: list[list[dict[str, str]]] = []
        if not dyn:
            lines.append("  （暂无）")
        else:
            for item in dyn[:30]:
                tag = f"@{item['username']}" if item.get("username") else (item.get("first_name") or "")
                lines.append(f"  - <code>{escape_html(item['tg_user_id'])}</code> {escape_html(tag)}")
                if len(rows) < 10:
                    label_suffix = f" ({tag[:12]})" if tag else ""
                    rows.append(
                        [{"text": f"🗑 移出 {item['tg_user_id']}{label_suffix}", "callback_data": f"wld:{item['tg_user_id']}"}]
                    )
        self.tg.send_message(
            chat_id,
            "\n".join(lines),
            reply_markup=build_inline_keyboard(rows) if rows else None,
        )

    def _cmd_admin_check(self, chat_id: str) -> None:
        self.tg.send_message(chat_id, "🔄 正在立即执行一次入库巡检，请稍候…")
        ingested = self.check_ingests()
        checked = self.check_pending_in_emby(force=True)
        self.tg.send_message(
            chat_id,
            f"✅ 巡检完成\n• 本次新入库广播/通知：<b>{ingested}</b> 条\n• 本次 Emby 状态复核：<b>{checked}</b> 条",
        )

    def _cmd_admin_status(self, chat_id: str) -> None:
        stats = self.storage.get_stats()
        try:
            caps = self.tgto.get_capabilities()
            sources = caps.get("resource_sources") if isinstance(caps.get("resource_sources"), list) else []
            cap_text = f"正常（mode={caps.get('mode', '-')}, 可用资源站={len(sources)}）"
        except TgtoAPIError as exc:
            cap_text = f"异常（{exc}）"

        lines = [
            "📊 <b>Bot 运行状态</b>",
            f"• TgtoDrive 连接：{escape_html(cap_text)}",
            f"• 访问权限模式：<code>{escape_html(self.config.access_mode)}</code>（管理员 {len(self.config.admin_user_ids)} / 表单白名单 {len(self.config.allowed_user_ids)} / 动态白名单 {len(self.storage.list_whitelist())}）",
            f"• 完结直搜网盘：<code>{escape_html(self.config.preferred_provider or '不限')}</code> | RE0 积分上限：<b>{self.config.max_re0_points}</b>",
            f"• 入库监听源：<code>{escape_html(self.config.ingest_source)}</code> | 群广播目标：<b>{len(self.config.broadcast_chat_ids)}</b> | 推白名单用户：{'开启' if self.config.broadcast_to_whitelist_users else '关闭'} | 推管理员：{'开启' if self.config.broadcast_to_admins else '关闭'}",
            f"• 已知用户：<b>{stats['users']}</b> | 已记录入库：<b>{stats['seen_ingests']}</b>",
            f"• 求片/提醒统计：待处理 <b>{stats['requested']}</b> / 待入库 <b>{stats['transferred'] + stats['watching']}</b> / 已入库 <b>{stats['in_library']}</b>",
            f"• 本次运行指标：消息 {self.metrics['updates_processed']} / 搜片 {self.metrics['searches']} / 搜资源 {self.metrics['resource_searches']} / 转存 {self.metrics['transfers_submitted']} / 通知 {self.metrics['ingests_notified']}",
        ]
        self.tg.send_message(chat_id, "\n".join(lines))

    def _cmd_admin_broadcast(self, chat_id: str, text: str) -> None:
        if not text:
            self.tg.send_message(chat_id, "📢 用法：<code>/broadcast 公告内容</code>")
            return
        if not self.config.broadcast_chat_ids:
            self.tg.send_message(chat_id, "⚠️ 尚未配置广播群组/频道（broadcast_chat_ids）。")
            return
        sent = self._broadcast_message(f"📢 <b>系统公告</b>\n\n{escape_html(text)}")
        self.tg.send_message(chat_id, f"✅ 已向 <b>{sent}</b> 个广播目标发送公告。")

    # ---------- Callback Query Handlers ----------

    def _handle_callback_query(self, cq: dict[str, Any]) -> None:
        cq_id = str(cq.get("id") or "")
        data = str(cq.get("data") or "")
        sender = cq.get("from") or {}
        user_id = str(sender.get("id") or "")
        username = str(sender.get("username") or "")
        first_name = str(sender.get("first_name") or "")
        msg = cq.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id") or user_id)
        if not user_id or not data:
            self.tg.answer_callback_query(cq_id)
            return

        self.storage.touch_user(user_id, username, first_name, chat_id)
        action, _, param = data.partition(":")

        if action == "reqacc":
            self._cb_request_access(cq_id, chat_id, user_id, username, first_name)
            return

        if not self.is_allowed(user_id):
            self.tg.answer_callback_query(cq_id, "你不在白名单内，暂无权限操作", show_alert=True)
            return

        if action == "nav":
            self.tg.answer_callback_query(cq_id)
            if param == "latest":
                self._cmd_latest(chat_id)
            elif param == "subs":
                self._cmd_my_subs(chat_id, user_id)
            elif param == "pending":
                self._require_admin(chat_id, user_id, lambda: self._cmd_admin_pending(chat_id))
            return

        if action == "md":
            self._cb_media_detail(cq_id, chat_id, user_id, param)
        elif action == "rs":
            self._cb_resource_search(cq_id, chat_id, user_id, param)
        elif action == "rsp":
            self._cb_resource_page(cq_id, chat_id, user_id, msg, param)
        elif action == "trc":
            self._cb_confirm_transfer(cq_id, chat_id, user_id, param)
        elif action == "tr":
            self._cb_transfer_resource(cq_id, chat_id, user_id, username, first_name, param)
        elif action == "of":
            self._cb_offline_resource(cq_id, chat_id, user_id, username, first_name, param)
        elif action == "sub":
            self._cb_subscribe_notify_admin(cq_id, chat_id, user_id, username, first_name, param)
        elif action == "piggy":
            self._cb_piggyback_reminder(cq_id, chat_id, user_id, username, first_name, param)
        elif action == "subc":
            self._cb_cancel_sub(cq_id, chat_id, user_id, param)
        elif action == "rj":
            self._cb_admin_reject_request(cq_id, chat_id, user_id, param)
        elif action == "added":
            self._cb_admin_mark_added(cq_id, chat_id, user_id, param)
        elif action == "wla":
            self._cb_admin_whitelist(cq_id, chat_id, user_id, param, allow=True)
        elif action == "wlr":
            self._cb_admin_whitelist(cq_id, chat_id, user_id, param, allow=False)
        elif action == "wld":
            self._cb_admin_remove_whitelist(cq_id, chat_id, user_id, param)
        elif action == "noop":
            self.tg.answer_callback_query(cq_id, "已取消操作")
        else:
            self.tg.answer_callback_query(cq_id, "未知操作")

    def _cb_admin_remove_whitelist(self, cq_id: str, chat_id: str, admin_id: str, target_uid: str) -> None:
        if not self.is_admin(admin_id):
            self.tg.answer_callback_query(cq_id, "仅管理员可管理白名单", show_alert=True)
            return
        uid = target_uid.strip()
        removed = self.storage.remove_whitelist(uid)
        self.tg.answer_callback_query(cq_id, "已移出动态白名单" if removed else "用户不在动态白名单中")
        if removed:
            extra = (
                "\n⚠️ 该 ID 仍在插件配置页的 `allowed_user_ids` 中，请同步删除。"
                if uid in self.config.allowed_user_ids
                else ""
            )
            self.tg.send_message(chat_id, f"🗑 已将 <code>{escape_html(uid)}</code> 移出动态白名单。{extra}")

    def _cb_request_access(
        self,
        cq_id: str,
        chat_id: str,
        user_id: str,
        username: str,
        first_name: str,
    ) -> None:
        if self.is_allowed(user_id):
            self.tg.answer_callback_query(cq_id, "你已有使用权限，可直接发送片名搜索")
            return
        if not self.config.admin_user_ids:
            self.tg.answer_callback_query(cq_id, "尚未配置管理员，暂无法提交申请", show_alert=True)
            return
        req_key = f"reqacc_ts:{user_id}"
        last_ts_raw = self.storage.get_kv(req_key, "0")
        now = int(time.time())
        if last_ts_raw.isdigit() and (now - int(last_ts_raw)) < 300:
            self.tg.answer_callback_query(cq_id, "你刚刚已提交过申请，请耐心等待管理员处理", show_alert=True)
            return
        self.storage.set_kv(req_key, str(now))
        self.tg.answer_callback_query(cq_id, "已向管理员发送白名单申请")
        self.tg.send_message(chat_id, "✅ 已向管理员提交使用权限申请，通过后会通知你。")

        user_label = f"{first_name} (@{username})" if username else (first_name or "未知用户")
        text = (
            "🙋 <b>新用户申请加入白名单</b>\n"
            f"• 用户：{escape_html(user_label)}\n"
            f"• TG ID：<code>{escape_html(user_id)}</code>"
        )
        kb = build_inline_keyboard(
            [
                [
                    {"text": "✅ 同意加入白名单", "callback_data": f"wla:{user_id}"},
                    {"text": "❌ 拒绝", "callback_data": f"wlr:{user_id}"},
                ]
            ]
        )
        for admin_id in self.config.admin_user_ids:
            try:
                self.tg.send_message(admin_id, text, reply_markup=kb)
            except TelegramAPIError as exc:
                self.log(f"[warn] 推送白名单申请给管理员 {admin_id} 失败：{exc}")

    def _cb_admin_whitelist(
        self,
        cq_id: str,
        chat_id: str,
        admin_id: str,
        target_uid: str,
        allow: bool,
    ) -> None:
        if not self.is_admin(admin_id):
            self.tg.answer_callback_query(cq_id, "仅管理员可审批白名单", show_alert=True)
            return
        uid = target_uid.strip()
        if not uid.lstrip("-").isdigit():
            self.tg.answer_callback_query(cq_id, "无效用户 ID")
            return
        if allow:
            self.storage.add_whitelist(uid, added_by=admin_id)
            self.tg.answer_callback_query(cq_id, "已同意并加入白名单")
            self.tg.send_message(chat_id, f"✅ 已将用户 <code>{escape_html(uid)}</code> 加入白名单。")
            try:
                self.tg.send_message(uid, "🎉 管理员已通过你的权限申请，发送 /start 或直接输入片名即可使用！")
            except TelegramAPIError:
                pass
        else:
            self.storage.remove_whitelist(uid)
            self.tg.answer_callback_query(cq_id, "已拒绝申请")
            self.tg.send_message(chat_id, f"❌ 已拒绝用户 <code>{escape_html(uid)}</code> 的白名单申请。")
            try:
                self.tg.send_message(uid, "ℹ️ 你的使用权限申请暂未通过。")
            except TelegramAPIError:
                pass

    def _query_emby_status(self, item: dict[str, Any]) -> str:
        """实时查询作品在 Emby 媒体库中的状态：'full' | 'partial' | 'none'。"""
        tid = item.get("tmdb_id")
        if tid is not None:
            cards = self.tgto.check_emby_cards([item])
            card = cards.get(f"{item.get('media_type', 'movie')}:{tid}") or cards.get(str(tid))
            if card is not None:
                return self.tgto.get_emby_card_status(card)
        return "full" if item.get("in_emby") else "none"

    def _cb_media_detail(self, cq_id: str, chat_id: str, user_id: str, token: str) -> None:
        entry = self.storage.get_action(token)
        if not entry:
            self.tg.answer_callback_query(cq_id, "该卡片已过期，请重新搜索", show_alert=True)
            return
        item = dict(entry["payload"])
        self.tg.answer_callback_query(cq_id, "正在加载详情…")

        details: dict[str, Any] = {}
        if item.get("source") and item.get("external_id"):
            try:
                details = self.tgto.get_media_details(item["source"], item["media_type"], item["external_id"])
                if isinstance(details, dict):
                    if details.get("overview") and not item.get("overview"):
                        item["overview"] = str(details["overview"]).strip()
                    if details.get("poster_url") and not item.get("poster_url"):
                        item["poster_url"] = str(details["poster_url"]).strip()
            except TgtoAPIError:
                details = {}

        is_completed, completion_label = evaluate_completion_status(item, details)
        item["is_completed"] = is_completed
        item["completion_label"] = completion_label

        emby_status = self._query_emby_status(item)
        in_emby = emby_status in ("full", "partial")
        item["in_emby"] = in_emby
        item["emby_status"] = emby_status
        tid = item.get("tmdb_id")
        recent_tx = (
            None
            if in_emby
            else self.storage.find_recent_transferred(tid, item["media_type"], item["title"])
        )

        type_cn = "剧集" if item["media_type"] == "tv" else "电影"
        if emby_status == "full":
            status_text = "✅ Emby 已入库（可直接观看，无需重复转存）"
        elif emby_status == "partial":
            status_text = "⚠️ Emby 已部分入库（可能缺集，请反馈管理员核对）"
        elif recent_tx:
            status_text = "⏳ 已有转存正在整理入库中（无需重复转存）"
        else:
            status_text = "🆕 暂未入库"

        overview = (item.get("overview") or "暂无简介").strip()
        if len(overview) > 280:
            overview = overview[:277] + "…"

        caption_lines = [
            f"🎬 <b>{escape_html(item['title'])}</b>" + (f" ({escape_html(item['year'])})" if item.get("year") else ""),
            f"类型：{type_cn}（{escape_html(completion_label)}）"
            + (f" | 评分：⭐{escape_html(item['rating'])}" if item.get("rating") else ""),
            f"TMDB ID：<code>{escape_html(str(tid or '-'))}</code> | 库状态：<b>{status_text}</b>",
            "",
            escape_html(overview),
        ]

        rows: list[list[dict[str, str]]] = []
        # 已上映电影 + 已完结剧集：白名单普通用户和管理员均可直搜 RE0/观影（Emby 已有或刚转存过仅醒目提示，不硬拦截）
        if is_completed:
            rs_token = self.storage.put_action("res_search", user_id, item, ttl_seconds=43200)
            if in_emby:
                rs_label = "🔎 仍要搜 RE0 / 观影资源（库内已有）"
            elif recent_tx:
                rs_label = "🔎 仍要搜 RE0 / 观影资源（已有转存进行中）"
            else:
                rs_label = "🔎 搜索 RE0 / 观影资源并转存"
            rows.append([{"text": rs_label, "callback_data": f"rs:{rs_token}"}])
        elif self.is_admin(user_id):
            rs_token = self.storage.put_action("res_search", user_id, item, ttl_seconds=43200)
            rows.append([{"text": "🔎 管理员强制搜索资源", "callback_data": f"rs:{rs_token}"}])

        if recent_tx and not in_emby:
            piggy_token = self.storage.put_action("piggyback", user_id, item, ttl_seconds=43200)
            rows.append([{"text": "🔔 搭车登记入库提醒（免重复转存）", "callback_data": f"piggy:{piggy_token}"}])

        if in_emby and not self.is_admin(user_id):
            fb_item = {**item, "is_feedback": True}
            sub_token = self.storage.put_action("subscribe", user_id, fb_item, ttl_seconds=43200)
            rows.append([{"text": "⚠️ 缺集/画质反馈（通知管理员）", "callback_data": f"sub:{sub_token}"}])
        else:
            sub_token = self.storage.put_action("subscribe", user_id, item, ttl_seconds=43200)
            if not is_completed:
                sub_label = "📌 提交追更订阅 / 求片（通知管理员）"
            elif in_emby:
                sub_label = "📌 登记入库提醒"
            else:
                sub_label = "📌 求片（通知管理员手动处理）"
            rows.append([{"text": sub_label, "callback_data": f"sub:{sub_token}"}])

        self.tg.send_photo(
            chat_id=chat_id,
            photo_url=item.get("poster_url", ""),
            caption="\n".join(caption_lines),
            reply_markup=build_inline_keyboard(rows),
        )

    def _cb_piggyback_reminder(
        self,
        cq_id: str,
        chat_id: str,
        user_id: str,
        username: str,
        first_name: str,
        token: str,
    ) -> None:
        entry = self.storage.get_action(token)
        if not entry:
            self.tg.answer_callback_query(cq_id, "按钮已过期，请重新搜索", show_alert=True)
            return
        item = entry["payload"]
        sub, created = self.storage.create_subscription(
            tg_user_id=user_id,
            tg_username=username or first_name,
            tg_chat_id=chat_id,
            tmdb_id=item.get("tmdb_id"),
            media_type=item.get("media_type", "movie"),
            title=item.get("title", ""),
            year=item.get("year", ""),
            poster_url=item.get("poster_url", ""),
            status="watching",
        )
        if not created:
            self.tg.answer_callback_query(cq_id, "你已经在等待入库提醒列表中了", show_alert=True)
            return
        self.storage.update_subscription(int(sub["id"]), last_note="搭车等待入库提醒")
        self.tg.answer_callback_query(cq_id, "已为你登记入库提醒！")
        self.tg.send_message(
            chat_id,
            f"🔔 已登记《<b>{escape_html(sub['title'])}</b>》的入库提醒（#{sub['id']}）。\n"
            "该片已有转存正在整理，进入 Emby 后会第一时间私聊通知你，无需重复转存！",
        )

    @staticmethod
    def _flatten_tag_values(val: Any) -> list[str]:
        if isinstance(val, str) and val.strip():
            return [val.strip()]
        if isinstance(val, list):
            return [str(x).strip() for x in val if isinstance(x, (str, int, float)) and str(x).strip()]
        return []

    def _sort_resources(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        preferred = self.config.preferred_provider

        def _score(res: dict[str, Any]) -> tuple[int, int, int, int]:
            provider = str(res.get("provider") or "")
            source = str(res.get("source") or "").lower()
            targets = res.get("supported_targets") if isinstance(res.get("supported_targets"), list) else []
            has_share = provider in ("115", "123", "guangya") and bool(res.get("share_url") or res.get("slug"))
            has_offline = bool(targets and res.get("share_url"))

            # 0: 首选网盘直存, 1: 其他网盘直存, 2: 首选网盘离线, 3: 其他网盘离线, 4: 网页/其他
            if has_share and preferred and provider == preferred:
                tier = 0
            elif has_share:
                tier = 1
            elif has_offline and preferred and preferred in targets:
                tier = 2
            elif has_offline:
                tier = 3
            else:
                tier = 4

            pts_raw = res.get("points")
            try:
                pts = int(pts_raw) if pts_raw is not None else (1 if source == "re0" else 0)
            except (TypeError, ValueError):
                pts = 1 if source == "re0" else 0
            # 免费（非 RE0 且 0 分）优先，其次按积分升序
            is_paid = 1 if (source == "re0" or pts > 0) else 0

            res_text = " ".join(self._flatten_tag_values(res.get("resolution")) + [str(res.get("title") or "")]).lower()
            if "2160" in res_text or "4k" in res_text:
                res_rank = 0
            elif "1080" in res_text:
                res_rank = 1
            elif "720" in res_text:
                res_rank = 2
            else:
                res_rank = 3
            return (tier, is_paid, pts, res_rank)

        return sorted(items, key=_score)

    @staticmethod
    def _source_short_label(source: str) -> str:
        s = (source or "").strip().lower()
        if s == "re0":
            return "RE0"
        if s == "guanying":
            return "观影"
        if s.startswith("plugin:"):
            return s.split(":")[-1]
        return source or "站点"

    def _build_resource_page_view(
        self,
        user_id: str,
        page_token: str,
        media_meta: dict[str, Any],
        res_items: list[dict[str, Any]],
        page: int = 0,
        page_size: int = 6,
    ) -> tuple[str, dict[str, Any] | None]:
        total = len(res_items)
        total_pages = max(1, (total + page_size - 1) // page_size)
        page = max(0, min(int(page), total_pages - 1))
        start = page * page_size
        slice_items = res_items[start : start + page_size]

        title = str(media_meta.get("media_title") or "")
        lines = [
            f"📦 <b>RE0 / 观影资源结果：《{escape_html(title)}》</b>"
            f"（共 {total} 条，第 {page + 1}/{total_pages} 页）\n"
        ]
        rows: list[list[dict[str, str]]] = []
        for offset, res in enumerate(slice_items, start + 1):
            r_title = str(res.get("title") or "未命名资源")
            r_source = str(res.get("source") or "")
            r_source_short = self._source_short_label(r_source)
            r_provider = str(res.get("provider") or "")
            r_link_type = str(res.get("link_type") or "")
            r_size = str(res.get("size") or "")
            r_points = res.get("points")
            r_url = str(res.get("share_url") or "")
            r_slug = str(res.get("slug") or "")
            targets = res.get("supported_targets") if isinstance(res.get("supported_targets"), list) else []

            tags: list[str] = []
            tags.extend(self._flatten_tag_values(res.get("resolution"))[:1])
            tags.extend(self._flatten_tag_values(res.get("subtitle_languages"))[:2])
            if res.get("release_group"):
                tags.append(str(res["release_group"]))
            if r_size:
                tags.append(r_size)
            is_re0_cost = r_source.lower() == "re0" or (isinstance(r_points, (int, float)) and r_points > 0)
            if r_points is not None:
                cost_tag = f"RE0·{r_points}分" if r_source.lower() == "re0" else f"{r_points}分"
                tags.append(f"🪙{cost_tag}")
            elif r_source.lower() == "re0":
                cost_tag = "RE0"
                tags.append("🪙RE0")
            else:
                cost_tag = f"{r_source_short}·免费"

            meta_line = f"{r_source_short} | {r_provider or r_link_type or '-'}" + (f" | {' · '.join(tags)}" if tags else "")
            lines.append(f"{offset}. <b>{escape_html(r_title[:90])}</b>\n   {escape_html(meta_line)}")

            if r_provider in ("115", "123", "guangya") and (r_url or r_slug):
                payload = {
                    **media_meta,
                    "title": r_title,
                    "source": r_source,
                    "provider": r_provider,
                    "share_url": r_url,
                    "slug": r_slug,
                    "size": r_size,
                    "points": r_points,
                }
                if is_re0_cost:
                    act_token = self.storage.put_action("transfer_confirm", user_id, payload, ttl_seconds=21600)
                    rows.append([{"text": f"🪙 {offset}. {r_provider} · {cost_tag}", "callback_data": f"trc:{act_token}"}])
                else:
                    act_token = self.storage.put_action("transfer", user_id, payload, ttl_seconds=21600)
                    rows.append([{"text": f"☁️ {offset}. {r_provider} · {cost_tag}", "callback_data": f"tr:{act_token}"}])
            elif targets and r_url:
                target_provider = (
                    self.config.preferred_provider
                    if self.config.preferred_provider in targets
                    else str(targets[0])
                )
                if target_provider in ("115", "123", "guangya"):
                    act_token = self.storage.put_action(
                        "offline",
                        user_id,
                        {
                            **media_meta,
                            "title": r_title,
                            "source": r_source,
                            "provider": target_provider,
                            "link": r_url,
                        },
                        ttl_seconds=21600,
                    )
                    rows.append([{"text": f"🧲 {offset}. 离线{target_provider} · {r_source_short}", "callback_data": f"of:{act_token}"}])
            elif r_link_type == "page" and r_url.startswith(("http://", "https://")):
                rows.append([{"text": f"🔗 {offset}. 打开来源页 ({r_source_short})", "url": r_url}])

        if total_pages > 1:
            nav_row: list[dict[str, str]] = []
            if page > 0:
                nav_row.append({"text": "⬅️ 上一页", "callback_data": f"rsp:{page_token}:{page - 1}"})
            if page + 1 < total_pages:
                nav_row.append({"text": "下一页 ➡️", "callback_data": f"rsp:{page_token}:{page + 1}"})
            if nav_row:
                rows.append(nav_row)

        return "\n".join(lines), (build_inline_keyboard(rows) if rows else None)

    def _cb_resource_search(self, cq_id: str, chat_id: str, user_id: str, token: str) -> None:
        entry = self.storage.get_action(token)
        if not entry:
            self.tg.answer_callback_query(cq_id, "该按钮已过期，请重新搜索", show_alert=True)
            return
        item = entry["payload"]
        is_completed = bool(item.get("is_completed"))
        if not is_completed and not self.is_admin(user_id):
            self.tg.answer_callback_query(cq_id, "仅已上映电影或已完结剧集支持直接搜资源，连载剧请提交求片通知管理员", show_alert=True)
            return

        self.metrics["resource_searches"] += 1
        self.tg.answer_callback_query(cq_id, "正在通过 RE0 / 观影检索资源，请稍候…")

        try:
            res_items, res_errors = self.tgto.search_resources(
                title=item["title"],
                media_type=item.get("media_type", "movie"),
                tmdb_id=item.get("tmdb_id"),
                year=item.get("year", ""),
                aliases=item.get("aliases"),
                provider=self.config.preferred_provider,
                sources=self.config.resource_sources or None,
            )
        except TgtoAPIError as exc:
            self.tg.send_message(chat_id, f"⚠️ 资源检索失败：{escape_html(str(exc))}")
            return

        if not res_items:
            err_hint = ""
            if res_errors:
                err_hint = "\n站点返回：" + "；".join(
                    f"{e.get('source', '')}:{e.get('code') or e.get('error', '')}" for e in res_errors[:3]
                )
            sub_token = self.storage.put_action("subscribe", user_id, item, ttl_seconds=43200)
            self.tg.send_message(
                chat_id,
                f"📭 暂未在 RE0 / 观影搜到《<b>{escape_html(item['title'])}</b>》的可用资源。{escape_html(err_hint)}\n"
                "你可以点击下方按钮通知管理员手动协助查找。",
                reply_markup=build_inline_keyboard([[{"text": "📌 提交求片（通知管理员）", "callback_data": f"sub:{sub_token}"}]]),
            )
            return

        sorted_items = self._sort_resources(res_items)[:30]
        media_meta = {
            "media_title": item.get("title", ""),
            "media_type": item.get("media_type", "movie"),
            "tmdb_id": item.get("tmdb_id"),
            "year": item.get("year", ""),
            "poster_url": item.get("poster_url", ""),
            "is_completed": is_completed,
        }
        page_token = self.storage.put_action(
            "res_page",
            user_id,
            {"media_meta": media_meta, "items": sorted_items},
            ttl_seconds=21600,
        )
        text, kb = self._build_resource_page_view(user_id, page_token, media_meta, sorted_items, page=0)
        self.tg.send_message(chat_id, text, reply_markup=kb)

    def _cb_resource_page(
        self,
        cq_id: str,
        chat_id: str,
        user_id: str,
        msg: dict[str, Any],
        param: str,
    ) -> None:
        page_token, _, page_str = param.partition(":")
        if not page_token or not page_str.isdigit():
            self.tg.answer_callback_query(cq_id, "分页参数无效")
            return
        entry = self.storage.get_action(page_token)
        if not entry:
            self.tg.answer_callback_query(cq_id, "该列表已过期，请重新检索", show_alert=True)
            return
        payload = entry["payload"]
        text, kb = self._build_resource_page_view(
            user_id,
            page_token,
            payload.get("media_meta") or {},
            payload.get("items") or [],
            page=int(page_str),
        )
        self.tg.answer_callback_query(cq_id)
        msg_id = msg.get("message_id")
        if isinstance(msg_id, int) and hasattr(self.tg, "edit_message_text"):
            try:
                self.tg.edit_message_text(chat_id, msg_id, text, reply_markup=kb)
                return
            except TelegramAPIError:
                pass
        self.tg.send_message(chat_id, text, reply_markup=kb)

    def _cb_confirm_transfer(self, cq_id: str, chat_id: str, user_id: str, token: str) -> None:
        """对 RE0 或需消耗积分的资源增加二次确认，防止手机误触扣分。"""
        entry = self.storage.get_action(token)
        if not entry:
            self.tg.answer_callback_query(cq_id, "该按钮已过期，请重新搜索", show_alert=True)
            return
        res = entry["payload"]
        if not self._check_user_transfer_permission(cq_id, user_id, res):
            return
        confirm_token = self.storage.put_action("transfer", user_id, res, ttl_seconds=1800)
        self.tg.answer_callback_query(cq_id, "请确认转存信息")
        pts = res.get("points")
        pts_line = f"{pts} 积分（上限 {self.config.max_re0_points}）" if pts is not None else f"按 RE0 规则（上限 {self.config.max_re0_points} 分）"
        lines = [
            "🪙 <b>确认提交 RE0 转存</b>",
            f"• 作品：<b>{escape_html(res.get('media_title') or res.get('title'))}</b>",
            f"• 资源：{escape_html(str(res.get('title') or '')[:120])}",
            f"• 目标网盘：<b>{escape_html(res.get('provider'))}</b>"
            + (f" | 体积：{escape_html(res['size'])}" if res.get("size") else ""),
            f"• 积分说明：{escape_html(pts_line)}",
        ]
        kb = build_inline_keyboard(
            [
                [
                    {"text": f"✅ 确认转存到 {res.get('provider')}", "callback_data": f"tr:{confirm_token}"},
                    {"text": "❌ 取消", "callback_data": "noop:cancel"},
                ]
            ]
        )
        self.tg.send_message(chat_id, "\n".join(lines), reply_markup=kb)

    def _check_user_transfer_permission(
        self,
        cq_id: str,
        user_id: str,
        res: dict[str, Any],
    ) -> bool:
        if self.is_admin(user_id):
            return True
        if not res.get("is_completed"):
            self.tg.answer_callback_query(cq_id, "未完结作品不支持普通用户直接转存，请提交求片通知管理员", show_alert=True)
            return False
        return True

    def _after_user_submit_resource(
        self,
        chat_id: str,
        user_id: str,
        username: str,
        first_name: str,
        res: dict[str, Any],
        action_label: str,
        api_msg: str,
    ) -> None:
        self.metrics["transfers_submitted"] += 1
        provider = str(res.get("provider") or "")

        # 自动登记一条等待入库提醒，整理入库后自动私聊通知该用户
        media_title = str(res.get("media_title") or res.get("title") or "")
        sub, created = self.storage.create_subscription(
            tg_user_id=user_id,
            tg_username=username or first_name,
            tg_chat_id=chat_id,
            tmdb_id=res.get("tmdb_id"),
            media_type=str(res.get("media_type") or "movie"),
            title=media_title,
            year=str(res.get("year") or ""),
            poster_url=str(res.get("poster_url") or ""),
            status="transferred",
        )
        if not created and sub.get("id"):
            self.storage.update_subscription(
                int(sub["id"]),
                status="transferred",
                last_note=f"已{action_label}到 {provider}",
            )
        elif created and sub.get("id"):
            self.storage.update_subscription(
                int(sub["id"]),
                last_note=f"已{action_label}到 {provider}",
            )

        self.tg.send_message(
            chat_id,
            f"✅ 已提交<b>{escape_html(action_label)}</b>到 <b>{escape_html(provider)}</b>\n"
            f"• 作品：{escape_html(media_title)}\n"
            f"• 资源：{escape_html(str(res.get('title') or '')[:100])}"
            + (f"\n• 返回：{escape_html(api_msg)}" if api_msg else "")
            + "\n\n🔔 已自动为你登记入库提醒，整理进入 Emby 后会第一时间通知你！",
        )

        # 普通用户触发转存时给管理员发一条简报留痕
        if self.config.notify_admin_on_user_transfer and not self.is_admin(user_id):
            user_tag = f"@{username} ({user_id})" if username else f"{first_name} ({user_id})"
            audit_text = (
                f"ℹ️ <b>白名单用户自主{escape_html(action_label)}</b>\n"
                f"• 用户：{escape_html(user_tag)}\n"
                f"• 作品：{escape_html(media_title)} -> <b>{escape_html(provider)}</b>\n"
                f"• 来源：{escape_html(str(res.get('source') or '-'))}"
            )
            for admin_id in self.config.admin_user_ids:
                try:
                    self.tg.send_message(admin_id, audit_text)
                except TelegramAPIError:
                    pass

    def _cb_transfer_resource(
        self,
        cq_id: str,
        chat_id: str,
        user_id: str,
        username: str,
        first_name: str,
        token: str,
    ) -> None:
        entry = self.storage.get_action(token)
        if not entry:
            self.tg.answer_callback_query(cq_id, "该按钮已使用或已过期，请重新搜索", show_alert=True)
            return
        res = entry["payload"]
        if not self._check_user_transfer_permission(cq_id, user_id, res):
            return
        if not self.storage.consume_action(token):
            self.tg.answer_callback_query(cq_id, "请勿重复点击", show_alert=True)
            return

        self.tg.answer_callback_query(cq_id, "正在提交网盘转存…")
        try:
            resp = self.tgto.transfer_resource(
                source=str(res.get("source") or ""),
                provider=str(res.get("provider") or ""),
                share_url=str(res.get("share_url") or ""),
                slug=str(res.get("slug") or ""),
                max_points=self.config.max_re0_points,
            )
            api_msg = str(resp["data"].get("message") or "") if isinstance(resp.get("data"), dict) else ""
            self._after_user_submit_resource(chat_id, user_id, username, first_name, res, "转存", api_msg)
        except TgtoAPIError as exc:
            self.tg.send_message(chat_id, f"❌ 转存失败：{escape_html(str(exc))}")

    def _cb_offline_resource(
        self,
        cq_id: str,
        chat_id: str,
        user_id: str,
        username: str,
        first_name: str,
        token: str,
    ) -> None:
        entry = self.storage.get_action(token)
        if not entry:
            self.tg.answer_callback_query(cq_id, "该按钮已使用或已过期，请重新搜索", show_alert=True)
            return
        res = entry["payload"]
        if not self._check_user_transfer_permission(cq_id, user_id, res):
            return
        if not self.storage.consume_action(token):
            self.tg.answer_callback_query(cq_id, "请勿重复点击", show_alert=True)
            return
            self.tg.answer_callback_query(cq_id, "请勿重复点击", show_alert=True)
            return

        self.tg.answer_callback_query(cq_id, "正在提交离线下载…")
        try:
            resp = self.tgto.offline_resource(
                source=str(res.get("source") or ""),
                provider=str(res.get("provider") or ""),
                link=str(res.get("link") or ""),
            )
            api_msg = str(resp["data"].get("message") or "") if isinstance(resp.get("data"), dict) else ""
            self._after_user_submit_resource(chat_id, user_id, username, first_name, res, "离线下载", api_msg)
        except TgtoAPIError as exc:
            self.tg.send_message(chat_id, f"❌ 离线提交失败：{escape_html(str(exc))}")

    def _cb_subscribe_notify_admin(
        self,
        cq_id: str,
        chat_id: str,
        user_id: str,
        username: str,
        first_name: str,
        token: str,
    ) -> None:
        if not self.is_allowed(user_id):
            self.tg.answer_callback_query(cq_id, "你不在白名单内，禁止提交求片", show_alert=True)
            return
        entry = self.storage.get_action(token)
        if not entry:
            self.tg.answer_callback_query(cq_id, "按钮已过期，请重新搜索", show_alert=True)
            return
        item = entry["payload"]

        if not self.is_admin(user_id):
            active_subs = self.storage.list_user_subscriptions(user_id, include_done=False, limit=200)
            if len(active_subs) >= self.config.max_subscriptions_per_user:
                self.tg.answer_callback_query(
                    cq_id,
                    f"你的待入库求片已达上限（{self.config.max_subscriptions_per_user} 条），请先取消部分记录",
                    show_alert=True,
                )
                return

        initial_status = "watching" if self.is_admin(user_id) else "requested"
        sub, created = self.storage.create_subscription(
            tg_user_id=user_id,
            tg_username=username or first_name,
            tg_chat_id=chat_id,
            tmdb_id=item.get("tmdb_id"),
            media_type=item.get("media_type", "movie"),
            title=item.get("title", ""),
            year=item.get("year", ""),
            poster_url=item.get("poster_url", ""),
            status=initial_status,
        )
        if not created:
            self.tg.answer_callback_query(cq_id, "你已经提交过这部作品的求片/提醒了", show_alert=True)
            return

        is_feedback = bool(item.get("is_feedback"))
        if is_feedback and sub.get("id"):
            self.storage.update_subscription(int(sub["id"]), last_note="在库作品缺集/画质反馈")
            sub = self.storage.get_subscription(int(sub["id"])) or sub

        self.metrics["subscriptions_created"] += 1
        if self.is_admin(user_id):
            self.tg.answer_callback_query(cq_id, "已登记入库提醒")
            web_tip = (
                f"\n🌐 前往主程序网页添加订阅：{escape_html(self.config.tgto_web_url)}"
                if self.config.tgto_web_url
                else "\n💡 请在 TgtoDrive 主程序网页手动添加订阅，入库后会自动通知。"
            )
            self.tg.send_message(
                chat_id,
                f"📌 已登记入库提醒：<b>{escape_html(sub['title'])}</b>（#{sub['id']}）{web_tip}",
            )
            return

        self.tg.answer_callback_query(cq_id, "已通知管理员！")
        if is_feedback:
            self.tg.send_message(
                chat_id,
                f"⚠️ 已向管理员反馈《<b>{escape_html(sub['title'])}</b>》（#{sub['id']}）的缺集/画质问题，管理员核对补档后会通知你！",
            )
        else:
            self.tg.send_message(
                chat_id,
                f"📩 已提交求片 / 追更订阅请求：<b>{escape_html(sub['title'])}</b>（#{sub['id']}）\n"
                "已通知管理员在主程序后台手动配置订阅，入库后会第一时间私聊通知你！",
            )
        for admin_id in self.config.admin_user_ids:
            if admin_id != user_id:
                try:
                    self._send_admin_request_card(admin_id, sub, is_feedback=is_feedback)
                except TelegramAPIError as exc:
                    self.log(f"[warn] 通知管理员 {admin_id} 新求片失败：{exc}")

    def _cb_cancel_sub(self, cq_id: str, chat_id: str, user_id: str, sub_id_str: str) -> None:
        if not sub_id_str.isdigit():
            self.tg.answer_callback_query(cq_id, "无效记录 ID")
            return
        sub = self.storage.get_subscription(int(sub_id_str))
        if not sub:
            self.tg.answer_callback_query(cq_id, "未找到该记录")
            return
        if str(sub["tg_user_id"]) != user_id and not self.is_admin(user_id):
            self.tg.answer_callback_query(cq_id, "只能取消自己的求片/提醒", show_alert=True)
            return
        self.storage.update_subscription(int(sub["id"]), status="cancelled", last_note="用户取消")
        self.tg.answer_callback_query(cq_id, "已取消")
        self.tg.send_message(chat_id, f"🗑 已取消求片/提醒：<b>#{sub['id']} {escape_html(sub['title'])}</b>")

    def _cb_admin_reject_request(self, cq_id: str, chat_id: str, user_id: str, sub_id_str: str) -> None:
        if not self.is_admin(user_id):
            self.tg.answer_callback_query(cq_id, "仅管理员可操作", show_alert=True)
            return
        if not sub_id_str.isdigit():
            self.tg.answer_callback_query(cq_id, "无效记录 ID")
            return
        sub = self.storage.get_subscription(int(sub_id_str))
        if not sub:
            self.tg.answer_callback_query(cq_id, "记录不存在")
            return

        self.storage.update_subscription(int(sub["id"]), status="cancelled", last_note="管理员标记暂不收录")
        self.tg.answer_callback_query(cq_id, "已标记暂不收录")
        self.tg.send_message(chat_id, f"❌ 已标记 <b>#{sub['id']} {escape_html(sub['title'])}</b> 暂不收录。")
        if sub.get("tg_chat_id") and str(sub["tg_chat_id"]) != chat_id:
            try:
                self.tg.send_message(
                    sub["tg_chat_id"],
                    f"ℹ️ 你提交的求片 <b>{escape_html(sub['title'])}</b> 暂未收录。",
                )
            except TelegramAPIError:
                pass

    def _cb_admin_mark_added(self, cq_id: str, chat_id: str, user_id: str, sub_id_str: str) -> None:
        """管理员点击“已添加” -> 标记为已添加等待入库并私聊通知用户，最终入库状态由主程序自动检测。"""
        if not self.is_admin(user_id):
            self.tg.answer_callback_query(cq_id, "仅管理员可操作", show_alert=True)
            return
        if not sub_id_str.isdigit():
            self.tg.answer_callback_query(cq_id, "无效记录 ID")
            return
        sub = self.storage.get_subscription(int(sub_id_str))
        if not sub:
            self.tg.answer_callback_query(cq_id, "记录不存在")
            return
        if sub["status"] == "watching":
            self.tg.answer_callback_query(cq_id, "该记录已标记为已添加，无需重复通知", show_alert=True)
            return
        if sub["status"] == "in_library":
            self.tg.answer_callback_query(cq_id, "该作品已检测到入库", show_alert=True)
            return

        self.storage.update_subscription(
            int(sub["id"]),
            status="watching",
            last_note="管理员已添加，等待主程序入库",
        )
        self.tg.answer_callback_query(cq_id, "已标记为已添加并通知用户")

        notified_ok = False
        if sub.get("tg_chat_id"):
            year_part = f" ({escape_html(sub['year'])})" if sub.get("year") else ""
            dm_text = (
                f"✅ <b>管理员已添加你的求片 / 订阅</b>\n\n"
                f"🎬 <b>{escape_html(sub['title'])}</b>{year_part}\n"
                "管理员已在主程序为你添加处理，等影片完成入库后会自动通知你！"
            )
            try:
                self.tg.send_message(sub["tg_chat_id"], dm_text)
                notified_ok = True
            except TelegramAPIError as exc:
                self.log(f"[warn] 通知用户 {sub['tg_user_id']} 已添加失败：{exc}")

        if notified_ok:
            self.tg.send_message(
                chat_id,
                f"✅ 已将 <b>#{sub['id']} {escape_html(sub['title'])}</b> 标记为「已添加」并已私聊通知申请人，后续入库后将由系统自动推送通知。",
            )
        else:
            self.tg.send_message(
                chat_id,
                f"⚠️ 已将 <b>#{sub['id']} {escape_html(sub['title'])}</b> 标记为「已添加」，但未能私聊送达申请人。",
            )

    def _send_admin_request_card(self, admin_chat_id: str, sub: dict[str, Any], is_feedback: bool = False) -> None:
        type_cn = "剧集" if sub["media_type"] == "tv" else "电影"
        user_label = (
            f"@{sub['tg_username']} ({sub['tg_user_id']})"
            if sub.get("tg_username")
            else str(sub["tg_user_id"])
        )
        header = (
            f"⚠️ <b>在库作品缺集/画质反馈（#{sub['id']}）</b>"
            if is_feedback or "反馈" in str(sub.get("last_note") or "")
            else f"📥 <b>收到新的用户求片 / 追更请求（#{sub['id']}）</b>"
        )
        text = (
            f"{header}\n"
            f"• 作品：<b>{escape_html(sub['title'])}</b>" + (f" ({escape_html(sub['year'])})" if sub.get("year") else "") + "\n"
            f"• 类型：{type_cn} | TMDB：<code>{escape_html(str(sub.get('tmdb_id') or '-'))}</code>\n"
            f"• 申请人：{escape_html(user_label)}\n\n"
            "💡 请前往 TgtoDrive 主程序网页配置订阅或转存；添加完成后可点「已添加」通知用户，实际入库通知将由主程序入库监测自动触发。"
        )
        rows: list[list[dict[str, str]]] = [
            [
                {"text": "✅ 已添加（通知用户）", "callback_data": f"added:{sub['id']}"},
                {"text": "❌ 暂不收录", "callback_data": f"rj:{sub['id']}"},
            ]
        ]
        if self.config.tgto_web_url.startswith(("http://", "https://")):
            rows.append([{"text": "🌐 打开 TgtoDrive 网页", "url": self.config.tgto_web_url}])
        self.tg.send_message(admin_chat_id, text, reply_markup=build_inline_keyboard(rows))

    # ---------- Ingest Watcher (Emby-First, Dual-Fingerprint, Episode Batch Merge) ----------

    def _fetch_latest_items(self, limit: int = 30) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        src = self.config.ingest_source
        emby_ok = False

        if src in ("emby_first", "both", "emby"):
            try:
                collected.extend(self.tgto.get_emby_latest(limit=limit))
                emby_ok = True
            except TgtoAPIError as exc:
                self.log(f"[warn] 读取 Emby 最近入库失败（自动降级）：{exc}")

        if src in ("both", "organize") or (src == "emby_first" and not emby_ok):
            try:
                collected.extend(self.tgto.get_organize_history(limit=limit))
            except TgtoAPIError as exc:
                self.log(f"[warn] 读取网盘整理历史失败：{exc}")

        deduped: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        for item in collected:
            fp = item["fingerprint"]
            tfp = item.get("title_fingerprint") or fp
            if fp in seen_keys or tfp in seen_keys:
                continue
            seen_keys.add(fp)
            seen_keys.add(tfp)
            deduped.append(item)
        return deduped

    @staticmethod
    def _format_episode_range(season: int | None, episodes: list[int]) -> str:
        s_prefix = f"S{int(season):02d}" if season is not None else ""
        eps = sorted(set(episodes))
        if not eps:
            return s_prefix
        if len(eps) == 1:
            return f"{s_prefix}E{eps[0]:02d}" if s_prefix else f"E{eps[0]:02d}"
        is_contiguous = (eps[-1] - eps[0] + 1) == len(eps)
        if is_contiguous:
            span = f"E{eps[0]:02d}-E{eps[-1]:02d}"
        elif len(eps) <= 4:
            span = ", ".join(f"E{e:02d}" for e in eps)
        else:
            span = f"E{eps[0]:02d}..E{eps[-1]:02d}"
        head = f"{s_prefix} {span}".strip()
        return f"{head}（共 {len(eps)} 集）"

    def _merge_ingest_batch(self, unseen_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """将同一剧集同一季的多集入库合并为一条汇总卡片，防止整季入库刷屏。"""
        merged: list[dict[str, Any]] = []
        tv_groups: dict[tuple[str, int | None], dict[str, Any]] = {}

        for item in unseen_items:
            if item["media_type"] == "tv" and item.get("episode") is not None:
                identity = f"tmdb:{item['tmdb_id']}" if item.get("tmdb_id") is not None else f"title:{item['title'].lower()}:{item.get('year', '')}"
                key = (identity, item.get("season"))
                group = tv_groups.get(key)
                if group is None:
                    group = {
                        **item,
                        "merged_episodes": [int(item["episode"])],
                        "merged_count": 1,
                    }
                    tv_groups[key] = group
                    merged.append(group)
                else:
                    group["merged_episodes"].append(int(item["episode"]))
                    group["merged_count"] += 1
                    if not group.get("poster_url") and item.get("poster_url"):
                        group["poster_url"] = item["poster_url"]
                    if not group.get("size_label") and item.get("size_label"):
                        group["size_label"] = item["size_label"]
            else:
                merged.append(item)
        return merged

    def check_ingests(self) -> int:
        items = self._fetch_latest_items(limit=40)
        if not items:
            return 0

        baseline_done = self.storage.get_kv("ingest_baseline_ready", "") == "1"
        if not baseline_done and not self.config.notify_initial_items:
            for item in items:
                self.storage.mark_ingest_seen(
                    item["unique_key"],
                    item["fingerprint"],
                    item["origin"],
                    item["title"],
                    title_fingerprint=item.get("title_fingerprint", ""),
                )
            self.storage.set_kv("ingest_baseline_ready", "1")
            self.log(f"[info] 首次运行已初始化 {len(items)} 条入库基线，不重复推送历史记录")
            return 0

        if not baseline_done:
            self.storage.set_kv("ingest_baseline_ready", "1")

        unseen: list[dict[str, Any]] = []
        for item in reversed(items):
            tfp = item.get("title_fingerprint", "")
            if self.storage.is_ingest_seen(item["unique_key"], item["fingerprint"], tfp):
                continue
            self.storage.mark_ingest_seen(
                item["unique_key"],
                item["fingerprint"],
                item["origin"],
                item["title"],
                title_fingerprint=tfp,
            )
            unseen.append(item)

        if not unseen:
            return 0

        merged_cards = self._merge_ingest_batch(unseen)
        notified = 0
        for card in merged_cards:
            self._notify_new_ingest(card)
            notified += 1
            self.metrics["ingests_notified"] += 1
        return notified

    def _format_ingest_brief(self, item: dict[str, Any]) -> str:
        type_cn = "剧集" if item["media_type"] == "tv" else "电影"
        ep_tag = ""
        if item.get("season") is not None and item.get("episode") is not None:
            ep_tag = f" S{int(item['season']):02d}E{int(item['episode']):02d}"
        elif item.get("season") is not None:
            ep_tag = f" 第{int(item['season'])}季"
        year_part = f" ({item['year']})" if item.get("year") else ""
        return f"<b>{escape_html(item['title'])}</b>{escape_html(year_part)}{escape_html(ep_tag)} [{type_cn}] · {escape_html(item['source_label'])}"

    def _notify_new_ingest(self, item: dict[str, Any]) -> None:
        type_cn = "剧集" if item["media_type"] == "tv" else "电影"
        merged_eps = item.get("merged_episodes")
        ep_line = ""
        if isinstance(merged_eps, list) and merged_eps:
            ep_line = self._format_episode_range(item.get("season"), merged_eps)
            if len(set(merged_eps)) == 1 and item.get("episode_title"):
                ep_line += f" · {item['episode_title']}"
        elif item.get("season") is not None and item.get("episode") is not None:
            ep_line = f"S{int(item['season']):02d}E{int(item['episode']):02d}"
            if item.get("episode_title"):
                ep_line += f" · {item['episode_title']}"
        elif item.get("season") is not None:
            ep_line = f"S{int(item['season']):02d}"

        year_part = f" ({item['year']})" if item.get("year") else ""
        ep_head = f" {ep_line}" if ep_line else ""
        lines = [
            f"📺 <b>新片入库：{escape_html(item['title'])}{escape_html(year_part)}{escape_html(ep_head)}</b>",
            f"☁️ 来源：{escape_html(item['source_label'])}",
            f"📁 分类：{escape_html(item.get('category_label') or type_cn)}",
        ]
        if item.get("quality_label"):
            lines.append(f"🎞️ 版本：{escape_html(item['quality_label'])}")
        if item.get("size_label"):
            lines.append(f"💾 体积：{escape_html(item['size_label'])}")
        if item.get("tmdb_id"):
            lines.append(f"🎬 影号：<code>{escape_html(str(item['tmdb_id']))}</code>")
        if item.get("release_group"):
            lines.append(f"👥 组名：{escape_html(item['release_group'])}")
        if item.get("created_at"):
            lines.append(f"🕒 时间：{escape_html(item['created_at'])}")
        message = "\n".join(lines)
        poster_url = item.get("poster_url", "")
        notified_chats: set[str] = set()

        batch_fp = f"{item['fingerprint']}:n{item.get('merged_count', 1)}"
        # 1. 优先精准私聊提交过该片求片/转存/搭车提醒的用户（自动去重，不重复发两条）
        matched_subs = self.storage.find_matching_active_subscriptions(
            item.get("tmdb_id"),
            item.get("media_type", "movie"),
            item["title"],
        )
        for sub in matched_subs:
            if sub.get("last_notified_fp") == batch_fp:
                continue
            new_status = (
                "watching"
                if (item["media_type"] == "tv" and self.config.notify_tv_each_episode)
                else "in_library"
            )
            self.storage.update_subscription(
                int(sub["id"]),
                status=new_status,
                last_notified_fp=batch_fp,
                last_note=f"已入库：{ep_line or '完整作品'}",
            )
            sub_chat_id = str(sub.get("tg_chat_id") or "")
            if self.config.notify_subscribers_dm and sub_chat_id and sub_chat_id not in notified_chats:
                dm_text = f"🔔 <b>你求片/转存的作品已入库！</b>\n\n{message}"
                dm_poster = poster_url or sub.get("poster_url") or ""
                try:
                    if dm_poster:
                        self.tg.send_photo(sub_chat_id, dm_poster, dm_text)
                    else:
                        self.tg.send_message(sub_chat_id, dm_text)
                    notified_chats.add(sub_chat_id)
                except TelegramAPIError as exc:
                    if exc.error_code in (400, 403):
                        self.storage.mark_user_dm_unreachable(str(sub["tg_user_id"]))
                    else:
                        self.log(f"[warn] 私聊通知用户 {sub['tg_user_id']} 失败：{exc}")

        # 2. 广播到配置的所有群组/频道
        if self.config.broadcast_chat_ids:
            self._broadcast_message(message, poster_url=poster_url)
            for raw_target in self.config.broadcast_chat_ids:
                cid, _ = parse_chat_target(raw_target)
                if cid:
                    notified_chats.add(cid)

        # 3. 广播私聊给所有白名单普通用户（以及按需给全部管理员），403 静默跳过防刷日志
        dm_targets: list[str] = []
        if self.config.broadcast_to_whitelist_users:
            dm_targets.extend(sorted(self.config.allowed_user_ids))
            dm_targets.extend(item_w["tg_user_id"] for item_w in self.storage.list_whitelist())
        if self.config.broadcast_to_admins:
            dm_targets.extend(sorted(self.config.admin_user_ids))

        for uid in dict.fromkeys(dm_targets):
            if not uid or uid in notified_chats:
                continue
            if not self.config.broadcast_to_admins and self.is_admin(uid):
                continue
            if self.storage.is_user_dm_unreachable(uid):
                continue
            try:
                if poster_url:
                    self.tg.send_photo(uid, poster_url, message)
                else:
                    self.tg.send_message(uid, message)
                notified_chats.add(uid)
            except TelegramAPIError as exc:
                if exc.error_code in (400, 403):
                    self.storage.mark_user_dm_unreachable(uid)
                else:
                    self.log(f"[warn] 广播入库通知给用户 {uid} 失败：{exc}")

    def _broadcast_message(self, text: str, poster_url: str = "") -> int:
        sent = 0
        for raw_target in self.config.broadcast_chat_ids:
            chat_id, thread_id = parse_chat_target(raw_target)
            if not chat_id:
                continue
            try:
                if poster_url:
                    self.tg.send_photo(chat_id, poster_url, text, message_thread_id=thread_id)
                else:
                    self.tg.send_message(chat_id, text, message_thread_id=thread_id)
                sent += 1
            except TelegramAPIError as exc:
                self.log(f"[warn] 广播到 {chat_id} 失败：{exc}")
        return sent

    # ---------- Emby Library Reconciliation (Read-Only Fallback) ----------

    def check_pending_in_emby(self, force: bool = False) -> int:
        """只读核对待入库求片/转存记录在 Emby 中的状态，防止漏掉入库通知。"""
        subs = self.storage.list_subscriptions_by_statuses(ACTIVE_STATUSES, limit=50)
        if not subs:
            return 0
        now = int(time.time())
        due_subs = [
            s
            for s in subs
            if force or (now - int(s.get("last_checked_at") or 0)) >= max(60, self.config.sub_check_interval)
        ]
        if not due_subs:
            return 0

        emby_cards = self.tgto.check_emby_cards(due_subs)
        checked_count = 0
        for sub in due_subs:
            checked_count += 1
            tid = sub.get("tmdb_id")
            card = emby_cards.get(f"{sub['media_type']}:{tid}") or emby_cards.get(str(tid)) if tid is not None else None
            if self.tgto.is_card_in_emby(card):
                if sub["media_type"] == "movie" or not self.config.notify_tv_each_episode:
                    self.storage.update_subscription(
                        int(sub["id"]),
                        status="in_library",
                        last_checked_at=now,
                        last_note="Emby 检测到已入库",
                    )
                    if self.config.notify_subscribers_dm and sub.get("tg_chat_id"):
                        try:
                            self.tg.send_message(
                                sub["tg_chat_id"],
                                f"🎉 你求片/转存的《<b>{escape_html(sub['title'])}</b>》已在 Emby 媒体库就绪，快去观看吧！",
                            )
                        except TelegramAPIError:
                            pass
                    continue
            self.storage.update_subscription(int(sub["id"]), last_checked_at=now)
        return checked_count
