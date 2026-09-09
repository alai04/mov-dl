"""数据模型。"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Episode:
    """一个剧集/片段。"""

    title: str
    url: str


@dataclass
class PlaySource:
    """一个播放源（线路），包含若干剧集。"""

    name: str
    episodes: list[Episode] = field(default_factory=list)


@dataclass
class Video:
    """一条搜索结果（或详情）。"""

    vod_id: str
    title: str
    site_key: str
    site_name: str
    type_name: str = ""
    year: str = ""
    area: str = ""
    remarks: str = ""
    play_sources: list[PlaySource] = field(default_factory=list)

    @property
    def episode_count(self) -> int:
        return max((len(s.episodes) for s in self.play_sources), default=0)
