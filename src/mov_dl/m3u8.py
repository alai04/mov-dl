"""M3U8 播放列表解析。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urljoin


def _attr(line: str, name: str) -> str:
    # 属性前可为行首、标签冒号（首个属性）或逗号（后续属性）
    m = re.search(rf'(?:^|[:,]){name}=("?)([^",]*)\1', line)
    return m.group(2) if m else ""


def _parse_iv(iv: str) -> bytes | None:
    iv = iv.strip()
    if not iv:
        return None
    if iv.lower().startswith("0x"):
        iv = iv[2:]
    try:
        return bytes.fromhex(iv)
    except ValueError:
        return None


@dataclass
class Stream:
    url: str
    bandwidth: int = 0
    resolution: str = ""
    name: str = ""


@dataclass
class Key:
    method: str = ""
    uri: str = ""
    iv: bytes | None = None

    @property
    def is_encrypted(self) -> bool:
        return bool(self.method and self.method.upper() != "NONE" and self.uri)


@dataclass
class MediaPlaylist:
    segments: list[str] = field(default_factory=list)
    # 每个分片对应的密钥（与 segments 一一对应；None 表示未加密）
    keys: list[Key | None] = field(default_factory=list)
    has_map: bool = False
    has_byte_range: bool = False
    media_sequence: int = 0
    target_duration: float = 0.0


def is_master(content: str) -> bool:
    return "#EXT-X-STREAM-INF" in content


def parse_master(content: str, base_url: str) -> list[Stream]:
    streams: list[Stream] = []
    lines = content.splitlines()
    for i, line in enumerate(lines):
        line = line.strip()
        if line.startswith("#EXT-X-STREAM-INF:"):
            bw = _attr(line, "BANDWIDTH")
            res = _attr(line, "RESOLUTION")
            name = _attr(line, "NAME")
            for j in range(i + 1, len(lines)):
                nxt = lines[j].strip()
                if nxt and not nxt.startswith("#"):
                    streams.append(
                        Stream(
                            url=urljoin(base_url, nxt),
                            bandwidth=int(bw) if bw.isdigit() else 0,
                            resolution=res,
                            name=name,
                        )
                    )
                    break
    return streams


def parse_session_key(content: str, base_url: str) -> Key | None:
    """解析主播放列表中的 ``#EXT-X-SESSION-KEY``（作用于其下所有媒体播放列表）。"""
    for line in content.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-SESSION-KEY:"):
            method = _attr(line, "METHOD")
            uri = _attr(line, "URI")
            iv = _parse_iv(_attr(line, "IV"))
            return Key(
                method=method,
                uri=urljoin(base_url, uri) if uri else "",
                iv=iv,
            )
    return None


def parse_media(content: str, base_url: str) -> MediaPlaylist:
    playlist = MediaPlaylist()
    current_key: Key | None = None
    for line in content.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-KEY:"):
            method = _attr(line, "METHOD")
            if method and method.upper() != "NONE":
                uri = _attr(line, "URI")
                iv = _parse_iv(_attr(line, "IV"))
                current_key = Key(
                    method=method,
                    uri=urljoin(base_url, uri) if uri else "",
                    iv=iv,
                )
            else:
                current_key = None
        elif line.startswith("#EXT-X-MAP"):
            playlist.has_map = True
        elif line.startswith("#EXT-X-BYTERANGE"):
            playlist.has_byte_range = True
        elif line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                playlist.media_sequence = int(line.split(":", 1)[1])
            except ValueError:
                pass
        elif line.startswith("#EXT-X-TARGETDURATION:"):
            try:
                playlist.target_duration = float(line.split(":", 1)[1])
            except ValueError:
                pass
        elif not line.startswith("#"):
            playlist.segments.append(urljoin(base_url, line))
            playlist.keys.append(current_key)
    return playlist


def best_stream(streams: list[Stream]) -> Stream | None:
    def sort_key(s: Stream) -> tuple[int, int]:
        height = 0
        if "x" in s.resolution.lower():
            try:
                height = int(s.resolution.lower().split("x", 1)[1])
            except ValueError:
                height = 0
        return (height, s.bandwidth)

    if not streams:
        return None
    return max(streams, key=sort_key)


def resolution_label(resolution: str) -> str:
    """把 "1920x1032" 之类的分辨率映射为常见标签（1080P/720P/4K...）。"""
    if not resolution or "x" not in resolution.lower():
        return ""
    try:
        _, h = resolution.lower().split("x", 1)
        height = int(h)
    except ValueError:
        return resolution
    if height >= 2000:
        return "4K"
    if height >= 1400:
        return "2K"
    if height >= 1000:  # 1080p 内容常见 1080/1072/1032 等裁剪高度
        return "1080P"
    if height >= 700:
        return "720P"
    if height >= 460:
        return "480P"
    if height >= 320:
        return "360P"
    return f"{height}P"


def segment_kind(url: str) -> str:
    """判断分片类型：ts / fmp4 / unknown。"""
    path = url.split("?")[0].lower()
    if path.endswith((".ts", ".m2ts")):
        return "ts"
    if path.endswith((".m4s", ".mp4", ".m4v", ".mov", ".flv", ".mkv", ".avi", ".webm")):
        return "fmp4"
    return "unknown"


# 广告分片关键字（参照 MoonTVPlus 默认去广告规则）
AD_KEYWORDS = (
    "sponsor",
    "/ad/",
    "/ads/",
    "advert",
    "advertisement",
    "/adjump",
    "redtraffic",
)


def filter_ads(content: str) -> str:
    """过滤 m3u8 中的广告片断（参照 MoonTVPlus 默认规则）。

    - 删除 ``#EXT-X-DISCONTINUITY`` 标记行；
    - 删除 ``#EXTINF`` 行及其紧随的分片地址行（当分片地址命中广告关键字时）。
    """
    if not content:
        return content
    lines = content.splitlines()
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if "#EXT-X-DISCONTINUITY" in line:
            i += 1
            continue
        if "#EXTINF:" in line and i + 1 < n:
            nxt = lines[i + 1].lower()
            if any(kw in nxt for kw in AD_KEYWORDS):
                i += 2
                continue
        out.append(line)
        i += 1
    return "\n".join(out)
