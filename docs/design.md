# mov-dl 设计文档

## 1. 项目概述

`mov-dl` 是一个 Python 命令行工具，用于**全网聚合搜索并下载视频资源**。项目参考
[mtvpls/MoonTVPlus](https://github.com/mtvpls/MoonTVPlus) 的聚合搜索实现，但只实现其中的
**聚合搜索**与**下载**功能，不包含播放器相关功能。

用户通过命令行传入关键字，工具并行查询 `config.json` 中配置的所有视频源（api_site），
整合搜索结果供用户浏览；用户选择一个结果后即可下载视频，下载时支持自定义并行线程数，
下载产物默认以 **`视频名称_分辨率_站点名称.mp4`** 命名。

## 2. 需求分析

对照 README 中的三条实现逻辑：

| # | 需求 | 对应实现 |
|---|------|----------|
| 1 | 命令行接收关键字，对 config.json 中的 api_site 并行发起搜索，整合结果展示 | `cli.py` + `client.py`（`asyncio.gather` 并发搜索） |
| 2 | 用户选择站点下载，或不下载直接退出 | `cli.py` 交互循环（编号选择 / q 退出） |
| 3 | 可指定并行下载线程数；下载后按 "视频名称+分辨率+站点名称" 命名，默认 mp4 | `downloader.py`（`-t/--threads`，m3u8 分片并发 + 直链 Range 分段），文件名由 `cli.build_filename` 生成 |

## 3. 总体架构

采用分层、无状态模块化设计，所有网络 I/O 基于 `asyncio` + `curl_cffi`（内置 libcurl，
避免部分源站在 TLS 指纹层面屏蔽 Python 原生 ssl 而返回 404）：

```
┌─────────────────────────────────────────────────────────────┐
│                        cli.py（命令行 + 交互）                │
│   解析参数 → 并发搜索 → 表格展示 → 选择 → 下载 → 命名          │
└──────────────┬──────────────────────────────┬───────────────┘
               │                              │
        ┌──────▼───────┐               ┌──────▼────────┐
        │  client.py   │               │ downloader.py │
        │ 搜索/详情 API │               │ m3u8/直链下载  │
        └──────┬───────┘               └──────┬────────┘
               │                              │
        ┌──────▼───────┐               ┌──────▼────────┐
        │  parser.py   │               │   m3u8.py     │
        │ 播放地址解析  │               │ 播放列表解析   │
        └──────┬───────┘               └───────────────┘
               │
        ┌──────▼───────┐       ┌────────────────────┐
        │  models.py   │       │  config.py         │
        │ 数据模型     │       │ 配置加载            │
        └──────────────┘       └────────────────────┘
```

数据流：`config.json` → `Config` → `ApiSite`；搜索/详情接口返回 JSON → `Video/PlaySource/Episode`；
下载器消费 `Episode.url`，产出本地视频文件。

## 4. 目录结构

```
mov-dl/
├── README.md                # 需求说明
├── config.json              # 配置（download_dir 下载目录 + api_site 视频源）
├── pyproject.toml           # 项目元数据、依赖、入口点
├── docs/
│   └── design.md            # 本设计文档
└── src/mov_dl/
    ├── __init__.py          # 包入口，导出 main()
    ├── __main__.py          # 支持 python -m mov_dl
    ├── cli.py               # 参数解析、交互流程、命名、进度显示
    ├── config.py            # config.json 加载与校验
    ├── models.py            # ApiSite/Config/Video/PlaySource/Episode 数据类
    ├── client.py            # 采集 API HTTP 客户端（搜索/详情）
    ├── parser.py            # vod_play_url / vod_play_from 解析
    ├── m3u8.py              # m3u8 主/媒体播放列表解析、码流选择
    └── downloader.py        # m3u8/直链下载、AES 解密、ffmpeg 转封装、分辨率探测
```

## 5. 模块设计

### 5.1 config.py

- `ApiSite`：单个视频源（`key`/`name`/`api`/`detail`）。
- `Config`：聚合所有源，含 `download_dir`（下载目录，来自 config.json 顶层字段，支持
  相对/绝对路径与 `~` 展开，缺省 `downloads`）与 `format`（封装格式 mp4/ts，缺省 mp4），
  提供 `site_by_key()`。
- `load_config()`：按优先级查找 `config.json`：
  1. `-c/--config` 指定的路径；
  2. 当前目录 `./config.json`；
  3. 项目根目录 `config.json`；
  4. `~/.config/mov-dl/config.json`。

### 5.2 models.py

- `Video`：搜索结果/详情。含 `vod_id`、`title`、站点信息、类型/年份/地区/备注以及
  `play_sources`（播放源列表）。
- `PlaySource`：一个播放线路，含多个 `Episode`。
- `Episode`：单集（`title` + `url`）。

### 5.3 client.py

- `search_site(site, keyword, client)`：单站搜索，先 `ac=videolist`（结果内带播放地址，
  少一次详情请求），失败回退 `ac=list`。返回 `list[Video]`。
- `get_detail(site, vod_id, client)`：获取详情（`ac=detail` 优先，回退 `ac=videolist`），
  用于搜索结果未带播放地址时的补全。
- 统一浏览器 UA，`verify=False`（部分采集源证书不合规），`follow_redirects=True`。

### 5.4 parser.py

解析采集 API 的标准播放地址编码（与 MoonTVPlus 约定一致）：

- 多个播放源之间以 `$$$` 分隔；
- 同一播放源内多个剧集以 `#` 分隔；
- 每个剧集形如 `标题$url`。

`parse_play_sources()` 返回 `list[PlaySource]`，自动去重；当 `vod_play_url` 为空时，
回退解析 `vod_down_url` 下载地址。

### 5.5 m3u8.py

- `is_master()` / `parse_master()` / `parse_media()`：解析主播放列表（`#EXT-X-STREAM-INF`）
  与媒体播放列表（分片、`#EXT-X-KEY`、`#EXT-X-MAP`、`#EXT-X-BYTERANGE`、媒体序列号等）。
- `best_stream()`：按「高度 + 带宽」选择最优码流。
- `resolution_label()`：把 `WxH` 映射为 `4K/2K/1080P/720P/480P/360P` 标签。
- `segment_kind()`：区分 `ts` 与 `fmp4` 分片。

### 5.6 downloader.py（核心）

对外接口：

- `inspect(client, url)`：探测链接类型 `(kind, resolution)`，`kind ∈ {m3u8, direct}`；
  网页链接报错。
- `download(client, url, out_path, threads, ...)`：按类型分发下载。
- `probe_resolution(path)`：用 ffprobe 探测本地文件实际分辨率（用于最终命名）。

内部逻辑见第 7 节。

## 6. 采集 API 协议

搜索接口：

```
GET {api}?ac=videolist&wd={关键字}
GET {api}?ac=list&wd={关键字}          # 回退
```

详情接口：

```
GET {api}?ac=detail&ids={vod_id}
GET {api}?ac=videolist&ids={vod_id}    # 回退
```

返回统一为 JSON，形如：

```json
{
  "code": 1,
  "page": 1,
  "pagecount": 1,
  "total": 12,
  "list": [
    {
      "vod_id": 72412,
      "vod_name": "火影忍者剧场版：博人传",
      "type_name": "动画片",
      "vod_year": "2015",
      "vod_remarks": "HD中字",
      "vod_play_from": "dytt$$$dyttm3u8",
      "vod_play_url": "HD中字$https://...$$$HD中字$https://...index.m3u8"
    }
  ]
}
```

## 7. 下载器设计

### 7.1 链接类型判定

1. 按 URL 扩展名快速判断：`.m3u8` → m3u8；已知视频扩展名（mp4/mkv/flv/ts/...）→ 直链。
2. 无法判断时，流式读取首个数据块：
   - 以 `#EXTM3U` 开头 → m3u8；
   - 含 `<html`/`<!doctype` → 网页（报错「该链接是网页而非视频流」）；
   - 否则按直链处理。

### 7.2 m3u8 下载

```
获取播放列表
  ├─ 若为主播放列表 → best_stream 选择最优清晰度（记录 RESOLUTION）
  └─ 解析媒体播放列表
       ├─ 含 EXT-X-MAP / BYTERANGE 或 fMP4 分片 → 交给 ffmpeg 下载（复杂流）
       └─ TS 分片：
            1. 若 AES-128 加密 → 先下载密钥（支持 #EXT-X-KEY 逐分片密钥，
               及主播放列表的 #EXT-X-SESSION-KEY 会话密钥）
            2. asyncio.Semaphore(threads) 并发下载分片（每个分片 3 次重试）
            3. 逐分片 AES-128-CBC 解密（IV=显式 IV 或 media_sequence+index）
            4. 分片按序合并为临时 .ts
            5. format=mp4 时用 ffmpeg -c copy 转封装为 mp4（失败/无 ffmpeg 回退 .ts）；
               format=ts 时直接保存 .ts
```

**AES-128-CBC 解密**使用 `pycryptodome`，按 HLS 规范移除 PKCS7 填充；密钥长度必须为 16 字节。

**去广告**（参照 MoonTVPlus 默认规则，`--no-ad-remove` 可关闭）：在解析媒体播放列表前对其文本
进行过滤——删除 `#EXT-X-DISCONTINUITY` 标记行，以及分片地址命中广告关键字（`sponsor`、`/ad/`、
`/ads/`、`advert`、`advertisement`、`/adjump`、`redtraffic`）的 `#EXTINF` + 分片地址行对。
过滤后的播放列表不再包含广告分片，下载时自然跳过。

### 7.3 直链下载

1. 以 `Range: bytes=0-0` 探测服务器是否支持分段（返回 206 且带 `Content-Range`）。
2. 支持分段且 `threads > 1`：按 `threads` 均分字节区间，并发下载到分块文件后按序合并；
   某分段收到 200 响应（服务器忽略 Range）时自动回退为单连接流式下载。
3. 否则：单连接流式写盘。

### 7.4 断点续传

所有中间产物写入按输出文件派生的**持久化工作目录**（`outdir/.dl_{url哈希前16位}/`），
并采用「先写 `*.part` 再原子重命名」的落盘策略：

- m3u8：分片逐个落盘为 `segs/seg_XXXXX.ts`；
- 直链多线程：分段逐个落盘为 `chunks/chunk_XXXX`；
- 直链单连接：直接续写 `output`（带 `Range: bytes={已下载}-`，服务器不支持时自动重头下载）。

再次下载同一链接时，会扫描工作目录，**跳过大小完整的分片/分段**，只补下缺失部分；
全部完成后合并、转封装并清理工作目录。中断/失败后进度得到保留，重试即可续传。

已完整下载的结果记录在 `outdir/.mov-dl.json`（`{url哈希: 文件名}`），下次遇到相同链接直接
跳过（`--overwrite` 可强制覆盖重下）。

### 7.5 进度显示

下载进度统一通过 `Progress` 数据快照上报，包含字节维度（`done_bytes/total_bytes`）与
计数维度（`done_count/total_count`）：

- 直链（已知总字节）→ 显示字节百分比 + 进度条 + 已下载/总大小 + 速度；
- m3u8（总字节未知）→ 显示分片百分比（`分片 n/N`）+ 进度条 + 已下载字节 + 速度；
- 其它（如 ffmpeg 复杂流）→ 仅显示已下载字节 + 速度。

### 7.6 并发控制与容错

- 搜索：`asyncio.gather` 并行请求所有站点，单站超时（`--timeout`，默认 10s）与异常均被
  吞掉，只影响该站点结果。
- 下载：`asyncio.Semaphore(threads)` 限制并发；分片/分段默认重试 3 次，指数退避；
  单个请求超时 30~60s。
- 每个站点的失败、死链（404）、网页链接都会给出明确提示并继续，不影响其它结果。

## 8. 文件命名

最终文件名格式：

```
{视频名称}_{分辨率}_{站点名称}.mp4   # 或 .ts（见 format 配置）
```

- 多集视频追加 `_E{序号}`（如 `_E01`）以避免重名；
- `分辨率` 优先级：
  1. ffprobe 探测下载后文件的实际分辨率（最准确）；
  2. m3u8 主播放列表声明的 `RESOLUTION`；
  3. `vod_remarks`（如 `HD/1080P/720P`）中提取；
  4. `未知`；
- 名称中的非法文件名字符（`\/:*?"<>|` 及空白）会被替换为 `_`；
- 已存在同名文件时默认跳过，`--overwrite` 可覆盖；
- 封装格式由 config.json 的 `format` 决定：`mp4`（默认，ffmpeg 转封装，失败时回退 .ts）
  或 `ts`（跳过 ffmpeg，直接保存合并后的 .ts）。

## 9. 命令行接口

```
usage: mov-dl [-h] [-c CONFIG] [-t THREADS] [-s SITE] [-l LIMIT]
              [--timeout TIMEOUT] [--json] [--overwrite] [--no-progress]
              [--ad-remove | --no-ad-remove] [keyword]

positional:
  keyword              搜索关键字

options:
  -c, --config         配置文件路径（默认自动查找 config.json）
  -t, --threads        并行下载线程数（默认 4）
  -s, --site           只搜索/下载指定站点（站点 key 或名称，可多次指定或逗号分隔）
  -l, --limit          每个站点最多显示的结果数（默认 20）
  --timeout            单个站点搜索超时秒数（默认 10）
  --json               以 JSON 输出搜索结果后退出（不进入交互）
  --overwrite          已存在同名文件时覆盖下载
  --no-progress        关闭下载进度显示
  --ad-remove / --no-ad-remove
                       下载时去除广告片断（默认开启）
```

下载保存目录不在命令行指定，而由 `config.json` 顶层字段 `download_dir` 配置
（支持相对路径、绝对路径与 `~` 展开），缺省为 `downloads`。

交互流程：

```
mov-dl 火影忍者
  → 并行搜索 20 个站点
  → 输出编号表格（编号/站点/类型/年份/备注/名称/集数）
  → 输入编号选择要下载的结果（q 退出）
  → 多播放源时选择线路（默认最优）
  → 多集时选择集数（回车=全部，支持 1 / 1,3 / 1-5 / 3-）
  → 按线程数下载并显示进度，完成后输出保存路径
  → 回到选择界面，可继续下载或 q 退出
```

## 10. 依赖

| 依赖 | 用途 |
|------|------|
| `curl-cffi` | 异步 HTTP 客户端（搜索 + 下载），内置 libcurl，规避 TLS 指纹拦截 |
| `aiofiles` | 异步文件写入（分片/分段落盘） |
| `pycryptodome` | m3u8 AES-128-CBC 解密 |
| `ffmpeg`（外部，软依赖） | TS → MP4 转封装、复杂 HLS 流下载 |
| `ffprobe`（外部，软依赖） | 下载后分辨率探测 |

ffmpeg/ffprobe 缺失时自动降级：TS 分片合并后保留 `.ts`，分辨率退回声明值/备注。

> 说明：部分采集源 CDN（如 bfzy 的 `*.bfllvip.com`）会对 Python 原生 ssl（httpx/requests）
> 的 TLS 指纹返回 404，而对 curl/浏览器返回 200。因此统一改用 `curl_cffi`（libcurl），
> 与 curl 行为一致，避免此类假 404。

## 11. 验证情况

- 单元级：本地 HLS 流（ffmpeg 生成的 TS 分片）验证了解析、并发下载、合并、转封装全链路，
  输出经 ffprobe 校验为合法 mp4（h264+aac）。
- 断点续传：
  - m3u8：中断后保留已完成分片，续传时跳过已完整分片、仅补下缺失分片，最终产物完整；
  - 直链分段：预置部分分块后运行，续传仅请求缺失的字节区间，最终产物逐字节一致；
  - 直链单连接：服务器不支持 Range 时自动重头下载，结果正确。
- 进度：字节维度与分片计数维度均可正常渲染百分比进度条。
- 真实源：`--json` 搜索 20 个站点可正常聚合；真实 CDN 分片下载、主播放列表分辨率解析
  均验证通过；端到端下载成功保存为 `短剧开始啦_1080P_电影天堂资源_E01.mp4`（实际分辨率
  经 ffprobe 探测为 1920x1080）。
- 容错：对失效链接（404）、网页链接、超时站点均能给出提示并继续。

## 12. 后续可扩展

- 断点续传与分片缓存；
- 更多源协议（HTML 详情页解析、special source）；
- 下载历史与重复结果去重；
- 按关键字自动分类（电影/剧集/短剧）。
