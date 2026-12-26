"""命令行入口与交互流程。"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from mov_dl.client import get_detail, make_client, search_site
from mov_dl.config import ApiSite, Config, load_config
from mov_dl.downloader import (
    DownloadError,
    Progress,
    download,
    kind_from_url,
    probe_resolution,
)
from mov_dl.models import PlaySource, Video
from mov_dl.parser import remarks_resolution


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="mov-dl",
        description="全网聚合搜索并下载视频资源",
    )
    p.add_argument("keyword", nargs="?", help="搜索关键字")
    p.add_argument(
        "-c", "--config", type=Path, default=None,
        help="配置文件路径（默认自动查找 config.json）",
    )
    p.add_argument(
        "-t", "--threads", type=int, default=4,
        help="并行下载线程数（默认 4）",
    )
    p.add_argument(
        "-s", "--site", action="append", default=None, metavar="SITE",
        help="只搜索/下载指定站点（站点 key 或名称，可多次指定或逗号分隔，如 -s bfzy -s dyttzy）",
    )
    p.add_argument(
        "-l", "--limit", type=int, default=20,
        help="每个站点最多显示的结果数（默认 20）",
    )
    p.add_argument(
        "--timeout", type=float, default=10.0,
        help="单个站点搜索超时秒数（默认 10）",
    )
    p.add_argument(
        "--json", action="store_true",
        help="以 JSON 输出搜索结果后退出（不进入交互）",
    )
    p.add_argument(
        "--overwrite", action="store_true",
        help="已存在同名文件时覆盖下载",
    )
    p.add_argument(
        "--no-progress", action="store_true",
        help="关闭下载进度显示",
    )
    p.add_argument(
        "--ad-remove", action=argparse.BooleanOptionalAction, default=True,
        help="下载时去除广告片断（默认开启；用 --no-ad-remove 关闭）",
    )
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        config = load_config(args.config)
    except Exception as e:  # noqa: BLE001
        print(f"错误: {e}", file=sys.stderr)
        sys.exit(1)
    try:
        asyncio.run(run(config, args))
    except KeyboardInterrupt:
        print("\n已取消")
        sys.exit(130)


def select_sites(
    sites: list[ApiSite], specifiers: list[str] | None
) -> tuple[list[ApiSite], list[str]]:
    """按站点 key 或名称筛选站点；``specifiers`` 为空时返回全部。

    匹配支持：站点 key（精确）、站点名称（精确或包含）。
    返回 ``(匹配的站点, 未匹配到的输入项)``。
    """
    if not specifiers:
        return list(sites), []

    specs: list[str] = []
    for s in specifiers:
        for part in s.split(","):
            part = part.strip()
            if part:
                specs.append(part)

    matched: list[ApiSite] = []
    matched_specs: set[str] = set()
    for site in sites:
        for spec in specs:
            sl = spec.lower()
            if sl == site.key.lower() or sl == site.name.lower() or sl in site.name.lower():
                matched.append(site)
                matched_specs.add(spec)
                break

    return matched, [s for s in specs if s not in matched_specs]


async def run(config: Config, args: argparse.Namespace) -> None:
    if not args.keyword:
        print("请提供搜索关键字，例如：mov-dl 火影忍者", file=sys.stderr)
        sys.exit(2)
    if args.threads < 1:
        args.threads = 1

    sites, unmatched = select_sites(config.api_sites, args.site)
    if unmatched:
        print(f"警告: 未匹配到站点: {', '.join(unmatched)}", file=sys.stderr)
    if not sites:
        available = ", ".join(f"{s.key}({s.name})" for s in config.api_sites)
        print(f"错误: 没有匹配的站点。可用站点: {available}", file=sys.stderr)
        sys.exit(2)

    client = make_client(timeout=args.timeout)
    try:
        print(f"正在并行搜索 {len(sites)} 个站点：{args.keyword}", file=sys.stderr)
        results = await search_all(sites, args.keyword, args.limit, client)
        if args.json:
            print(json.dumps([video_to_dict(v) for v in results], ensure_ascii=False, indent=2))
            return
        if not results:
            print("未找到任何结果")
            return
        print_results(results)
        await interactive(config, args, results, client)
    finally:
        await client.close()


async def search_all(
    sites: list[ApiSite],
    keyword: str,
    limit: int,
    client: Any,
) -> list[Video]:
    async def one(site: ApiSite) -> list[Video]:
        try:
            vids = await search_site(site, keyword, client)
        except Exception:  # noqa: BLE001
            return []
        return vids[:limit]

    groups = await asyncio.gather(*(one(s) for s in sites))
    videos: list[Video] = []
    for group in groups:
        videos.extend(group)
    return videos


def print_results(videos: list[Video]) -> None:
    width = 100
    line = "=" * width
    header = f"{'编号':<6}{'站点':<14}{'类型':<8}{'年份':<7}{'备注':<10}名称"
    print()
    print(line)
    print(header)
    print(line)
    for i, v in enumerate(videos, 1):
        name = v.title if len(v.title) <= 46 else v.title[:45] + "…"
        ep = f"{v.episode_count}集" if v.episode_count else ""
        print(f"{i:<6}{v.site_name:<14}{v.type_name:<8}{v.year:<7}{v.remarks:<10}{name} {ep}")
    print(line)
    print(f"共 {len(videos)} 条结果")


async def interactive(
    config: Config, args: argparse.Namespace, results: list[Video], client: Any
) -> None:
    while True:
        try:
            raw = input("\n请输入要下载的编号（q 退出）: ").strip()
        except EOFError:
            return
        if raw.lower() in ("q", "quit", "exit", ""):
            return
        idx = parse_index(raw, len(results))
        if idx is None:
            print(f"编号无效，请输入 1~{len(results)} 之间的数字")
            continue
        await handle_video(config, args, results[idx - 1], client)


async def handle_video(
    config: Config, args: argparse.Namespace, video: Video, client: Any
) -> None:
    if not video.play_sources:
        site = config.site_by_key(video.site_key)
        if site is not None and video.vod_id:
            print(f"正在获取 [{video.site_name}]《{video.title}》的详情…")
            detail = await get_detail(site, video.vod_id, client)
            if detail is not None and detail.play_sources:
                video = detail
    if not video.play_sources:
        print("该结果没有可用的播放源")
        return

    sources = sorted(video.play_sources, key=source_score, reverse=True)
    source = await choose_source(video, sources)
    if source is None:
        return
    indices = await choose_episodes(source)
    if not indices:
        return

    config.download_dir.mkdir(parents=True, exist_ok=True)
    for ep_idx in indices:
        await download_episode(config, args, video, source, ep_idx, client)


def source_score(source: PlaySource) -> tuple[int, int]:
    """评分播放源：m3u8 > 直链视频 > 其它，其次按剧集数。"""
    best = 0
    for ep in source.episodes:
        kind = kind_from_url(ep.url)
        if kind == "m3u8":
            best = max(best, 3)
        elif kind == "direct":
            best = max(best, 2)
        else:
            best = max(best, 1)
    return (best, len(source.episodes))


async def choose_source(video: Video, sources: list[PlaySource]) -> PlaySource | None:
    if len(sources) == 1:
        return sources[0]
    print(f"\n《{video.title}》播放源：")
    for i, s in enumerate(sources, 1):
        kinds = sorted({kind_from_url(e.url) or "?" for e in s.episodes})
        print(f"  [{i}] {s.name}  {len(s.episodes)} 集  类型:{','.join(kinds)}")
    raw = input("选择播放源（回车=1，q 返回）: ").strip()
    if raw.lower() in ("q", "quit", "exit"):
        return None
    if not raw:
        return sources[0]
    idx = parse_index(raw, len(sources))
    if idx is None:
        print("输入无效，使用默认播放源 1")
        return sources[0]
    return sources[idx - 1]


async def choose_episodes(source: PlaySource) -> list[int]:
    n = len(source.episodes)
    if n == 1:
        return [0]
    print(f"该播放源共 {n} 集")
    raw = input("下载哪些集？（回车=全部，支持 1 / 1,3 / 1-5 / 3-）: ").strip()
    if not raw or raw.lower() in ("all", "a", "全部"):
        return list(range(n))
    try:
        idxs = parse_episode_range(raw, n)
    except ValueError:
        idxs = []
    if not idxs:
        print("输入无效，已取消下载")
        return []
    return idxs


async def download_episode(
    config: Config,
    args: argparse.Namespace,
    video: Video,
    source: PlaySource,
    ep_idx: int,
    client: Any,
) -> None:
    ep = source.episodes[ep_idx]
    referer = site_referer(config, video)
    outdir = config.download_dir
    outdir.mkdir(parents=True, exist_ok=True)

    state = _load_state(outdir)
    key = _url_hash(ep.url)

    # 已完整下载过：跳过或覆盖
    prev = state.get(key)
    if prev:
        prev_path = outdir / prev
        if prev_path.exists():
            if not args.overwrite:
                print(f"  - 已存在，跳过: {prev_path}")
                return
            prev_path.unlink(missing_ok=True)
            state.pop(key, None)
            _save_state(outdir, state)

    work_dir = outdir / f".dl_{key}"
    label = f"{video.title} {ep.title}"
    progress = None if args.no_progress else make_progress(f"  ⬇ {label}")
    print(f"  ⬇ 开始下载: {label} -> {outdir}")
    try:
        declared_res = await download(
            client,
            ep.url,
            work_dir,
            args.threads,
            kind="auto",
            referer=referer,
            progress=progress,
            fmt=config.format,
            remove_ads=args.ad_remove,
        )
    except DownloadError as e:
        print(f"\n  ✗ 下载失败: {e}（可重试以续传）")
        return
    finally:
        if progress is not None:
            print()

    actual = work_dir / "output"
    if not actual.exists():
        actual = work_dir / "output.ts"
    if not actual.exists():
        print("  ✗ 下载未产生文件")
        return

    resolution = (
        probe_resolution(actual)
        or declared_res
        or remarks_resolution(video.remarks)
        or "未知"
    )
    filename = build_filename(video, ep_idx, resolution, len(source.episodes))
    out_path = outdir / filename
    if actual.suffix == ".ts":
        out_path = out_path.with_suffix(".ts")

    if out_path.exists():
        if not args.overwrite:
            shutil.rmtree(work_dir, ignore_errors=True)
            print(f"  - 已存在，跳过: {out_path}")
            return
        out_path.unlink()

    try:
        actual.rename(out_path)
    except OSError as e:  # noqa: BLE001
        print(f"  ✗ 保存失败: {e}")
        shutil.rmtree(work_dir, ignore_errors=True)
        return

    shutil.rmtree(work_dir, ignore_errors=True)
    state[key] = out_path.name
    _save_state(outdir, state)
    print(f"  ✓ 已保存: {out_path}")


def site_referer(config: Config, video: Video) -> str | None:
    site = config.site_by_key(video.site_key)
    if site is not None and site.detail:
        return site.detail
    return None


_INVALID = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def sanitize(text: Any) -> str:
    s = _INVALID.sub("_", str(text))
    s = re.sub(r"\s+", " ", s).strip().strip(".")
    return s or "video"


def build_filename(
    video: Video, ep_idx: int, resolution: str, total_episodes: int
) -> str:
    base = f"{sanitize(video.title)}_{sanitize(resolution)}_{sanitize(video.site_name)}"
    if total_episodes > 1:
        base += f"_E{ep_idx + 1:02d}"
    return base + ".mp4"


def video_to_dict(v: Video) -> dict[str, Any]:
    return {
        "vod_id": v.vod_id,
        "title": v.title,
        "site_key": v.site_key,
        "site_name": v.site_name,
        "type_name": v.type_name,
        "year": v.year,
        "area": v.area,
        "remarks": v.remarks,
        "play_sources": [
            {
                "name": s.name,
                "episodes": [{"title": e.title, "url": e.url} for e in s.episodes],
            }
            for s in v.play_sources
        ],
    }


def parse_index(raw: str, total: int) -> int | None:
    try:
        idx = int(raw)
    except ValueError:
        return None
    return idx if 1 <= idx <= total else None


def parse_episode_range(text: str, n: int) -> list[int]:
    result: list[int] = []
    for part in text.replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, _, b = part.partition("-")
            a, b = a.strip(), b.strip()
            start = int(a) if a else 1
            end = int(b) if b else n
        else:
            start = end = int(part)
        for i in range(start, end + 1):
            if 1 <= i <= n and (i - 1) not in result:
                result.append(i - 1)
    return result


def make_progress(label: str):
    start = time.monotonic()
    state = {"shown": 0.0}

    def cb(p: Progress) -> None:
        now = time.monotonic()
        finished = (
            (p.total_bytes is not None and p.done_bytes >= p.total_bytes)
            or (p.total_count and p.done_count >= p.total_count)
        )
        if now - state["shown"] < 0.1 and not finished:
            return
        state["shown"] = now
        speed = p.done_bytes / max(now - start, 1e-9)

        def bar(pct: float) -> str:
            bar_len = 24
            filled = int(bar_len * min(100.0, pct) / 100.0)
            return "█" * filled + "░" * (bar_len - filled)

        if p.total_bytes:
            pct = min(100.0, p.done_bytes * 100.0 / p.total_bytes)
            sys.stdout.write(
                f"\r{label} {bar(pct)} {pct:5.1f}%  "
                f"{p.done_bytes / 1048576:7.1f}/{p.total_bytes / 1048576:7.1f}MB  "
                f"{speed / 1048576:6.1f}MB/s"
            )
        elif p.total_count:
            pct = min(100.0, p.done_count * 100.0 / p.total_count)
            sys.stdout.write(
                f"\r{label} {bar(pct)} {pct:5.1f}%  分片 {p.done_count}/{p.total_count}  "
                f"{p.done_bytes / 1048576:7.1f}MB  {speed / 1048576:6.1f}MB/s"
            )
        else:
            sys.stdout.write(
                f"\r{label} 已下载 {p.done_bytes / 1048576:7.1f}MB  "
                f"{speed / 1048576:6.1f}MB/s"
            )
        sys.stdout.flush()

    return cb


def _url_hash(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]


def _state_path(outdir: Path) -> Path:
    return outdir / ".mov-dl.json"


def _load_state(outdir: Path) -> dict[str, str]:
    path = _state_path(outdir)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}
        except Exception:  # noqa: BLE001
            pass
    return {}


def _save_state(outdir: Path, state: dict[str, str]) -> None:
    outdir.mkdir(parents=True, exist_ok=True)
    path = _state_path(outdir)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
