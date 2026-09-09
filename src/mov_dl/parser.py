"""解析采集 API 返回的 vod_play_url / vod_play_from 字段。

格式约定（与 MoonTVPlus 一致）：
- 多个播放源之间用 ``$$$`` 分隔
- 同一播放源内多个剧集用 ``#`` 分隔
- 每个剧集形如 ``标题$url``
"""
from __future__ import annotations

import re
from typing import Any

from mov_dl.models import Episode, PlaySource


def _split_episodes(block: str) -> list[Episode]:
    episodes: list[Episode] = []
    seen: set[str] = set()
    for idx, part in enumerate(block.split("#"), start=1):
        part = part.strip()
        if not part:
            continue
        if "$" in part:
            title, url = part.split("$", 1)
            title = title.strip()
            url = url.strip()
        else:
            title = ""
            url = part
        if not url:
            continue
        if url in seen:
            continue
        seen.add(url)
        episodes.append(Episode(title=title or f"第{idx}集", url=url))
    return episodes


def parse_play_sources(
    vod_play_from: str | None,
    vod_play_url: str | None,
    *,
    default_name: str = "线路",
) -> list[PlaySource]:
    """把 vod_play_from / vod_play_url 解析为播放源列表。"""
    if not vod_play_url:
        return []
    url_blocks = vod_play_url.split("$$$")
    from_blocks = (vod_play_from or "").split("$$$")
    sources: list[PlaySource] = []
    for i, block in enumerate(url_blocks):
        episodes = _split_episodes(block)
        if not episodes:
            continue
        name = (
            from_blocks[i].strip()
            if i < len(from_blocks) and from_blocks[i].strip()
            else f"{default_name}{i + 1}"
        )
        sources.append(PlaySource(name=name, episodes=episodes))
    return sources


def parse_video_play_sources(item: dict[str, Any]) -> list[PlaySource]:
    """从 API 返回条目中提取全部播放源，优先播放地址，其次下载地址。"""
    sources = parse_play_sources(
        item.get("vod_play_from"), item.get("vod_play_url"), default_name="线路"
    )
    if not sources:
        sources = parse_play_sources(
            item.get("vod_down_from"), item.get("vod_down_url"), default_name="下载"
        )
    return sources


_RESOLUTION_RE = re.compile(
    r"\b(4K|2160P|1440P|2K|1080P|720P|480P|360P|HD|BD|超清|高清|蓝光)\b",
    re.IGNORECASE,
)


def remarks_resolution(remarks: str | None) -> str:
    """从 vod_remarks（如 "HD中字"、"1080P"）中提取分辨率标签。"""
    if not remarks:
        return ""
    m = _RESOLUTION_RE.search(remarks)
    return m.group(1).upper() if m else ""
