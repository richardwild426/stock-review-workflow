---
name: bilibili-stock-monitor
description: "Monitor specified Bilibili UP creators for new stock review videos, download/transcribe/analyze them and push structured reports to Feishu. Also handles single video analysis from URL or BVid. Trigger on: \"UP主监控\", \"bilibili monitor\", \"stock review monitor\", \"UP主复盘\", \"监控UP主\", \"bilibili stock monitor\", \"扫描UP主\", \"处理复盘视频\", \"analyze B站复盘视频\", \"bilibili stock video\". Also runs as a daily cron job on trading days."
---

# Bilibili Stock Review Monitor

## Purpose
定时监控指定 UP 主的 B 站投稿动态，发现新的股市复盘视频后自动下载、转录、分析并推送结构化复盘报告到飞书群。也支持单条视频即时分析。

## 适用场景
- 固定 UP 主的公开投稿
- 交易日定时扫描
- 中文股市复盘视频
- 自动生成飞书卡片报告

## 不适用场景
- 任意 B 站视频即时分析（非股市复盘类）
- 非 B 站平台视频
- 直播实时监听
- 需要精准交易日历的金融投研产物
- 需要强审计的专业金融报告

## Quick Start

### 手动触发
- `扫描UP主` / `UP主监控` — 立即执行一次扫描和处理
- `扫描UP主 --dry-run` — 只扫描不处理
- `处理复盘视频 https://www.bilibili.com/video/BVxxx` — 单条视频分析模式

### Cron 定时任务
使用 `cron-task-creator` 技能创建定时任务：
```
创建定时任务：每个交易日 16:30 执行 bilibili-stock-monitor 扫描UP主
```

## Workflow

### Setup

#### 1. 配置 UP 主列表
编辑 `config/up-list.yaml`：
```yaml
watchlist:
  123456: "UP主昵称1"
  789012: "UP主昵称2"

notify:
  lark_chat_id: "oc_xxxxxx"  # 飞书群 chat_id（必填）
  max_message_chars: 30000
```

#### 2. 前置检查
```bash
# 确认依赖
ffmpeg -version
yt-dlp --version
python3 -c "from funasr import AutoModel; print('OK')"

# 确认配置
grep -E "(watchlist|lark_chat_id)" config/up-list.yaml
```

### Full Pipeline (scan mode)

#### Trading Day Check
1. 检查今天是否为 A 股交易日（非周末、非法定节假日）
   - `python3 scripts/trading_calendar.py today`
   - 非交易日直接退出

#### Video Discovery
2. 运行发现脚本：
   ```bash
   python3 scripts/discover.py --config config/up-list.yaml --state-file data/state.json
   ```
   输出 JSON 数组，包含所有 UP 主在 lookback_days 内的新投稿。

#### Per-Video Processing
3. 对每条新视频，按状态机续跑（不要回退已有中间态）：
   - **无记录 / `*_err`**：mark `discovered` → 下载
   - **discovered** → 调 `transcribe.py` → mark `transcribed`
   - **transcribed** → pipeline.py 直接调用 LLM API + review-prompt.md 生成四段复盘报告 → mark `analyzed`
   - **analyzed** → 直接调 Feishu OpenAPI 发送交互式卡片 → 成功 mark `notified` → mark `done`
   - **发送失败** → mark `notify_err`，**不进入 done**，下轮重试

   **状态机**：`discovered → transcribed → analyzed → notified → done`
   失败标记对应 `*_err`（discovered_err/transcribe_err/analyze_err/notify_err），retry_count++；达到 max_retries 后不再处理。

#### Cleanup
4. 处理完成后删除本地视频文件，保留字幕和报告。

### Single Video Mode
从 URL 或 BVid 处理单条视频，跳过 discover 阶段：
```bash
# 使用 URL
python3 scripts/pipeline.py --url "https://www.bilibili.com/video/BVxxx"

# 使用 BVid
python3 scripts/pipeline.py --bvid "BVxxx"

# 单条模式，不推送飞书
python3 scripts/pipeline.py --url "https://www.bilibili.com/video/BVxxx" --no-notify
```

1. 从 B 站 API 获取视频元信息
2. 用 `yt-dlp` 下载视频到 `data/videos/`
3. 调 `transcribe.py` 转录
4. pipeline.py 直接调用 LLM API 生成四段复盘报告
5. 默认推送飞书；加 `--no-notify` 仅生成报告不推送

## 报告结构

LLM 按 `references/review-prompt.md` 生成 **四段** 复盘报告：

1. **大盘核心判断** — 趋势、关键位置、操作态度
2. **板块逐一梳理** — 强弱分组、操作结论、主播持仓
3. **个人操作&核心交易理念** — 仓位、铁律、交易体系
4. **后市操作总策略** — 周期判断、观察窗口、触发条件

## Gotchas
- **FunASR 首次运行**：需下载 2-3GB 模型，耐心等待
- **WBI 签名**：B 站 API 签名密钥每日更新，`bilibili_api.py` 自动缓存和刷新
- **FLV / MKV**：transcribe.py 自动抽 16k mono WAV
- **飞书发送**：使用交互式卡片（Interactive Card），超限自动缩减段落
- **重试上限**：`discover.max_retries`（默认 3）。失败超限的条目自动跳过
- **无 Cookie 模式**：当前仅获取公开投稿，无需 Cookie；如需下载需登录视频，配置 `config/cookies.txt`

## Key Files
- 配置：`config/up-list.yaml`（UP 主列表、飞书配置）
- B 站 API：`scripts/bilibili_api.py`（WBI 签名 + 投稿列表获取 + 视频信息查询）
- 发现：`scripts/discover.py`（扫描 UP 主新投稿）
- 转录：`scripts/transcribe.py`（FunASR 语音识别）
- 状态管理：`scripts/state.py`（状态机）
- 交易日：`scripts/trading_calendar.py`（A 股日历）
- 编排：`scripts/pipeline.py`（完整流水线，含 LLM 调用和飞书推送）
- 提示词：`references/review-prompt.md`
- 热词：`references/funasr-hotwords.txt`

## Prerequisites
- Python 3.11+
- `uv sync` 或 `pip install funasr modelscope torch torchaudio requests pyyaml`
- `ffmpeg -version` 可用
- `yt-dlp --version` 可用
- **LLM 配置**：`~/.clacky/config.yml` 中需配置 OpenAI-compatible API（base_url、api_key、model）
- **飞书配置**：`~/.clacky/channels.yml` 中需配置 feishu 频道（app_id、app_secret）

## State Machine
```
(new) → discovered → transcribed → analyzed → notified → done
                  ↓            ↓           ↓          ↓
           discovered_err  transcribe_err  analyze_err  notify_err
```
- 终态：`done`、`skipped_too_short`、`skipped_no_audio`
- 中间态：`discovered`/`transcribed`/`analyzed`/`notified`
- `retry_count >= max_retries` 的条目永久不再处理
- 发送失败 **不会** 进入 done，下轮自动重试
