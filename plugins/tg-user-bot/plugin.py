"""TgtoDrive 普通用户 Telegram 交互插件入口（完结直搜转存 + 连载求片通知管理员 + 入库广播提醒）。"""
from __future__ import annotations

import os
import signal
from typing import Any

from bot_engine import BotConfig, UserBotEngine, parse_csv_tokens
from storage import BotStorage
from tg_api import TelegramBotClient
from tgto_client import TgtoDriveClient


def _to_int(value: Any, default: int, min_val: int = 0, max_val: int = 86400 * 365) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (ValueError, TypeError):
        return default
    return max(min_val, min(parsed, max_val))


def _resolve_credentials(params: dict[str, Any]) -> tuple[str, str, str]:
    bot_token = (params.get("bot_token") or "").strip() or os.environ.get("TG_USER_BOT_TOKEN", "").strip()
    tgto_base_url = (
        (params.get("tgto_base_url") or "").strip()
        or os.environ.get("TGTO_OPENAPI_BASE_URL", "").strip()
        or "http://127.0.0.1:12366"
    )
    tgto_token = (params.get("tgto_openapi_token") or "").strip() or os.environ.get("TGTO_OPENAPI_TOKEN", "").strip()
    if not bot_token:
        raise ValueError("请填写 Telegram Bot Token，或在容器环境变量中配置 TG_USER_BOT_TOKEN")
    if not tgto_token:
        raise ValueError("请在容器环境变量配置 TGTO_OPENAPI_TOKEN，或在插件「基础连接」中填写 OpenAPI 访问令牌")
    return bot_token, tgto_base_url, tgto_token


def _build_check_ui(result: dict[str, Any]) -> list[dict[str, Any]]:
    rows = [
        ["Telegram Bot", f"@{result['bot_username']} ({result['bot_name']})", f"ID: {result['bot_id']}"],
        [
            "TgtoDrive 影视能力",
            f"mode={result['tgto_mode'] or '-'}",
            f"可用资源站 {len(result['resource_sources'])} 个（{', '.join(result['resource_sources'][:6]) or '无'}）",
        ],
        [
            "Emby 最近入库",
            f"读取 {result['emby_latest_count']} 条" if not result["emby_error"] else "未就绪/跳过",
            "、".join(result["emby_latest_sample"]) if result["emby_latest_sample"] else (result["emby_error"] or "暂无数据"),
        ],
        [
            "网盘整理历史",
            f"读取 {result['organize_history_count']} 条" if not result["organize_error"] else "未就绪/跳过",
            "、".join(result["organize_sample"]) if result["organize_sample"] else (result["organize_error"] or "暂无数据"),
        ],
    ]
    stats = result.get("storage_stats") or {}
    return [
        {
            "type": "alert",
            "text": f"连通性自检通过：Bot @{result['bot_username']} 与 TgtoDrive OpenAPI 均连接正常。",
            "style": {"tone": "success"},
        },
        {
            "type": "table",
            "label": "接口与环境自检摘要",
            "headers": ["检查项", "状态", "详情"],
            "rows": rows,
        },
        {
            "type": "text",
            "text": (
                f"本地状态库统计：已知用户 {stats.get('users', 0)} 人，"
                f"待管理员处理 {stats.get('requested', 0)} 条，"
                f"待入库提醒 {stats.get('transferred', 0) + stats.get('watching', 0)} 条，"
                f"已入库 {stats.get('in_library', 0)} 条。"
            ),
        },
    ]


def _build_summary_ui(summary: dict[str, Any]) -> list[dict[str, Any]]:
    metrics = summary.get("metrics") or {}
    stats = summary.get("storage_stats") or {}
    return [
        {
            "type": "alert",
            "text": f"Bot @{summary.get('bot_username') or '-'} 运行结束（模式：{summary.get('mode')}）。",
            "style": {"tone": "primary"},
        },
        {
            "type": "table",
            "label": "本次执行统计",
            "headers": ["指标", "数值"],
            "rows": [
                ["处理 Telegram 消息/回调", str(metrics.get("updates_processed", 0))],
                ["搜片 / 搜资源次数", f"{metrics.get('searches', 0)} / {metrics.get('resource_searches', 0)}"],
                ["提交转存/离线次数", str(metrics.get("transfers_submitted", 0))],
                ["新增求片通知管理员", str(metrics.get("subscriptions_created", 0))],
                ["入库通知发送数", str(metrics.get("ingests_notified", 0))],
                [
                    "待处理 / 待入库 / 已入库",
                    f"{stats.get('requested', 0)} / {stats.get('transferred', 0) + stats.get('watching', 0)} / {stats.get('in_library', 0)}",
                ],
            ],
        },
    ]


