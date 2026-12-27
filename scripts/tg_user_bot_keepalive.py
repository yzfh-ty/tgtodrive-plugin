"""在 TgtoDrive 容器内检查或创建 tg-user-bot 的长驻保活计划。"""
from __future__ import annotations

import argparse
import sys

PLUGIN = "tg-user-bot"
CRON = "*/5 * * * *"


def ensure_schedule(client, *, apply: bool = False) -> str:
    plugin = next((p for p in client.list_plugins() if p["id"] == PLUGIN), None)
    if not plugin or not plugin["enabled"] or plugin["timeout"] != 0:
        raise ValueError("请先安装并启用 tg-user-bot，将执行时限设为不限时")
    settings = client.get_settings(PLUGIN)
    if not settings["readable"] or settings["params"].get("run_mode") != "daemon":
        raise ValueError("请先保存长驻轮询模式及连接设置")

    scheduler = client.scheduler
    plans = [p for p in scheduler.list_schedules() if p["plugin_id"] == PLUGIN]
    if plans:
        plan = plans[0]
        if (len(plans) != 1 or not plan["enabled"] or plan["cron"] != CRON
                or not plan["use_saved_settings"]):
            raise ValueError("已有其他或停用的计划，请在「定时执行」中核对，未修改")
        return "已存在每 5 分钟复用已保存设置的保活计划"
    if not apply:
        raise ValueError("尚未配置保活计划，添加 --apply 可创建")
    scheduler.save({
        "name": "Telegram 用户机器人自动保活",
        "plugin_id": PLUGIN,
        "enabled": True,
        "cron": CRON,
        "use_saved_settings": True,
        "params": {},
    })
    return "保活计划已创建，将在下个 5 分钟整点检查运行状态"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="没有计划时创建并启用")
    args = parser.parse_args()
    sys.path.insert(0, "/app")
    from utility_plugin_service import PluginServiceClient

    client = PluginServiceClient(root="/app/db/toolbox/plugins")
    try:
        print(ensure_schedule(client, apply=args.apply))
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    finally:
        client.close()


if __name__ == "__main__":
    main()
