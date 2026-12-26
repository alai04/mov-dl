"""配置文件加载。

读取 config.json，解析其中列出的 api_site（聚合视频源）。

查找顺序（可通过 -c/--config 显式指定）：
1. 当前目录下的 config.json
2. 项目根目录下的 config.json
3. ~/.config/mov-dl/config.json
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ApiSite:
    """一个聚合视频源。"""

    key: str
    name: str
    api: str  # 采集接口地址，形如 http://xxx/api.php/provide/vod
    detail: str | None = None  # 站点主页（可用作下载 Referer）


@dataclass(frozen=True)
class Config:
    api_sites: list[ApiSite] = field(default_factory=list)
    cache_time: int = 7200
    download_dir: Path = field(default_factory=lambda: Path("downloads"))
    format: str = "mp4"  # 下载产物封装格式：mp4（默认，ffmpeg 转封装）或 ts（直接保存分片合并的 .ts）

    def site_by_key(self, key: str) -> ApiSite | None:
        for site in self.api_sites:
            if site.key == key:
                return site
        return None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Config":
        sites: list[ApiSite] = []
        api_site = data.get("api_site") or {}
        for key, value in api_site.items():
            if not isinstance(value, dict):
                continue
            api = str(value.get("api") or "").strip()
            if not api:
                continue
            sites.append(
                ApiSite(
                    key=str(key),
                    name=str(value.get("name") or key),
                    api=api,
                    detail=str(value.get("detail") or "").strip() or None,
                )
            )
        download_dir = Path(str(data.get("download_dir") or "downloads")).expanduser()
        fmt = str(data.get("format") or "mp4").lower()
        if fmt not in ("mp4", "ts"):
            fmt = "mp4"
        return cls(
            api_sites=sites,
            cache_time=int(data.get("cache_time") or 7200),
            download_dir=download_dir,
            format=fmt,
        )


_DEFAULT_PATHS = (
    Path("config.json"),
    Path(__file__).resolve().parent.parent.parent / "config.json",
    Path.home() / ".config" / "mov-dl" / "config.json",
)


def find_config(explicit: Path | None = None) -> Path:
    if explicit is not None:
        if not explicit.is_file():
            raise FileNotFoundError(f"配置文件不存在: {explicit}")
        return explicit
    for path in _DEFAULT_PATHS:
        if path.is_file():
            return path
    raise FileNotFoundError("未找到 config.json，请通过 -c/--config 指定路径")


def load_config(explicit: Path | None = None) -> Config:
    path = find_config(explicit)
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    return Config.from_dict(data)
