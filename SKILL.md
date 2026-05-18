---
name: bilibili-stock-monitor
description: "Monitor specified Bilibili UP creators for new stock review videos, analyze them and push structured reports to Feishu. Trigger on: \"UP主监控\", \"bilibili monitor\", \"stock review monitor\", \"UP主复盘\", \"监控UP主\", \"bilibili stock monitor\", \"扫描UP主\". Also runs as a daily cron job on trading days."
---

# Bilibili Stock Review Monitor

## Purpose
定时监控指定 UP 主的 B 站投稿动态，发现新的股市复盘视频后自动下载、转录、分析并推送结构化复盘报告到飞书群。

## Quick Start

### 手动触发
- `扫描UP主` / `UP主监控` — 立即执行一次扫描和处理
- `扫描UP主 --dry-run` — 只扫描不处理
- `处理单个视频 https://www.bilibili.com/video/BVxxx` — 单条模式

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

### Full Pipeline (cron / scan mode)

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
   - **transcribed** → 读字幕 + 参考 `references/review-prompt.md` 生成五段复盘报告 → mark `analyzed`
   - **analyzed** → 通过 lark-im 技能发送飞书消息 → mark `notified` → mark `done`

   **状态机**：`discovered → transcribed → analyzed → notified → done`
   失败标记 `*_err`，retry_count++；达到 max_retries 后不再处理。

#### Cleanup
4. 处理完成后删除本地视频文件，保留字幕和报告。

### Single Video Mode
跳过 discover 和 state，不写飞书除非用户要求：
1. 用 `yt-dlp` 下载视频到 `data/videos/`
2. 调 `transcribe.py` 转录
3. 读字幕 + review-prompt.md 生成报告
4. 展示报告（用户确认后再决定是否推送飞书）

## Gotchas
- **FunASR 首次运行**：需下载 2-3GB 模型，耐心等待
- **WBI 签名**：B 站 API 签名密钥每日更新，`bilibili_api.py` 自动缓存和刷新
- **FLV / MKV**：transcribe.py 自动抽 16k mono WAV
- **飞书发送**：报告 ≤ max_message_chars 发文本，超长发文件
- **重试上限**：`discover.max_retries`（默认 3）。失败超限的条目自动跳过
- **无 Cookie 模式**：当前仅获取公开投稿，无需 Cookie；如需下载需登录视频，配置 `config/cookies.txt`

## Key Files
- 配置：`config/up-list.yaml`（UP 主列表、飞书配置）
- B 站 API：`scripts/bilibili_api.py`（WBI 签名 + 投稿列表获取）
- 发现：`scripts/discover.py`（扫描 UP 主新投稿）
- 转录：`scripts/transcribe.py`（FunASR 语音识别）
- 状态管理：`scripts/state.py`（状态机）
- 交易日：`scripts/trading_calendar.py`（A 股日历）
- 编排：`scripts/pipeline.py`（完整流水线）
- 提示词：`references/review-prompt.md`
- 热词：`references/funasr-hotwords.txt`

## Prerequisites
- Python 3.11+
- `uv sync` 或 `pip install funasr modelscope torch torchaudio requests pyyaml`
- `ffmpeg -version` 可用
- `yt-dlp --version` 可用
- lark-im 技能已认证（飞书发送）

## State Machine
```
(new) → discovered → transcribed → analyzed → notified → done
                  ↓            ↓           ↓          ↓
              *_err（失败标记后跳过当轮，下轮重新返回，retry_count++）
```
- 终态：`done`、`skipped_too_short`、`skipped_no_audio`（discover 不再返回）
- 中间态：`discovered`/`transcribed`/`analyzed`/`notified`（discover 仍返回，附 `_state`，按现状续跑）
- `retry_count >= max_retries` 的条目永久不再返回
