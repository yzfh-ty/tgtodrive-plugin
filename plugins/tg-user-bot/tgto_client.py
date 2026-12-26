"""TgtoDrive OpenAPI 客户端与防抖、兼容解析工具。"""
from __future__ import annotations

import datetime
import re
import time
from typing import Any

import requests

from tg_api import redact_secrets

TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/w500"
_NON_WORD_RE = re.compile(r"[\s\-_.:：·,，!！?？()（）\[\]【】'\"《》]+")


class TgtoAPIError(RuntimeError):
    """TgtoDrive OpenAPI 调用异常。"""

    def __init__(self, message: str, status_code: int | None = None, code: str = ""):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def normalize_title(title: str) -> str:
    """归一化标题，便于 Emby / 整理历史与订阅记录匹配去重。"""
    if not title:
        return ""
    cleaned = _NON_WORD_RE.sub("", str(title).strip().lower())
    return cleaned


def _pick_first(obj: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        val = obj.get(key)
        if val is not None and val != "":
            return val
    return default


def _to_int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        text = str(value).strip()
        if not text:
            return None
        return int(float(text))
    except (ValueError, TypeError):
        return None


def _extract_year(obj: dict[str, Any]) -> str:
    direct = _pick_first(obj, "year", "ProductionYear", "release_year")
    if direct is not None:
        m = re.search(r"\b(19\d{2}|20\d{2})\b", str(direct))
        if m:
            return m.group(1)
    for key in ("release_date", "first_air_date", "air_date", "PremiereDate", "date"):
        val = obj.get(key)
        if val:
            m = re.search(r"\b(19\d{2}|20\d{2})\b", str(val))
            if m:
                return m.group(1)
    return ""


def _normalize_media_type(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if text in ("tv", "series", "show", "episode", "season", "电视剧", "剧集", "动漫", "动画", "综艺"):
        return "tv"
    if text in ("movie", "film", "电影"):
        return "movie"
    if text in ("person", "actor", "演员"):
        return "person"
    return "movie"


def _normalize_poster(raw: Any) -> str:
    if not raw:
        return ""
    text = str(raw).strip()
    if text.startswith("https://") or text.startswith("http://"):
        return text
    if text.startswith("/") and (text.endswith(".jpg") or text.endswith(".png") or text.endswith(".webp")):
        return TMDB_IMAGE_BASE + text
    return ""


def _extract_list_from_payload(payload: Any, candidate_keys: tuple[str, ...]) -> list[dict[str, Any]]:
    """兼容不同接口的列表包裹形态（直接数组 / data.items / records / list 等）。"""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    for key in candidate_keys:
        val = payload.get(key)
        if isinstance(val, list):
            return [item for item in val if isinstance(item, dict)]
    data = payload.get("data")
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in candidate_keys:
            val = data.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
    return []


_COMPLETED_STATUSES = {
    "ended", "canceled", "cancelled", "finished", "completed",
    "已完结", "完结", "已结束", "已取消",
}
_ONGOING_STATUSES = {
    "returning series", "in production", "planned", "pilot", "rumored", "post production",
    "连载中", "更新中", "制作中", "筹备中", "未播出", "未上映", "即将上映",
}
_RELEASED_MOVIE_STATUSES = {"released", "已上映", "已发行"}


def evaluate_completion_status(item: dict[str, Any], details: dict[str, Any] | None = None) -> tuple[bool, str]:
    """判定作品是否属于“已上映电影”或“已完结剧集”，返回 (是否已完结可直搜, 状态文案)。"""
    merged: dict[str, Any] = {}
    if isinstance(item, dict):
        merged.update(item)
    if isinstance(details, dict):
        # 兼容 details 包在 details["media"] / details["tmdb"] / 顶层
        for nested_key in ("media", "tmdb", "detail", "info"):
            nested = details.get(nested_key)
            if isinstance(nested, dict):
                merged.update(nested)
        merged.update(details)

    media_type = _normalize_media_type(_pick_first(merged, "media_type", "entity_type", "type", default="movie"))
    raw_status = str(
        _pick_first(merged, "status", "tmdb_status", "media_status", "status_text", "air_status", default="")
    ).strip()
    status_lower = raw_status.lower()
    today_str = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d")

    if media_type == "movie":
        if status_lower in _ONGOING_STATUSES:
            return False, "未上映"
        release_date = str(_pick_first(merged, "release_date", "premiere_date", "PremiereDate", default="")).strip()[:10]
        if re.match(r"^\d{4}-\d{2}-\d{2}$", release_date):
            if release_date > today_str:
                return False, f"未上映 ({release_date})"
            return True, "已上映"
        if status_lower in _RELEASED_MOVIE_STATUSES:
            return True, "已上映"
        year = _extract_year(merged)
        if year and year.isdigit():
            cur_year = int(today_str[:4])
            if int(year) > cur_year:
                return False, f"未上映 ({year})"
            return True, "已上映"
        return False, "上映状态未知"

    # 剧集/动漫判定
    if merged.get("is_completed") is True or merged.get("completed") is True or merged.get("ended") is True:
        return True, "已完结"
    if status_lower in _COMPLETED_STATUSES:
        return True, "已完结"
    if status_lower in _ONGOING_STATUSES:
        return False, "连载中"
    in_prod = merged.get("in_production")
    if in_prod is False:
        # 非制作中且无未播出/筹备中标记，视为已完结
        return True, "已完结"
    if in_prod is True:
        return False, "连载中"
    return False, "连载/状态未知"


def normalize_search_item(raw: dict[str, Any]) -> dict[str, Any] | None:
    """将 /api/media/search 返回条目标准化为统一结构。"""
    media_type = _normalize_media_type(_pick_first(raw, "media_type", "entity_type", "type", "Type"))
    if media_type == "person":
        return None
    title = str(_pick_first(raw, "title", "name", "Title", "Name", "original_title", "original_name", default="")).strip()
    if not title:
        return None
    tmdb_id = _to_int_or_none(_pick_first(raw, "tmdb_id", "TmdbId", "external_id", "id"))
    if tmdb_id is None and isinstance(raw.get("provider_ids"), dict):
        tmdb_id = _to_int_or_none(_pick_first(raw["provider_ids"], "Tmdb", "tmdb"))
    source = str(_pick_first(raw, "source", default="tmdb")).strip().lower() or "tmdb"
    external_id = str(_pick_first(raw, "external_id", "id", "tmdb_id", default=tmdb_id or "")).strip()
    rating = _pick_first(raw, "vote_average", "rating", "score")
    rating_str = ""
    if rating is not None:
        try:
            r_val = float(rating)
            if r_val > 0:
                rating_str = f"{r_val:.1f}"
        except (ValueError, TypeError):
            pass

    aliases: list[str] = []
    for key in ("original_title", "original_name", "aliases", "aka"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip() and val.strip() != title:
            aliases.append(val.strip())
        elif isinstance(val, list):
            for x in val:
                if isinstance(x, str) and x.strip() and x.strip() != title:
                    aliases.append(x.strip())

    return {
        "source": source,
        "external_id": external_id,
        "tmdb_id": tmdb_id,
        "media_type": media_type,
        "title": title,
        "year": _extract_year(raw),
        "rating": rating_str,
        "overview": str(_pick_first(raw, "overview", "summary", "description", default="")).strip(),
        "poster_url": _normalize_poster(_pick_first(raw, "poster_url", "poster_path", "poster", "image_url", "cover")),
        "aliases": list(dict.fromkeys(aliases))[:10],
        "in_emby": bool(raw.get("in_emby") or raw.get("in_library")),
    }


def normalize_ingest_item(raw: dict[str, Any], origin: str) -> dict[str, Any] | None:
    """将 /api/emby/latest 或 /api/organize-history 单条记录标准化。"""
    if origin == "organize":
        status_raw = str(_pick_first(raw, "status", "result", "state", default="")).strip().lower()
        if status_raw and status_raw not in ("success", "ok", "succeeded", "completed", "done", "成功", "已整理"):
            return None
        category = str(_pick_first(raw, "category", "media_type", "type", "biz_type", default="")).strip().lower()
        if category in ("music", "audio", "音乐"):
            return None

    provider_ids = raw.get("ProviderIds") or raw.get("provider_ids") or {}
    tmdb_id = _to_int_or_none(
        _pick_first(raw, "tmdb_id", "TmdbId", "series_tmdb_id")
        or (provider_ids.get("Tmdb") if isinstance(provider_ids, dict) else None)
        or (provider_ids.get("tmdb") if isinstance(provider_ids, dict) else None)
    )

    series_name = str(_pick_first(raw, "SeriesName", "series_name", "show_name", default="")).strip()
    item_name = str(
        _pick_first(
            raw,
            "media_title",
            "tmdb_title",
            "title",
            "Name",
            "name",
            "target_name",
            "dest_name",
            "filename",
            default="",
        )
    ).strip()

    raw_type = _pick_first(raw, "Type", "media_type", "entity_type", "type", "category", default="")
    media_type = _normalize_media_type(raw_type)
    if series_name and str(raw_type).lower() in ("episode", "season", "tv", ""):
        media_type = "tv"

    display_title = series_name or item_name
    if not display_title:
        return None

    episode_title = item_name if (series_name and item_name and item_name != series_name) else ""
    season = _to_int_or_none(_pick_first(raw, "ParentIndexNumber", "season", "season_number"))
    episode = _to_int_or_none(_pick_first(raw, "IndexNumber", "episode", "episode_number"))
    year = _extract_year(raw)
    created_at = str(
        _pick_first(
            raw,
            "DateCreated",
            "date_created",
            "created_at",
            "organized_at",
            "updated_at",
            "timestamp",
            "time",
            default="",
        )
    ).strip()
    raw_id = str(_pick_first(raw, "Id", "id", "item_id", "record_id", "SeriesId", default="")).strip()
    poster_url = _normalize_poster(
        _pick_first(raw, "poster_url", "poster_path", "poster", "backdrop_url", "image_url", "thumb_url")
    )
    cloud_source = str(_pick_first(raw, "source", "cloud_source", "provider", "drive", default="")).strip()
    category_label = str(_pick_first(raw, "category_path", "category_name", "library_name", "category", default="")).strip()
    quality_label = str(_pick_first(raw, "resolution", "quality", "edition", "version", default="")).strip()
    size_label = str(_pick_first(raw, "size_text", "file_size_text", "size", "total_size", default="")).strip()
    release_group = str(_pick_first(raw, "release_group", "group_name", "group", default="")).strip()

    title_fingerprint = f"title:{media_type}:{normalize_title(display_title)}:{year}:s{season or 0}:e{episode or 0}"
    if tmdb_id is not None:
        fingerprint = f"tmdb:{media_type}:{tmdb_id}:s{season or 0}:e{episode or 0}"
    else:
        fingerprint = title_fingerprint

    unique_key = f"{origin}:{raw_id}" if raw_id else f"{origin}:{fingerprint}"
    return {
        "origin": origin,
        "unique_key": unique_key,
        "fingerprint": fingerprint,
        "title_fingerprint": title_fingerprint,
        "raw_id": raw_id,
        "tmdb_id": tmdb_id,
        "media_type": media_type,
        "title": display_title,
        "episode_title": episode_title,
        "year": year,
        "season": season,
        "episode": episode,
        "created_at": created_at,
        "poster_url": poster_url,
        "source_label": cloud_source or ("Emby 媒体库" if origin == "emby" else "网盘整理入库"),
        "category_label": category_label,
        "quality_label": quality_label,
        "size_label": size_label,
        "release_group": release_group,
    }


class TgtoDriveClient:
    """TgtoDrive OpenAPI 客户端。"""

    def __init__(
        self,
        base_url: str,
        token: str,
        connect_timeout: float = 5.0,
        read_timeout: float = 30.0,
    ) -> None:
        cleaned_url = (base_url or "").strip().rstrip("/")
        cleaned_token = (token or "").strip()
        if not cleaned_url:
            raise ValueError("请配置 TGTO_OPENAPI_BASE_URL 环境变量或填写 TgtoDrive 服务地址")
        if not cleaned_token:
            raise ValueError("请配置 TGTO_OPENAPI_TOKEN 环境变量或填写 OpenAPI 访问令牌")
        self._base_url = cleaned_url
        self._token = cleaned_token
        self._timeout = (max(2.0, float(connect_timeout)), max(5.0, float(read_timeout)))
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {cleaned_token}",
                "Accept": "application/json",
            }
        )

    def close(self) -> None:
        self._session.close()

    def _request_json(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        retry_readonly: bool = True,
        read_timeout: float | None = None,
    ) -> Any:
        url = f"{self._base_url}{path}"
        timeout = (self._timeout[0], read_timeout if read_timeout is not None else self._timeout[1])
        is_readonly = method.upper() == "GET" or path in (
            "/api/media/emby/cards",
            "/api/media/resources/search",
        )
        attempts = 2 if (retry_readonly and is_readonly) else 1

        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                resp = self._session.request(
                    method=method.upper(),
                    url=url,
                    params=params,
                    json=json_body,
                    timeout=timeout,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                last_exc = exc
                if attempt + 1 < attempts:
                    time.sleep(1.5)
                    continue
                raise TgtoAPIError(
                    f"连接 TgtoDrive 接口失败（{method.upper()} {path}）：{redact_secrets(str(exc), (self._token,))}"
                ) from None

            if resp.status_code == 503:
                try:
                    err_payload = resp.json()
                except ValueError:
                    err_payload = {}
                err_code = str(err_payload.get("code") or "") if isinstance(err_payload, dict) else ""
                if err_code == "session_persistence_failed":
                    raise TgtoAPIError(
                        "服务端返回 session_persistence_failed（操作可能已执行，请先核对结果，不要自动重试）",
                        status_code=503,
                        code=err_code,
                    )
                if attempt + 1 < attempts:
                    time.sleep(2.0)
                    continue

            if resp.status_code in (502, 504) and attempt + 1 < attempts:
                time.sleep(2.0)
                continue

            content_type = (resp.headers.get("Content-Type") or "").lower()
            if "json" not in content_type:
                if not 200 <= resp.status_code < 300:
                    raise TgtoAPIError(
                        f"TgtoDrive 接口错误（{method.upper()} {path}，HTTP {resp.status_code}）",
                        status_code=resp.status_code,
                    )
                raise TgtoAPIError(
                    f"TgtoDrive 接口返回非 JSON 内容（{method.upper()} {path}，Content-Type={content_type or 'unknown'}）",
                    status_code=resp.status_code,
                )

            try:
                payload = resp.json()
            except ValueError:
                raise TgtoAPIError(
                    f"TgtoDrive 接口 JSON 解析失败（{method.upper()} {path}，HTTP {resp.status_code}）",
                    status_code=resp.status_code,
                ) from None

            if not 200 <= resp.status_code < 300:
                msg = ""
                code = ""
                if isinstance(payload, dict):
                    msg = str(payload.get("error") or payload.get("message") or payload.get("detail") or "")
                    code = str(payload.get("code") or "")
                raise TgtoAPIError(
                    f"TgtoDrive 接口失败（{method.upper()} {path}，HTTP {resp.status_code}）：{redact_secrets(msg or '请求被拒绝', (self._token,))}",
                    status_code=resp.status_code,
                    code=code,
                )

            if isinstance(payload, dict) and payload.get("success") is False:
                msg = str(payload.get("error") or payload.get("message") or "业务返回失败")
                code = str(payload.get("code") or "")
                raise TgtoAPIError(
                    f"TgtoDrive 业务失败（{path}）：{redact_secrets(msg, (self._token,))}",
                    status_code=resp.status_code,
                    code=code,
                )
            return payload

        raise TgtoAPIError(
            f"TgtoDrive 接口请求失败（{method.upper()} {path}）：{redact_secrets(str(last_exc), (self._token,))}"
        )

    def get_capabilities(self) -> dict[str, Any]:
        payload = self._request_json("GET", "/api/media/capabilities")
        if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
            return payload["data"]
        return payload if isinstance(payload, dict) else {}

    def get_providers(self) -> dict[str, Any]:
        payload = self._request_json("GET", "/api/media/providers")
        if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
            return payload["data"]
        return payload if isinstance(payload, dict) else {}

    def search_media(self, query: str, media_type: str = "", page: int = 1) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"q": query.strip(), "page": str(max(1, int(page)))}
        if media_type in ("movie", "tv"):
            params["media_type"] = media_type
        payload = self._request_json("GET", "/api/media/search", params=params)
        raw_items = _extract_list_from_payload(payload, ("items", "results", "list", "movies", "shows"))
        results: list[dict[str, Any]] = []
        for raw in raw_items:
            item = normalize_search_item(raw)
            if item:
                results.append(item)
        return results

    def get_media_details(self, source: str, entity_type: str, external_id: str) -> dict[str, Any]:
        payload = self._request_json(
            "GET",
            f"/api/media/details/{source}/{entity_type}/{external_id}",
        )
        if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
            return payload["data"]
        return payload if isinstance(payload, dict) else {}

    def check_emby_cards(self, items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """批量查询影视条目的 Emby 入库状态，返回按 `media_type:tmdb_id` 索引的结果。"""
        request_items: list[dict[str, Any]] = []
        for item in items:
            tmdb_id = item.get("tmdb_id")
            if tmdb_id is None:
                continue
            request_items.append(
                {
                    "tmdb_id": int(tmdb_id),
                    "media_type": item.get("media_type", "movie"),
                    "title": item.get("title", ""),
                    "year": item.get("year", ""),
                }
            )
        if not request_items:
            return {}
        try:
            payload = self._request_json("POST", "/api/media/emby/cards", json_body={"items": request_items})
        except TgtoAPIError:
            return {}

        mapping: dict[str, dict[str, Any]] = {}
        data = payload.get("data") if isinstance(payload, dict) else payload
        if isinstance(data, dict):
            cards = data.get("cards") or data.get("items") or data.get("map") or data
            if isinstance(cards, dict):
                for key, val in cards.items():
                    if isinstance(val, dict):
                        mapping[str(key)] = val
            elif isinstance(cards, list):
                for entry in cards:
                    if not isinstance(entry, dict):
                        continue
                    tid = _to_int_or_none(_pick_first(entry, "tmdb_id", "id"))
                    mtype = _normalize_media_type(_pick_first(entry, "media_type", "type", default="movie"))
                    if tid is not None:
                        mapping[f"{mtype}:{tid}"] = entry
                        mapping[str(tid)] = entry
        elif isinstance(data, list):
            for entry in data:
                if not isinstance(entry, dict):
                    continue
                tid = _to_int_or_none(_pick_first(entry, "tmdb_id", "id"))
                mtype = _normalize_media_type(_pick_first(entry, "media_type", "type", default="movie"))
                if tid is not None:
                    mapping[f"{mtype}:{tid}"] = entry
                    mapping[str(tid)] = entry
        return mapping

    @staticmethod
    def get_emby_card_status(card: dict[str, Any] | None) -> str:
        """返回 Emby 入库状态：'full'（已入库）、'partial'（部分入库/可能缺集）或 'none'（未入库）。"""
        if not isinstance(card, dict):
            return "none"
        status = str(card.get("status") or "").strip().lower()
        missing = _to_int_or_none(_pick_first(card, "missing_episodes", "missing_count", "gap_count"))
        if status == "partial" or (missing is not None and missing > 0 and TgtoDriveClient.is_card_in_emby(card)):
            return "partial"
        if TgtoDriveClient.is_card_in_emby(card):
            return "full"
        return "none"

    @staticmethod
    def is_card_in_emby(card: dict[str, Any] | None) -> bool:
        if not isinstance(card, dict):
            return False
        for key in ("in_emby", "in_library", "exists", "available", "matched"):
            val = card.get(key)
            if isinstance(val, bool) and val:
                return True
        status = str(card.get("status") or "").strip().lower()
        if status in ("in_library", "available", "exists", "matched", "partial", "completed"):
            return True
        if card.get("emby_item_id") or card.get("item_id"):
            return True
        count = _to_int_or_none(_pick_first(card, "episode_count", "available_episodes", "count"))
        return bool(count and count > 0)

    def search_resources(
        self,
        title: str,
        media_type: str = "movie",
        tmdb_id: int | None = None,
        year: str = "",
        aliases: list[str] | None = None,
        season: int | None = None,
        episode: int | None = None,
        provider: str = "",
        sources: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        body: dict[str, Any] = {
            "title": title[:240],
            "media_type": "tv" if media_type == "tv" else "movie",
        }
        if tmdb_id is not None:
            body["tmdb_id"] = int(tmdb_id)
        if year:
            body["year"] = str(year)[:4]
        if aliases:
            body["aliases"] = [a for a in aliases[:10] if isinstance(a, str) and a.strip()]
        if season is not None:
            body["season"] = int(season)
        if episode is not None:
            body["episode"] = int(episode)
        if provider in ("115", "123", "guangya"):
            body["provider"] = provider
        if sources:
            body["sources"] = sources

        payload = self._request_json(
            "POST",
            "/api/media/resources/search",
            json_body=body,
            read_timeout=45.0,
        )
        data = payload.get("data") if isinstance(payload, dict) else {}
        if not isinstance(data, dict):
            data = {}
        items = data.get("items") if isinstance(data.get("items"), list) else []
        errors = data.get("errors") if isinstance(data.get("errors"), list) else []
        return (
            [x for x in items if isinstance(x, dict)],
            [e for e in errors if isinstance(e, dict)],
        )

    def transfer_resource(
        self,
        source: str,
        provider: str,
        share_url: str = "",
        slug: str = "",
        max_points: int | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "source": source,
            "provider": provider,
        }
        if source == "re0" and slug:
            body["slug"] = slug
            if max_points is not None and max_points >= 0:
                body["enforce_points_limit"] = True
                body["max_points"] = int(max_points)
        else:
            body["share_url"] = share_url
        payload = self._request_json(
            "POST",
            "/api/media/resources/transfer",
            json_body=body,
            retry_readonly=False,
            read_timeout=45.0,
        )
        return payload if isinstance(payload, dict) else {}

    def offline_resource(self, source: str, provider: str, link: str) -> dict[str, Any]:
        body = {
            "source": source,
            "provider": provider,
            "link": link,
        }
        payload = self._request_json(
            "POST",
            "/api/media/resources/offline",
            json_body=body,
            retry_readonly=False,
            read_timeout=45.0,
        )
        return payload if isinstance(payload, dict) else {}

    def get_emby_latest(self, limit: int = 25) -> list[dict[str, Any]]:
        payload = self._request_json("GET", "/api/emby/latest", params={"limit": str(max(1, min(limit, 100)))})
        raw_items = _extract_list_from_payload(payload, ("items", "latest", "records", "list", "results"))
        out: list[dict[str, Any]] = []
        for raw in raw_items:
            item = normalize_ingest_item(raw, origin="emby")
            if item:
                out.append(item)
        return out

    def get_organize_history(self, limit: int = 25) -> list[dict[str, Any]]:
        payload = self._request_json(
            "GET",
            "/api/organize-history",
            params={"page": 1, "limit": max(1, min(limit, 100)), "defer_total": 1},
        )
        raw_items = _extract_list_from_payload(payload, ("items", "records", "list", "history", "results"))
        out: list[dict[str, Any]] = []
        for raw in raw_items:
            item = normalize_ingest_item(raw, origin="organize")
            if item:
                out.append(item)
        return out
