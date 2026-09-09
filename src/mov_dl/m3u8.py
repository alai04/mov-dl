"""M3U8 播放列表解析。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urljoin


def _attr(line: str, name: str) -> str:
    m = re.search(rf'(?:^|,){name}=("?)([^",]*)\1', line)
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


@dataclass
class MediaPlaylist:
    segments: list[str] = field(default_factory=list)
    key: Key | None = None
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


def parse_media(content: str, base_url: str) -> MediaPlaylist:
    playlist = MediaPlaylist()
    key_method = ""
    key_uri = ""
    key_iv: bytes | None = None
    for line in content.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-KEY:"):
            key_method = _attr(line, "METHOD")
            key_uri = _attr(line, "URI")
            key_iv = _parse_iv(_attr(line, "IV"))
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
    if key_method:
        playlist.key = Key(
            method=key_method,
            uri=urljoin(base_url, key_uri) if key_uri else "",
            iv=key_iv,
        )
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