def run(params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """TgtoDrive 同步插件入口。"""
    bot_token, tgto_base_url, tgto_token = _resolve_credentials(params)
    run_mode = str(params.get("run_mode") or "daemon").strip()
    if run_mode not in ("daemon", "once", "check"):
        raise ValueError(f"不支持的运行模式：{run_mode}")

    config = BotConfig(
        admin_user_ids=set(parse_csv_tokens(params.get("admin_user_ids") or "")),
        allowed_user_ids=set(parse_csv_tokens(params.get("allowed_user_ids") or "")),
        broadcast_chat_ids=parse_csv_tokens(params.get("broadcast_chat_ids") or ""),
        access_mode=str(params.get("access_mode") or "whitelist"),
        tgto_web_url=(params.get("tgto_web_url") or "").strip(),
        preferred_provider=str(params.get("preferred_provider") or "115"),
        resource_sources=parse_csv_tokens(params.get("resource_sources") or ""),
        max_re0_points=_to_int(params.get("max_re0_points"), 50, min_val=0, max_val=100000),
        user_daily_transfer_limit=_to_int(params.get("user_daily_transfer_limit"), 5, min_val=1, max_val=200),
        notify_admin_on_user_transfer=bool(params.get("notify_admin_on_user_transfer", True)),
        ingest_source=str(params.get("ingest_source") or "both"),
        broadcast_to_whitelist_users=bool(params.get("broadcast_to_whitelist_users", True)),
        broadcast_to_admins=bool(params.get("broadcast_to_admins", False)),
        notify_subscribers_dm=bool(params.get("notify_subscribers_dm", True)),
        notify_tv_each_episode=bool(params.get("notify_tv_each_episode", True)),
        notify_initial_items=bool(params.get("notify_initial_items", False)),
        poll_timeout_sec=_to_int(params.get("poll_timeout_sec"), 20, min_val=1, max_val=50),
        ingest_check_interval=_to_int(params.get("ingest_check_interval"), 60, min_val=15, max_val=86400),
        sub_check_interval=_to_int(params.get("sub_check_interval"), 300, min_val=60, max_val=86400),
        max_run_seconds=_to_int(params.get("max_run_seconds"), 0, min_val=0, max_val=86400 * 30),
        max_subscriptions_per_user=_to_int(params.get("max_subscriptions_per_user"), 20, min_val=1, max_val=500),
    )

    stop_requested = False

    def _handle_stop(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    old_sigterm = signal.signal(signal.SIGTERM, _handle_stop)
    old_sigint = signal.signal(signal.SIGINT, _handle_stop)

    tg = TelegramBotClient(
        bot_token=bot_token,
        api_base=(params.get("telegram_api_base") or "https://api.telegram.org").strip(),
        proxy_url=(params.get("telegram_proxy") or "").strip(),
    )
    tgto = TgtoDriveClient(base_url=tgto_base_url, token=tgto_token)
    storage = BotStorage(context["data_dir"])

    try:
        engine = UserBotEngine(tg=tg, tgto=tgto, storage=storage, config=config, log=print)
        if run_mode == "check":
            result = engine.run_connectivity_check()
            print(
                f"连通性自检完成：@{result['bot_username']} | "
                f"可用资源站={len(result['resource_sources'])} | "
                f"Emby={result['emby_latest_count']} 条 | 整理历史={result['organize_history_count']} 条"
            )
            return {"ui": _build_check_ui(result), "check": result}

        if run_mode == "once":
            summary = engine.run_once(poll_timeout=0)
            print(f"单次巡检完成：{summary['metrics']}")
            return {"ui": _build_summary_ui(summary), "summary": summary}

        summary = engine.run_daemon(should_stop=lambda: stop_requested)
        print(f"长驻 Bot 已退出：{summary['metrics']}")
        return {"ui": _build_summary_ui(summary), "summary": summary}
    finally:
        signal.signal(signal.SIGTERM, old_sigterm)
        signal.signal(signal.SIGINT, old_sigint)
        storage.close()
        tgto.close()
        tg.close()
