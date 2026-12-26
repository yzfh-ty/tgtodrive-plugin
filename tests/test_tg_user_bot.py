"""tg-user-bot v0.0.1 自动化单元测试（离线 Mock，不访问真实外网）。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

PLUGIN_DIR = Path(__file__).resolve().parent.parent / "plugins" / "tg-user-bot"
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from bot_engine import BotConfig, UserBotEngine  # noqa: E402
from storage import BotStorage  # noqa: E402
from tg_api import escape_html, parse_chat_target, redact_secrets  # noqa: E402
from tgto_client import (  # noqa: E402
    TgtoAPIError,
    evaluate_completion_status,
    normalize_ingest_item,
    normalize_search_item,
)


class FakeTelegramClient:
    def __init__(self, updates: list[dict[str, Any]] | None = None) -> None:
        self.updates = list(updates or [])
        self.sent_messages: list[dict[str, Any]] = []
        self.sent_photos: list[dict[str, Any]] = []
        self.answered_callbacks: list[dict[str, Any]] = []
        self.commands_calls: list[dict[str, Any]] = []

    def get_me(self) -> dict[str, Any]:
        return {"id": 999000, "username": "demo_user_bot", "first_name": "DemoBot"}

    def set_my_commands(self, commands: list[dict[str, str]], scope: dict[str, Any] | None = None) -> bool:
        self.commands_calls.append({"commands": commands, "scope": scope})
        return True

    def get_updates(self, offset: int | None = None, timeout: int = 20, limit: int = 50) -> list[dict[str, Any]]:
        out = [u for u in self.updates if offset is None or u["update_id"] >= offset]
        self.updates = []
        return out

    def send_message(self, chat_id: int | str, text: str, reply_markup: Any = None, **kwargs: Any) -> dict[str, Any]:
        entry = {"chat_id": str(chat_id), "text": text, "reply_markup": reply_markup, **kwargs}
        self.sent_messages.append(entry)
        return {"message_id": len(self.sent_messages)}

    def send_photo(self, chat_id: int | str, photo_url: str, caption: str, reply_markup: Any = None, **kwargs: Any) -> dict[str, Any]:
        if not photo_url:
            return self.send_message(chat_id, caption, reply_markup=reply_markup, **kwargs)
        entry = {
            "chat_id": str(chat_id),
            "photo_url": photo_url,
            "caption": caption,
            "reply_markup": reply_markup,
            **kwargs,
        }
        self.sent_photos.append(entry)
        return {"message_id": len(self.sent_photos)}

    def answer_callback_query(self, callback_query_id: str, text: str = "", show_alert: bool = False) -> bool:
        self.answered_callbacks.append({"id": callback_query_id, "text": text, "show_alert": show_alert})
        return True


class FakeTgtoClient:
    def __init__(self) -> None:
        self.search_results: list[dict[str, Any]] = []
        self.details_by_id: dict[str, dict[str, Any]] = {}
        self.emby_cards: dict[str, dict[str, Any]] = {}
        self.emby_latest: list[dict[str, Any]] = []
        self.organize_history: list[dict[str, Any]] = []
        self.resource_results: list[dict[str, Any]] = []
        self.transfers: list[dict[str, Any]] = []
        self.offlines: list[dict[str, Any]] = []
        self.emby_should_fail = False

    def get_capabilities(self) -> dict[str, Any]:
        return {"mode": "resources", "resource_sources": [{"key": "re0", "label": "RE0"}, {"key": "guanying", "label": "观影"}]}

    def search_media(self, query: str, media_type: str = "", page: int = 1) -> list[dict[str, Any]]:
        return list(self.search_results)

    def get_media_details(self, source: str, entity_type: str, external_id: str) -> dict[str, Any]:
        return dict(self.details_by_id.get(str(external_id), {"overview": "测试简介内容"}))

    def check_emby_cards(self, items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        return dict(self.emby_cards)

    @staticmethod
    def get_emby_card_status(card: dict[str, Any] | None) -> str:
        if not card:
            return "none"
        if card.get("status") == "partial":
            return "partial"
        return "full" if card.get("in_emby") else "none"

    @staticmethod
    def is_card_in_emby(card: dict[str, Any] | None) -> bool:
        return bool(card and card.get("in_emby"))

    def search_resources(self, **kwargs: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return list(self.resource_results), []

    def transfer_resource(self, **kwargs: Any) -> dict[str, Any]:
        self.transfers.append(kwargs)
        return {"success": True, "data": {"message": "转存成功"}}

    def offline_resource(self, **kwargs: Any) -> dict[str, Any]:
        self.offlines.append(kwargs)
        return {"success": True, "data": {"message": "离线已提交"}}

    def get_emby_latest(self, limit: int = 25) -> list[dict[str, Any]]:
        if self.emby_should_fail:
            raise TgtoAPIError("Emby 看板未配置", status_code=400)
        return list(self.emby_latest)

    def get_organize_history(self, limit: int = 25) -> list[dict[str, Any]]:
        return list(self.organize_history)


class TestTgUserBot(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.storage = BotStorage(self._tmp.name)

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    def test_redact_and_helpers(self) -> None:
        leaked = "Failed POST https://api.telegram.org/bot123456:AAbbCCddEEffGGhh1122/getMe Bearer secret_tok_987654321"
        cleaned = redact_secrets(leaked, ("my_extra_secret",))
        self.assertNotIn("123456:AAbbCCddEEffGGhh1122", cleaned)
        self.assertNotIn("secret_tok_987654321", cleaned)
        self.assertEqual(parse_chat_target("-1001234567890:42"), ("-1001234567890", 42))
        self.assertEqual(parse_chat_target("@my_channel"), ("@my_channel", None))
        self.assertEqual(escape_html("<script>"), "&lt;script&gt;")

    def test_completion_status_detection(self) -> None:
        ok, label = evaluate_completion_status({"media_type": "movie", "year": "2024"}, {"status": "Released", "release_date": "2024-03-01"})
        self.assertTrue(ok)
        self.assertIn("已上映", label)

        ok, label = evaluate_completion_status({"media_type": "movie", "year": "2099"}, {"status": "Planned", "release_date": "2099-05-01"})
        self.assertFalse(ok)
        self.assertIn("未上映", label)

        ok, label = evaluate_completion_status({"media_type": "tv"}, {"status": "Ended", "in_production": False})
        self.assertTrue(ok)
        self.assertEqual(label, "已完结")

        ok, label = evaluate_completion_status({"media_type": "tv"}, {"status": "Returning Series", "in_production": True})
        self.assertFalse(ok)
        self.assertEqual(label, "连载中")

    def test_normalizers(self) -> None:
        item = normalize_search_item(
            {"id": 693134, "title": "沙丘2", "media_type": "movie", "release_date": "2024-02-27", "vote_average": 8.3}
        )
        self.assertIsNotNone(item)
        assert item is not None
        self.assertEqual(item["tmdb_id"], 693134)
        self.assertEqual(item["year"], "2024")

        self.assertIsNone(normalize_ingest_item({"status": "failed", "title": "bad"}, "organize"))
        self.assertIsNone(normalize_ingest_item({"status": "success", "category": "music", "title": "song"}, "organize"))
        ing = normalize_ingest_item(
            {
                "Id": "emby-1",
                "Type": "Episode",
                "SeriesName": "三体",
                "Name": "科学边界",
                "ParentIndexNumber": 1,
                "IndexNumber": 2,
                "ProviderIds": {"Tmdb": "108545"},
            },
            "emby",
        )
        self.assertIsNotNone(ing)
        assert ing is not None
        self.assertEqual(ing["media_type"], "tv")
        self.assertEqual(ing["tmdb_id"], 108545)
        self.assertEqual(ing["season"], 1)
        self.assertEqual(ing["episode"], 2)

    def test_completed_movie_direct_search_transfer_quota_and_ingest_notify(self) -> None:
        tg = FakeTelegramClient()
        tgto = FakeTgtoClient()
        tgto.search_results = [
            {
                "source": "tmdb",
                "external_id": "693134",
                "tmdb_id": 693134,
                "media_type": "movie",
                "title": "沙丘2",
                "year": "2024",
                "rating": "8.3",
                "overview": "",
                "poster_url": "https://image.tmdb.org/t/p/w500/demo.jpg",
                "aliases": ["Dune: Part Two"],
                "in_emby": False,
            }
        ]
        tgto.details_by_id["693134"] = {"status": "Released", "release_date": "2024-02-27", "overview": "史诗续作"}
        tgto.resource_results = [
            {"source": "re0", "title": "Dune.Part.Two.2024.2160p", "provider": "115", "slug": "re0-slug-1", "points": 10},
            {"source": "guanying", "title": "Dune.Part.Two.2024.1080p", "provider": "115", "share_url": "https://115.com/s/demo"},
        ]

        config = BotConfig(
            admin_user_ids={"1001"},
            allowed_user_ids={"2002", "2003"},
            broadcast_chat_ids=["-100999999:5"],
            access_mode="whitelist",
            preferred_provider="115",
            max_re0_points=50,
            user_daily_transfer_limit=1,
            notify_admin_on_user_transfer=True,
            broadcast_to_whitelist_users=True,
            broadcast_to_admins=False,
            notify_subscribers_dm=True,
        )
        engine = UserBotEngine(tg=tg, tgto=tgto, storage=self.storage, config=config, log=lambda _: None)

        # 1. 白名单普通用户搜索已上映电影 -> 详情卡片同时展示“搜索 RE0 / 观影资源并转存”
        tg.updates = [
            {
                "update_id": 1,
                "message": {
                    "text": "沙丘2",
                    "chat": {"id": 2002, "type": "private"},
                    "from": {"id": 2002, "username": "alice", "first_name": "Alice"},
                },
            }
        ]
        engine.poll_updates_once()
        md_cb = tg.sent_messages[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

        tg.updates = [
            {
                "update_id": 2,
                "callback_query": {
                    "id": "cq_md",
                    "data": md_cb,
                    "from": {"id": 2002, "username": "alice", "first_name": "Alice"},
                    "message": {"chat": {"id": 2002, "type": "private"}},
                },
            }
        ]
        engine.poll_updates_once()
        detail_kb = tg.sent_photos[0]["reply_markup"]["inline_keyboard"]
        rs_cb = detail_kb[0][0]["callback_data"]
        self.assertTrue(rs_cb.startswith("rs:"))

        # 2. 点击搜资源 -> 点击第一条转存到 115 -> 成功 + 留痕通知管理员 + 自动登记入库提醒
        tg.sent_messages.clear()
        tg.updates = [
            {
                "update_id": 3,
                "callback_query": {
                    "id": "cq_rs",
                    "data": rs_cb,
                    "from": {"id": 2002, "username": "alice", "first_name": "Alice"},
                    "message": {"chat": {"id": 2002, "type": "private"}},
                },
            }
        ]
        engine.poll_updates_once()
        res_kb = tg.sent_messages[0]["reply_markup"]["inline_keyboard"]
        tr1_cb = res_kb[0][0]["callback_data"]
        tr2_cb = res_kb[1][0]["callback_data"]
        self.assertTrue(tr1_cb.startswith("tr:"))

        tg.sent_messages.clear()
        tg.updates = [
            {
                "update_id": 4,
                "callback_query": {
                    "id": "cq_tr1",
                    "data": tr1_cb,
                    "from": {"id": 2002, "username": "alice", "first_name": "Alice"},
                    "message": {"chat": {"id": 2002, "type": "private"}},
                },
            },
            # 重复点击同一个按钮被一次性 token 拦截
            {
                "update_id": 5,
                "callback_query": {
                    "id": "cq_tr1_dup",
                    "data": tr1_cb,
                    "from": {"id": 2002, "username": "alice", "first_name": "Alice"},
                    "message": {"chat": {"id": 2002, "type": "private"}},
                },
            },
            # 点击第二条资源触发普通用户每日 1 次上限拦截
            {
                "update_id": 6,
                "callback_query": {
                    "id": "cq_tr2_quota",
                    "data": tr2_cb,
                    "from": {"id": 2002, "username": "alice", "first_name": "Alice"},
                    "message": {"chat": {"id": 2002, "type": "private"}},
                },
            },
        ]
        engine.poll_updates_once()
        self.assertEqual(len(tgto.transfers), 1)
        self.assertEqual(tgto.transfers[0]["max_points"], 50)
        self.assertEqual(self.storage.get_stats()["transferred"], 1)
        # 管理员收到留痕简报
        self.assertTrue(any(m["chat_id"] == "1001" and "自主转存" in m["text"] for m in tg.sent_messages))
        self.assertTrue(any("已达上限" in c["text"] for c in tg.answered_callbacks))

        # 3. 整理入库后：群广播 + 私聊提醒转存者 2002（不重复发两条） + 自动广播给白名单其他用户 2003，且不打扰已有主程序通知的管理员 1001
        tg.sent_messages.clear()
        tg.sent_photos.clear()
        tgto.emby_should_fail = True
        tgto.organize_history = [
            normalize_ingest_item({"id": "old-1", "status": "success", "title": "旧片", "tmdb_id": 1}, "organize")
        ]
        self.assertEqual(engine.check_ingests(), 0)

        tgto.organize_history.insert(
            0,
            normalize_ingest_item(
                {
                    "id": "new-1",
                    "status": "success",
                    "title": "沙丘2",
                    "year": "2024",
                    "tmdb_id": 693134,
                    "source": "115网盘",
                    "size": "32.5G",
                },
                "organize",
            ),
        )
        self.assertEqual(engine.check_ingests(), 1)
        self.assertTrue(any(m["chat_id"] == "-100999999" and m["message_thread_id"] == 5 for m in tg.sent_messages))
        # 2002 只收到 1 条专属入库提醒（带海报），不重复收第 2 条
        self.assertEqual(len([p for p in tg.sent_photos if p["chat_id"] == "2002"]), 1)
        self.assertEqual(len([m for m in tg.sent_messages if m["chat_id"] == "2002"]), 0)
        # 2003 作为白名单普通用户也收到新片入库私聊广播
        self.assertTrue(any(m["chat_id"] == "2003" and "新片入库" in m["text"] and "32.5G" in m["text"] for m in tg.sent_messages))
        # 管理员 1001 默认不重复收（broadcast_to_admins=False）
        self.assertFalse(any(m["chat_id"] == "1001" for m in tg.sent_messages))
        self.assertEqual(self.storage.get_stats()["in_library"], 1)

    def test_ongoing_tv_notify_admin_and_mark_added_then_auto_ingest(self) -> None:
        tg = FakeTelegramClient()
        tgto = FakeTgtoClient()
        tgto.search_results = [
            {
                "source": "tmdb",
                "external_id": "108545",
                "tmdb_id": 108545,
                "media_type": "tv",
                "title": "连载新剧",
                "year": "2026",
                "rating": "8.6",
                "overview": "",
                "poster_url": "https://image.tmdb.org/t/p/w500/tv.jpg",
                "aliases": [],
                "in_emby": False,
            }
        ]
        tgto.details_by_id["108545"] = {"status": "Returning Series", "in_production": True, "overview": "热播连载"}
        config = BotConfig(
            admin_user_ids={"1001"},
            allowed_user_ids={"2002"},
            broadcast_chat_ids=["-100999999"],
            tgto_web_url="https://tgto.example.com",
        )
        engine = UserBotEngine(tg=tg, tgto=tgto, storage=self.storage, config=config, log=lambda _: None)

        # 1. 普通用户打开连载剧详情 -> 不能看到直搜按钮，只能提交求片通知管理员
        md_tok_user = self.storage.put_action("media_detail", "2002", tgto.search_results[0])
        md_tok_admin = self.storage.put_action("media_detail", "1001", tgto.search_results[0])
        tg.updates = [
            {
                "update_id": 20,
                "callback_query": {
                    "id": "cq_u_tv",
                    "data": f"md:{md_tok_user}",
                    "from": {"id": 2002, "username": "alice", "first_name": "Alice"},
                    "message": {"chat": {"id": 2002, "type": "private"}},
                },
            },
            {
                "update_id": 21,
                "callback_query": {
                    "id": "cq_a_tv",
                    "data": f"md:{md_tok_admin}",
                    "from": {"id": 1001, "username": "boss", "first_name": "Boss"},
                    "message": {"chat": {"id": 1001, "type": "private"}},
                },
            },
        ]
        engine.poll_updates_once()
        user_kb = tg.sent_photos[0]["reply_markup"]["inline_keyboard"]
        admin_kb = tg.sent_photos[1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(len(user_kb), 1)
        self.assertTrue(user_kb[0][0]["callback_data"].startswith("sub:"))
        self.assertTrue(any(row[0]["callback_data"].startswith("rs:") for row in admin_kb))

        # 2. 普通用户点提交求片 -> 通知管理员卡片包含“✅ 已添加（通知用户）”、“❌ 暂不收录”与网页直达链接
        sub_cb = user_kb[0][0]["callback_data"]
        tg.sent_messages.clear()
        tg.updates = [
            {
                "update_id": 22,
                "callback_query": {
                    "id": "cq_sub_tv",
                    "data": sub_cb,
                    "from": {"id": 2002, "username": "alice", "first_name": "Alice"},
                    "message": {"chat": {"id": 2002, "type": "private"}},
                },
            }
        ]
        engine.poll_updates_once()
        admin_card = [m for m in tg.sent_messages if m["chat_id"] == "1001"][0]
        card_kb = admin_card["reply_markup"]["inline_keyboard"]
        added_cb = card_kb[0][0]["callback_data"]
        self.assertTrue(added_cb.startswith("added:"))
        self.assertTrue(card_kb[0][1]["callback_data"].startswith("rj:"))
        self.assertEqual(card_kb[1][0]["url"], "https://tgto.example.com")

        # 3. 管理员点击“✅ 已添加（通知用户）” -> 状态变为 watching（非 in_library），私聊告知用户等待主程序入库
        tg.sent_messages.clear()
        tg.sent_photos.clear()
        tg.updates = [
            {
                "update_id": 23,
                "callback_query": {
                    "id": "cq_added",
                    "data": added_cb,
                    "from": {"id": 1001, "username": "boss", "first_name": "Boss"},
                    "message": {"chat": {"id": 1001, "type": "private"}},
                },
            }
        ]
        engine.poll_updates_once()
        self.assertEqual(self.storage.get_stats()["watching"], 1)
        self.assertEqual(self.storage.get_stats()["in_library"], 0)
        self.assertTrue(any(m["chat_id"] == "2002" and "管理员已添加" in m["text"] for m in tg.sent_messages))
        self.assertFalse(any(m["chat_id"] == "-100999999" for m in tg.sent_messages))

        # 4. 之后主程序 Emby 监测到真正入库 -> 自动群广播 + 自动私聊通知 2002 入库
        tg.sent_messages.clear()
        tg.sent_photos.clear()
        tgto.emby_latest = [
            normalize_ingest_item({"Id": "e-0", "Type": "Movie", "Name": "基线旧片", "ProviderIds": {"Tmdb": "1"}}, "emby")
        ]
        engine.check_ingests()
        tgto.emby_latest.insert(
            0,
            normalize_ingest_item(
                {
                    "Id": "e-1",
                    "Type": "Episode",
                    "SeriesName": "连载新剧",
                    "Name": "第一集",
                    "ParentIndexNumber": 1,
                    "IndexNumber": 1,
                    "ProviderIds": {"Tmdb": "108545"},
                },
                "emby",
            ),
        )
        self.assertEqual(engine.check_ingests(), 1)
        self.assertTrue(any(m["chat_id"] == "-100999999" and "S01E01" in m["text"] for m in tg.sent_messages))
        self.assertTrue(any(p["chat_id"] == "2002" and "已入库" in p["caption"] for p in tg.sent_photos))

    def test_strict_whitelist_blocks_unlisted_users_and_dynamic_allow_revoke(self) -> None:
        tg = FakeTelegramClient()
        tgto = FakeTgtoClient()
        tgto.search_results = [
            {
                "source": "tmdb",
                "external_id": "693134",
                "tmdb_id": 693134,
                "media_type": "movie",
                "title": "沙丘2",
                "year": "2024",
                "rating": "8.3",
                "overview": "",
                "poster_url": "",
                "aliases": [],
                "in_emby": False,
            }
        ]
        config = BotConfig(admin_user_ids={"1001"}, allowed_user_ids=set(), broadcast_chat_ids=[])
        engine = UserBotEngine(tg=tg, tgto=tgto, storage=self.storage, config=config, log=lambda _: None)

        sub_token = self.storage.put_action("subscribe", "3003", tgto.search_results[0])
        tg.updates = [
            {
                "update_id": 30,
                "message": {
                    "text": "沙丘2",
                    "chat": {"id": 3003, "type": "private"},
                    "from": {"id": 3003, "username": "stranger", "first_name": "Stranger"},
                },
            },
            {
                "update_id": 31,
                "callback_query": {
                    "id": "cq_stranger_sub",
                    "data": f"sub:{sub_token}",
                    "from": {"id": 3003, "username": "stranger", "first_name": "Stranger"},
                    "message": {"chat": {"id": 3003, "type": "private"}},
                },
            },
        ]
        engine.poll_updates_once()
        self.assertEqual(engine.metrics["searches"], 0)
        self.assertEqual(engine.metrics["subscriptions_created"], 0)

        # 申请白名单 -> 管理员同意 -> 允许搜片 -> 管理员撤销后立即失效
        tg.sent_messages.clear()
        tg.updates = [
            {
                "update_id": 32,
                "callback_query": {
                    "id": "cq_req",
                    "data": "reqacc:3003",
                    "from": {"id": 3003, "username": "stranger", "first_name": "Stranger"},
                    "message": {"chat": {"id": 3003, "type": "private"}},
                },
            }
        ]
        engine.poll_updates_once()
        allow_cb = [m for m in tg.sent_messages if m["chat_id"] == "1001"][0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        tg.updates = [
            {
                "update_id": 33,
                "callback_query": {
                    "id": "cq_wla",
                    "data": allow_cb,
                    "from": {"id": 1001, "username": "boss", "first_name": "Boss"},
                    "message": {"chat": {"id": 1001, "type": "private"}},
                },
            },
            {
                "update_id": 34,
                "message": {
                    "text": "沙丘2",
                    "chat": {"id": 3003, "type": "private"},
                    "from": {"id": 3003, "username": "stranger", "first_name": "Stranger"},
                },
            },
            {
                "update_id": 35,
                "message": {
                    "text": "/revoke 3003",
                    "chat": {"id": 1001, "type": "private"},
                    "from": {"id": 1001, "username": "boss", "first_name": "Boss"},
                },
            },
        ]
        engine.poll_updates_once()
        self.assertEqual(engine.metrics["searches"], 1)
        self.assertFalse(engine.is_allowed("3003"))

    def test_emby_existing_and_recent_transfer_show_clear_reminder_without_hard_block(self) -> None:
        tg = FakeTelegramClient()
        tgto = FakeTgtoClient()
        movie = {
            "source": "tmdb",
            "external_id": "693134",
            "tmdb_id": 693134,
            "media_type": "movie",
            "title": "沙丘2",
            "year": "2024",
            "rating": "8.3",
            "overview": "",
            "poster_url": "",
            "aliases": [],
            "in_emby": False,
        }
        tgto.details_by_id["693134"] = {"status": "Released", "release_date": "2024-02-27"}
        tgto.emby_cards["movie:693134"] = {"tmdb_id": 693134, "media_type": "movie", "in_emby": True}
        config = BotConfig(admin_user_ids={"1001"}, allowed_user_ids={"2002", "2003"}, broadcast_chat_ids=[])
        engine = UserBotEngine(tg=tg, tgto=tgto, storage=self.storage, config=config, log=lambda _: None)

        # 1. Emby 已有：卡片醒目标记“Emby 已入库”，但不硬拦截，仍允许普通用户按需搜资源或点反馈
        md_u = self.storage.put_action("media_detail", "2002", movie)
        tg.updates = [
            {
                "update_id": 40,
                "callback_query": {
                    "id": "cq_emby_u",
                    "data": f"md:{md_u}",
                    "from": {"id": 2002, "username": "alice", "first_name": "Alice"},
                    "message": {"chat": {"id": 2002, "type": "private"}},
                },
            }
        ]
        engine.poll_updates_once()
        self.assertIn("Emby 已入库", tg.sent_messages[0]["text"])
        u_kb = tg.sent_messages[0]["reply_markup"]["inline_keyboard"]
        self.assertTrue(any(btn["callback_data"].startswith("rs:") and "库内已有" in btn["text"] for row in u_kb for btn in row))
        self.assertTrue(any(btn["callback_data"].startswith("sub:") for row in u_kb for btn in row))

        # 2. Emby 暂无但他人刚转存：卡片标注“已有转存正在整理入库中”，同时提供“搭车提醒”与“仍要搜资源”
        tgto.emby_cards.clear()
        self.storage.create_subscription("2002", "alice", "2002", 693134, "movie", "沙丘2", "2024", status="transferred")
        tg.sent_messages.clear()
        md_u2 = self.storage.put_action("media_detail", "2003", movie)
        tg.updates = [
            {
                "update_id": 43,
                "callback_query": {
                    "id": "cq_u2_md",
                    "data": f"md:{md_u2}",
                    "from": {"id": 2003, "username": "bob", "first_name": "Bob"},
                    "message": {"chat": {"id": 2003, "type": "private"}},
                },
            }
        ]
        engine.poll_updates_once()
        self.assertIn("已有转存正在整理入库中", tg.sent_messages[0]["text"])
        u2_kb = tg.sent_messages[0]["reply_markup"]["inline_keyboard"]
        self.assertTrue(any(btn["callback_data"].startswith("rs:") for row in u2_kb for btn in row))
        piggy_cb = [btn["callback_data"] for row in u2_kb for btn in row if btn["callback_data"].startswith("piggy:")][0]

        tg.updates = [
            {
                "update_id": 44,
                "callback_query": {
                    "id": "cq_piggy",
                    "data": piggy_cb,
                    "from": {"id": 2003, "username": "bob", "first_name": "Bob"},
                    "message": {"chat": {"id": 2003, "type": "private"}},
                },
            }
        ]
        engine.poll_updates_once()
        self.assertEqual(len(self.storage.list_user_subscriptions("2003")), 1)

    def test_empty_input_and_invalid_credentials(self) -> None:
        import plugin as entry_mod

        with self.assertRaises(ValueError):
            entry_mod.run({"run_mode": "check"}, {"plugin_dir": str(PLUGIN_DIR), "data_dir": self._tmp.name})

    def test_manifest_json_is_valid(self) -> None:
        manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["id"], "tg-user-bot")
        self.assertEqual(manifest["schema_version"], 1)
        self.assertEqual(manifest["version"], "0.0.1")


if __name__ == "__main__":
    unittest.main()
