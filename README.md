这是一个 python 项目，用于全网搜索并下载视频资源。本项目参考 https://github.com/mtvpls/MoonTVPlus 项目进行开发，但只需实现其中的聚合搜索及下载功能，不实现播放器相关的其它功能。

## 实现逻辑
1. 从命令行接收搜索关键字，然后对配置文件 config.json 中列出的 api_site 并行发起搜索 api 调用，对返回的搜索结果进行整合输出给用户查看。
2. 让用户选择站点进行视频下载，或者不下载直接退出。
3. 用户选择下载站点后，开始视频下载。用户可以在命令行中指定并行下载的线程数。下载完成后，以 "视频名称 + 分辨率 + 站点名称" 为名保存视频，缺省采用 mp4 格式。

## 快速开始

```bash
# 安装依赖
uv sync

# 搜索并交互式下载
uv run mov-dl 火影忍者

# 指定并行下载线程数（保存目录在 config.json 的 download_dir 中配置）
uv run mov-dl 火影忍者 -t 8

# 只搜索/下载指定站点（站点 key 或名称，可多个、逗号分隔）
uv run mov-dl 火影忍者 -s bfzy -s dyttzy
uv run mov-dl 火影忍者 -s 暴风,魔都

# 仅输出搜索结果（JSON，不进入交互）
uv run mov-dl --json 火影忍者
```

完整参数见 `uv run mov-dl --help`。

下载保存目录由 `config.json` 中的 `download_dir` 字段配置（支持相对路径、绝对路径与 `~`），
缺省为 `downloads`；封装格式由 `format` 字段配置（`mp4` 默认 / `ts`）。

```json
{
  "cache_time": 7200,
  "download_dir": "downloads",
  "format": "mp4",
  "api_site": { ... }
}
```

- `format: "mp4"`（默认）：m3u8 下载后调用 ffmpeg 转封装为 mp4；失败或无 ffmpeg 时自动保留 `.ts`。
- `format: "ts"`：跳过 ffmpeg，直接保存合并后的 `.ts` 文件。

## 目录结构

```
mov-dl/
├── config.json          # 配置（下载目录 download_dir + 视频源 api_site）
├── docs/design.md       # 设计文档
└── src/mov_dl/          # 源码
    ├── cli.py           # 命令行与交互流程
    ├── client.py        # 采集 API 搜索/详情
    ├── parser.py        # 播放地址解析
    ├── m3u8.py          # m3u8 播放列表解析
    └── downloader.py    # m3u8/直链下载器
```

> 需要 ffmpeg/ffprobe 才能将 m3u8 转封装为 mp4 并探测实际分辨率；缺失或失败时自动降级为 `.ts`（也可用 `format: "ts"` 直接保存 .ts）。

## 特性

- **并发下载**：`-t/--threads` 指定并行线程数（m3u8 分片 / 直链分段）。
- **百分比进度**：直链显示字节百分比，m3u8 显示分片百分比，并显示实时速度。
- **断点续传**：下载中断后再次选择同一链接会从上次进度继续；已下载完成的自动跳过。
- **去广告**：下载时自动过滤 m3u8 中的广告片断（参照 MoonTVPlus 默认规则，默认开启，
  用 `--no-ad-remove` 关闭）。

```bash
# 下载时去除广告（默认开启）
uv run mov-dl 火影忍者

# 关闭去广告
uv run mov-dl 火影忍者 --no-ad-remove
```

详细设计见 [docs/design.md](docs/design.md)。
