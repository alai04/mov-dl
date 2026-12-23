"""HTTP 客户端：封装采集 API 的搜索与详情请求。"""
from __future__ import annotations

from typing import Any
from urllib.parse import quote

from curl_cffi import requests as creq

from mov_dl.config import ApiSite
from mov_dl.models import Video
from mov_dl.parser import parse_video_play_sources

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)


def default_headers(referer: str | None = None) -> dict[str, str]:
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if referer:
        headers["Referer"] = referer
    return headers


def make_client(timeout: float = 10.0, referer: str | None = None) -> creq.AsyncSession:
    return creq.AsyncSession(
        headers=default_headers(referer),
        timeout=timeout,
        verify=False,
        allow_redirects=True,
    )


def _clean(text: Any) -> str:
    if text is None:
        return ""
    return " ".join(str(text).split())


def _video_from_item(item: dict[str, Any], site: ApiSite) -> Video:
    return Video(
        vod_id=str(item.get("vod_id") or ""),
        title=_clean(item.get("vod_name")),
        site_key=site.key,
        site_name=site.name,
        type_name=_clean(item.get("type_name")),
        year=_clean(item.get("vod_year")),
        area=_clean(item.get("vod_area")),
        remarks=_clean(item.get("vod_remarks")),
        play_sources=parse_video_play_sources(item),
    )


async def _fetch_json(client: creq.AsyncSession, url: str) -> dict[str, Any] | None:
    try:
        resp = await client.get(url)
    except Exception:  # noqa: BLE001
        return None
    if resp.status_code >= 400:
        return None
    try:
        data = resp.json()
    except Exception:
        return None
    return data if isinstance(data, dict) else None


async def search_site(
    site: ApiSite, keyword: str, client: creq.AsyncSession
) -> list[Video]:
    """搜索单个站点，优先 ``ac=videolist``（结果带播放地址），失败回退 ``ac=list``。"""
    wd = quote(keyword)
    for ac in ("videolist", "list"):
        url = f"{site.api}?ac={ac}&wd={wd}"
        data = await _fetch_json(client, url)
        if data is None:
            continue
        items = data.get("list")
        if isinstance(items, list) and items:
            return [
                _video_from_item(it, site)
                for it in items
                if isinstance(it, dict) and it.get("vod_name")
            ]
        # 空结果或格式异常，尝试下一个 ac
    return []


async def get_detail(
    site: ApiSite, vod_id: str, client: creq.AsyncSession
) -> Video | None:
    """获取指定 vod_id 的详情（含完整播放地址）。"""
    vid = quote(vod_id)
    for ac in ("detail", "videolist"):
        url = f"{site.api}?ac={ac}&ids={vid}"
        data = await _fetch_json(client, url)
        if data is None:
            continue
        items = data.get("list")
        if not isinstance(items, list) or not items:
            continue
        for it in items:
            if isinstance(it, dict) and str(it.get("vod_id")) == vod_id:
                return _video_from_item(it, site)
        it = items[0]
        if isinstance(it, dict):
            return _video_from_item(it, site)
    return None
