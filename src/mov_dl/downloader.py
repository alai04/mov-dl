"""下载器：支持 m3u8 流与直链文件下载，具备断点续传能力。

- m3u8：解析主/媒体播放列表，选择最优清晰度，按 ``threads`` 并发下载分片，
  AES-128-CBC 解密（如需要），合并为 TS 后用 ffmpeg 转封装为 mp4；
  对于 fMP4 / 带 EXT-X-MAP 或 BYTERANGE 的复杂流，直接交给 ffmpeg 下载。
- 直链：使用 HTTP Range 按 ``threads`` 分段并发下载后合并（不支持 Range 时回退单连接）。

所有中间产物写入由调用方传入的持久化 ``work_dir``，分片/分段采用「写 .part 再原子重命名」
的方式落盘；再次调用时会跳过已完整下载的部分，从而实现断点续传。

HTTP 请求基于 ``curl_cffi``（内置 libcurl），避免部分源站在 TLS 指纹层面屏蔽
Python 原生 ssl（httpx/requests）而返回 404 的问题。
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import aiofiles
from curl_cffi import requests as creq

from mov_dl.m3u8 import (
    Key,
    MediaPlaylist,
    best_stream,
    filter_ads,
    is_master,
    parse_master,
    parse_media,
    parse_session_key,
    resolution_label,
    segment_kind,
)


@dataclass
class Progress:
    """下载进度快照。

    - 字节维度：``done_bytes`` / ``total_bytes``（``total_bytes`` 为 None 表示未知）；
    - 计数维度：``done_count`` / ``total_count``（``total_count`` 为 0 表示不适用）。
    展示时优先使用字节维度，其次计数维度。
    """

    done_bytes: int = 0
    total_bytes: int | None = None
    done_count: int = 0
    total_count: int = 0


ProgressFn = Callable[[Progress], None]

CHUNK_SIZE = 256 * 1024
RETRIES = 3

_VIDEO_EXTS = (
    ".mp4", ".mkv", ".flv", ".avi", ".mov", ".webm", ".ts", ".m4v",
    ".mpg", ".mpeg", ".wmv", ".m2ts", ".m4s",
)


class DownloadError(Exception):
    """下载过程中的错误。"""


class _RangeUnsupported(Exception):
    """服务器不支持 Range 分段下载。"""


@dataclass
class M3U8Task:
    url: str
    media: MediaPlaylist
    resolution: str = ""


def probe_resolution(path: Path) -> str:
    """用 ffprobe 探测本地视频文件的实际分辨率标签（如 1080P），失败返回空串。"""
    if shutil.which("ffprobe") is None or not path.is_file():
        return ""
    try:
        r = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height", "-of", "csv=p=0",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception:  # noqa: BLE001
        return ""
    m = re.match(r"(\d+),(\d+)", r.stdout.strip())
    if not m:
        return ""
    return resolution_label(f"{m.group(1)}x{m.group(2)}")


def _headers(referer: str | None) -> dict[str, str]:
    h: dict[str, str] = {}
    if referer:
        h["Referer"] = referer
    return h


async def _get_text(
    client: creq.AsyncSession, url: str, referer: str | None, timeout: float = 30.0
) -> str:
    try:
        resp = await client.get(url, headers=_headers(referer), timeout=timeout)
        resp.raise_for_status()
        return resp.text
    except DownloadError:
        raise
    except Exception as e:  # noqa: BLE001
        raise DownloadError(f"请求失败 {url}: {e}") from e


async def _get_bytes(
    client: creq.AsyncSession, url: str, referer: str | None, timeout: float = 30.0
) -> bytes:
    try:
        resp = await client.get(url, headers=_headers(referer), timeout=timeout)
        resp.raise_for_status()
        return resp.content
    except DownloadError:
        raise
    except Exception as e:  # noqa: BLE001
        raise DownloadError(f"请求失败 {url}: {e}") from e


def kind_from_url(url: str) -> str | None:
    path = url.split("?")[0].split("#")[0].lower()
    if path.endswith(".m3u8"):
        return "m3u8"
    if path.endswith(_VIDEO_EXTS):
        return "direct"
    return None


async def sniff_kind(
    client: creq.AsyncSession, url: str, referer: str | None = None
) -> str:
    """读取首个数据块判断链接类型：m3u8 / html / direct。"""
    try:
        resp = await client.get(
            url, headers=_headers(referer), timeout=30.0, stream=True
        )
        try:
            if resp.status_code >= 400:
                resp.raise_for_status()
            first = b""
            async for chunk in resp.aiter_content():
                first = chunk
                break
        finally:
            await resp.aclose()
    except DownloadError:
        raise
    except Exception as e:  # noqa: BLE001
        raise DownloadError(f"请求失败 {url}: {e}") from e

    stripped = first.lstrip()
    if stripped.startswith(b"#EXTM3U"):
        return "m3u8"
    low = first[:1024].lower()
    if b"<html" in low or b"<!doctype" in low:
        return "html"
    return "direct"


async def _detect_kind(
    client: creq.AsyncSession, url: str, referer: str | None = None
) -> str:
    kind = kind_from_url(url)
    if kind is None:
        kind = await sniff_kind(client, url, referer)
    if kind == "html":
        raise DownloadError("该链接是网页而非视频流，无法下载")
    return kind


async def prepare_m3u8(
    client: creq.AsyncSession,
    url: str,
    referer: str | None = None,
    remove_ads: bool = True,
) -> M3U8Task:
    """下载并解析 m3u8，返回解析好的媒体播放列表及声明的分辨率。"""
    text = await _get_text(client, url, referer)
    resolution = ""
    session_key: Key | None = None
    depth = 0
    while is_master(text) and depth < 5:
        sk = parse_session_key(text, url)
        if sk is not None:
            session_key = sk
        streams = parse_master(text, url)
        chosen = best_stream(streams)
        if chosen is None:
            break
        if not resolution and chosen.resolution:
            resolution = resolution_label(chosen.resolution)
        url = chosen.url
        text = await _get_text(client, url, referer)
        depth += 1
    if remove_ads:
        text = filter_ads(text)
    media = parse_media(text, url)
    # 媒体播放列表未声明密钥时，继承主播放列表的会话密钥（#EXT-X-SESSION-KEY）
    if session_key is not None and not any(k is not None for k in media.keys):
        media.keys = [session_key] * len(media.segments)
    if not media.segments:
        raise DownloadError("m3u8 播放列表中没有可用分片")
    return M3U8Task(url=url, media=media, resolution=resolution)


async def inspect(
    client: creq.AsyncSession, url: str, referer: str | None = None
) -> tuple[str, str]:
    """探测下载链接类型并返回 ``(kind, resolution)``，kind ∈ {"m3u8", "direct"}。"""
    kind = await _detect_kind(client, url, referer)
    resolution = ""
    if kind == "m3u8":
        task = await prepare_m3u8(client, url, referer, remove_ads=False)
        resolution = task.resolution
    return kind, resolution


def _aes128_cbc_decrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    from Crypto.Cipher import AES  # 延迟导入，降低非加密场景的启动开销

    cipher = AES.new(key, AES.MODE_CBC, iv)
    out = cipher.decrypt(data)
    # HLS AES-128 使用 PKCS7 填充，安全地移除
    if out:
        pad = out[-1]
        if 1 <= pad <= 16 and out[-pad:] == bytes([pad]) * pad:
            out = out[:-pad]
    return out


def _segment_iv(key_iv: bytes | None, media_sequence: int, index: int) -> bytes:
    if key_iv is not None and len(key_iv) == 16:
        return key_iv
    return (media_sequence + index).to_bytes(16, "big")


async def download(
    client: creq.AsyncSession,
    url: str,
    work_dir: Path,
    threads: int,
    *,
    referer: str | None = None,
    progress: ProgressFn | None = None,
    kind: str = "auto",
    fmt: str = "mp4",
    remove_ads: bool = True,
) -> str:
    """下载视频到 ``work_dir``，完成后返回声明的分辨率标签（可能为空）。

    最终文件位于 ``work_dir/output``（mp4 或直链原样）；m3u8 在 ``fmt="ts"`` 或
    ffmpeg 不可用/转封装失败时保留 ``work_dir/output.ts``。``work_dir`` 中的
    分片/分段可复用，实现断点续传。
    """
    if kind == "auto":
        kind = await _detect_kind(client, url, referer)
    work_dir.mkdir(parents=True, exist_ok=True)
    if kind == "m3u8":
        task = await prepare_m3u8(client, url, referer, remove_ads=remove_ads)
        await _download_media(client, task, work_dir, threads, referer, progress, fmt)
        return task.resolution
    await _download_direct(client, url, work_dir, threads, referer, progress)
    return ""


async def _download_media(
    client: creq.AsyncSession,
    task: M3U8Task,
    work_dir: Path,
    threads: int,
    referer: str | None,
    progress: ProgressFn | None,
    fmt: str = "mp4",
) -> None:
    media = task.media
    first_seg = media.segments[0] if media.segments else ""

    # 复杂流（fMP4 / EXT-X-MAP / BYTERANGE）只能交给 ffmpeg（无 .ts 可保存）
    if media.has_map or media.has_byte_range or segment_kind(first_seg) != "ts":
        await _ffmpeg_download(task.url, work_dir / "output", referer)
        if progress:
            progress(Progress(done_count=1, total_count=1))
        return

    # 预先拉取所有去重后的 AES 密钥
    key_map: dict[str, bytes] = {}
    for key in media.keys:
        if key is not None and key.is_encrypted and key.uri not in key_map:
            data = await _get_bytes(client, key.uri, referer)
            if len(data) != 16:
                raise DownloadError(f"AES 密钥长度异常: {key.uri}")
            key_map[key.uri] = data

    segs_dir = work_dir / "segs"
    segs_dir.mkdir(parents=True, exist_ok=True)
    total = len(media.segments)

    seg_paths = [segs_dir / f"seg_{index:05d}.ts" for index in range(total)]

    # 自动修复：旧版本可能把「未解密的密文」当作已下载分片保存下来，
    # 这些文件开头不是 TS 同步字节，需要删除后重下（并解密）。
    for index, key in enumerate(media.keys):
        p = seg_paths[index]
        if p.is_file() and key is not None and key.is_encrypted and not _looks_like_ts(p):
            p.unlink(missing_ok=True)

    # 统计已完成的分片（断点续传）
    done_bytes = sum(p.stat().st_size for p in seg_paths if p.is_file())
    done_count = sum(1 for p in seg_paths if p.is_file())

    sem = asyncio.Semaphore(max(1, threads))
    lock = asyncio.Lock()

    async def fetch(index: int, seg_url: str) -> None:
        nonlocal done_bytes, done_count
        final = seg_paths[index]
        if final.is_file():
            return
        tmp = segs_dir / f"seg_{index:05d}.ts.part"
        key = media.keys[index] if index < len(media.keys) else None
        last_err: Exception | None = None
        for attempt in range(RETRIES):
            try:
                async with sem:
                    resp = await client.get(
                        seg_url, headers=_headers(referer), timeout=30.0
                    )
                    resp.raise_for_status()
                    data = resp.content
                if key is not None and key.is_encrypted:
                    key_data = key_map.get(key.uri)
                    if key_data is not None:
                        iv = _segment_iv(key.iv, media.media_sequence, index)
                        data = _aes128_cbc_decrypt(data, key_data, iv)
                async with aiofiles.open(tmp, "wb") as f:
                    await f.write(data)
                os.replace(tmp, final)
                async with lock:
                    done_bytes += len(data)
                    done_count += 1
                if progress:
                    progress(
                        Progress(
                            done_bytes=done_bytes,
                            done_count=done_count,
                            total_count=total,
                        )
                    )
                return
            except Exception as e:  # noqa: BLE001
                last_err = e
                tmp.unlink(missing_ok=True)
                await asyncio.sleep(0.5 * (attempt + 1))
        raise DownloadError(f"分片 {index + 1} 下载失败: {last_err}")

    if progress:
        progress(Progress(done_bytes=done_bytes, done_count=done_count, total_count=total))

    await asyncio.gather(*(fetch(i, u) for i, u in enumerate(media.segments)))

    # 合并所有分片
    ts_path = work_dir / "output.ts"
    with ts_path.open("wb") as out:
        for p in seg_paths:
            with p.open("rb") as f:
                shutil.copyfileobj(f, out)

    if not _looks_like_ts(ts_path):
        print("    [警告] 合并后的 TS 不是有效的 MPEG-TS，可能源为加密或非常规编码，产物可能无法播放")

    if fmt == "ts":
        # 用户指定直接保存 .ts，跳过 ffmpeg
        shutil.rmtree(segs_dir, ignore_errors=True)
        return

    ok = await _remux_ts_to_mp4(ts_path, work_dir / "output")
    if ok:
        ts_path.unlink(missing_ok=True)
    else:
        # ffmpeg 不可用或转封装失败：保留 .ts
        print("    [提示] ffmpeg 转封装失败或不可用，已保留 .ts 文件")
    shutil.rmtree(segs_dir, ignore_errors=True)


async def _remux_ts_to_mp4(ts_path: Path, out_path: Path) -> bool:
    """用 ffmpeg 将 TS 转封装为 mp4；成功返回 True，不可用或失败返回 False。"""
    if shutil.which("ffmpeg") is None:
        return False
    base = ["ffmpeg", "-y", "-nostdin", "-loglevel", "error", "-i", str(ts_path)]
    cmd1 = base + ["-c", "copy", "-bsf:a", "aac_adtstoasc", "-f", "mp4", str(out_path)]
    if await _run_ffmpeg(cmd1) == 0:
        return True
    # 去掉 bitstream filter 再试一次（兼容无 AAC 或非常规音频的流）
    cmd2 = base + ["-c", "copy", "-f", "mp4", str(out_path)]
    if await _run_ffmpeg(cmd2) == 0:
        return True
    return False


def _looks_like_ts(path: Path) -> bool:
    """粗判文件是否为有效的 MPEG-TS（首个字节为同步字节 0x47）。"""
    try:
        with path.open("rb") as f:
            return f.read(1) == b"\x47"
    except OSError:
        return False


async def _ffmpeg_download(url: str, out_path: Path, referer: str | None) -> None:
    if shutil.which("ffmpeg") is None:
        raise DownloadError("该流需要 ffmpeg 下载，但系统中未找到 ffmpeg")
    cmd = ["ffmpeg", "-y", "-nostdin", "-loglevel", "error"]
    if referer:
        cmd += ["-headers", f"Referer: {referer}\r\n"]
    cmd += ["-i", url, "-c", "copy", "-f", "mp4", str(out_path)]
    if await _run_ffmpeg(cmd) != 0:
        raise DownloadError("ffmpeg 下载失败")


async def _run_ffmpeg(cmd: list[str]) -> int:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        detail = (stderr or b"").decode("utf-8", "ignore").strip()
        if detail:
            print(f"    [ffmpeg] {detail[-300:]}")
    return proc.returncode


async def _download_direct(
    client: creq.AsyncSession,
    url: str,
    work_dir: Path,
    threads: int,
    referer: str | None,
    progress: ProgressFn | None,
) -> None:
    total = await _probe_length(client, url, referer)
    out_file = work_dir / "output"
    if total > 0 and threads > 1:
        try:
            await _download_ranged(client, url, work_dir, total, threads, referer, progress)
            return
        except _RangeUnsupported:
            # 清理分块后回退为单连接下载
            shutil.rmtree(work_dir / "chunks", ignore_errors=True)
            if out_file.exists():
                out_file.unlink()
    await _download_stream(client, url, out_file, referer, progress)


async def _probe_length(
    client: creq.AsyncSession, url: str, referer: str | None
) -> int:
    headers = {**_headers(referer), "Range": "bytes=0-0"}
    try:
        resp = await client.get(url, headers=headers, timeout=30.0)
    except Exception:  # noqa: BLE001
        return 0
    if resp.status_code == 206:
        cr = resp.headers.get("content-range", "")
        if "/" in cr:
            try:
                return int(cr.rsplit("/", 1)[1])
            except ValueError:
                return 0
    return 0


async def _download_stream(
    client: creq.AsyncSession,
    url: str,
    out_file: Path,
    referer: str | None,
    progress: ProgressFn | None,
) -> None:
    offset = out_file.stat().st_size if out_file.is_file() else 0
    headers = _headers(referer)
    if offset:
        headers["Range"] = f"bytes={offset}-"

    try:
        resp = await client.get(url, headers=headers, timeout=60.0, stream=True)
    except Exception as e:  # noqa: BLE001
        raise DownloadError(f"请求失败 {url}: {e}") from e

    try:
        if resp.status_code >= 400:
            resp.raise_for_status()

        restart = False
        total: int | None = None
        if offset and resp.status_code == 200:
            # 服务器忽略 Range，需要重头下载
            restart = True
            offset = 0
            total = int(resp.headers.get("content-length") or 0) or None
        elif resp.status_code == 206:
            cr = resp.headers.get("content-range", "")
            if "/" in cr:
                try:
                    total = int(cr.rsplit("/", 1)[1])
                except ValueError:
                    total = None
        elif resp.status_code == 200:
            total = int(resp.headers.get("content-length") or 0) or None

        done = offset
        if progress:
            progress(Progress(done_bytes=done, total_bytes=total))
        mode = "wb" if restart or offset == 0 else "ab"
        async with aiofiles.open(out_file, mode) as f:
            async for chunk in resp.aiter_content(CHUNK_SIZE):
                await f.write(chunk)
                done += len(chunk)
                if progress:
                    progress(Progress(done_bytes=done, total_bytes=total))
    except DownloadError:
        raise
    except Exception as e:  # noqa: BLE001
        raise DownloadError(f"下载失败 {url}: {e}") from e
    finally:
        await resp.aclose()


async def _download_ranged(
    client: creq.AsyncSession,
    url: str,
    work_dir: Path,
    total: int,
    threads: int,
    referer: str | None,
    progress: ProgressFn | None,
) -> None:
    n = max(1, min(threads, total))
    chunk = total // n
    ranges: list[tuple[int, int]] = []
    start = 0
    for i in range(n):
        end = total - 1 if i == n - 1 else start + chunk - 1
        ranges.append((start, end))
        start = end + 1

    chunks_dir = work_dir / "chunks"
    chunks_dir.mkdir(parents=True, exist_ok=True)

    # 统计已完成的分段（断点续传）
    done_bytes = 0
    for i, (s, e) in enumerate(ranges):
        p = chunks_dir / f"chunk_{i:04d}"
        if p.is_file() and p.stat().st_size == e - s + 1:
            done_bytes += e - s + 1

    lock = asyncio.Lock()

    async def worker(i: int, s: int, e: int) -> None:
        nonlocal done_bytes
        part = chunks_dir / f"chunk_{i:04d}"
        expected = e - s + 1
        if part.is_file() and part.stat().st_size == expected:
            return
        tmp = chunks_dir / f"chunk_{i:04d}.part"
        headers = {**_headers(referer), "Range": f"bytes={s}-{e}"}
        for attempt in range(RETRIES):
            try:
                resp = await client.get(
                    url, headers=headers, timeout=60.0, stream=True
                )
                try:
                    if resp.status_code == 200:
                        raise _RangeUnsupported()
                    if resp.status_code != 206:
                        resp.raise_for_status()
                    written = 0
                    async with aiofiles.open(tmp, "wb") as f:
                        async for c in resp.aiter_content(CHUNK_SIZE):
                            await f.write(c)
                            written += len(c)
                            async with lock:
                                done_bytes += len(c)
                            if progress:
                                progress(
                                    Progress(done_bytes=done_bytes, total_bytes=total)
                                )
                    if written != expected:
                        raise DownloadError(f"分段 {i} 大小不符: {written} != {expected}")
                    os.replace(tmp, part)
                finally:
                    await resp.aclose()
                return
            except _RangeUnsupported:
                raise
            except Exception as e:  # noqa: BLE001
                tmp.unlink(missing_ok=True)
                if attempt == RETRIES - 1:
                    raise DownloadError(f"分段 {i} 下载失败: {e}")
                await asyncio.sleep(0.5 * (attempt + 1))

    if progress:
        progress(Progress(done_bytes=done_bytes, total_bytes=total))

    try:
        await asyncio.gather(*(worker(i, s, e) for i, (s, e) in enumerate(ranges)))
    except _RangeUnsupported:
        shutil.rmtree(chunks_dir, ignore_errors=True)
        raise

    # 合并所有分段
    out_file = work_dir / "output"
    with out_file.open("wb") as out:
        for i in range(n):
            p = chunks_dir / f"chunk_{i:04d}"
            with p.open("rb") as f:
                shutil.copyfileobj(f, out)
    shutil.rmtree(chunks_dir, ignore_errors=True)
