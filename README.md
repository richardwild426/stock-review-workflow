# Bilibili Stock Review Monitor

自动监控指定 B 站 UP 主的股市复盘视频投稿，转录分析后推送结构化复盘报告到飞书群。

## 功能

- **UP 主监控**：通过 B 站 API 定时获取指定 UP 主的最新投稿
- **WBI 签名**：自动处理 B 站 WBI 签名，密钥每日自动刷新
- **语音转录**：FunASR 高速中文 ASR（10 分钟音频约 22 秒）
- **结构化摘要**：大盘/板块/操作理念/后市策略 四段分析
- **飞书推送**：自动发送到指定群聊，每条视频独立推送
- **微信推送**：可选推送至微信用户（纯文本，需 openclacky weixin 渠道运行中）
- **交易日过滤**：自动跳过非交易日（周末、法定节假日）
- **状态机**：支持中断续跑、失败重试

## 安装

### 1. 系统依赖

```bash
brew install ffmpeg yt-dlp
```

### 2. Python 依赖

```bash
cd ~/ws/workflow/bilibili-monitor
uv sync
# 或 pip install -e .
```

### 3. 配置

编辑 `config/up-list.yaml`：

```yaml
watchlist:
  123456: "UP主昵称"

notify:
  lark_chat_id: "oc_xxxxxx"       # 飞书群聊 ID
  chat_id: "oc_xxxxxx"            # 飞书群聊 ID（同上，推荐用这个）
  max_message_chars: 30000        # 消息体最大字符数，超出则发送文件
  weixin_user_id: "xxx@im.wechat" # 微信用户 ID（可选，为空则不推微信）

monitor:
  max_pages: 3
  lookback_days: 7
  min_duration: 300
```

### 4. 创建 Cron 定时任务

```
创建定时任务：每个交易日 16:30 执行 bilibili-stock-monitor 扫描UP主
```

## 使用

### 手动触发

```
扫描UP主          # 立即执行扫描和处理
扫描UP主 --dry-run  # 只扫描不处理
```

### 命令行

```bash
# 扫描发现新视频
python3 scripts/discover.py --config config/up-list.yaml --state-file data/state.json

# 完整流水线
python3 scripts/pipeline.py --config config/up-list.yaml

# 检查交易日
python3 scripts/trading_calendar.py today
```

## 目录结构

```
bilibili-monitor/
├── SKILL.md                 # Skill 定义
├── README.md
├── pyproject.toml
├── scripts/
│   ├── bilibili_api.py      # B站 API + WBI 签名
│   ├── discover.py          # 发现新投稿
│   ├── transcribe.py        # 语音转录
│   ├── analyze.py           # 分析准备
│   ├── pipeline.py          # 完整流水线编排
│   ├── state.py             # 状态管理
│   └── trading_calendar.py  # A股交易日判断
├── references/
│   ├── up-list.yaml         # 配置（UP主列表、飞书）
│   ├── review-prompt.md     # 分析提示词
│   ├── analysis-rubric.md   # 分析评分细则
│   └── funasr-hotwords.txt  # ASR 热词
├── assets/
│   └── report-template.md   # 报告模板
├── config/
│   └── cookies.txt.example  # B站 cookies 模板
└── data/                    # 运行数据（gitignore）
    ├── videos/
    ├── subtitles/
    ├── reports/
    └── state.json
```

## 注意事项

- **FunASR 首次运行**：需下载约 2-3GB 模型
- **分析由 LLM 执行**：pipeline.py 直接调用 ~/.clacky/config.yml 中配置的 OpenAI-compatible API 生成报告
- **飞书发送**：直接使用 Feishu OpenAPI（读取 ~/.clacky/channels.yml），需配置 app_id/app_secret
- **微信发送**：通过 openclacky POST /api/channels/weixin/send，需 weixin 渠道处于 running 状态；openclacky 重启后 context_token 可能失效，需给 bot 发一条消息重新获取
- **Cookie 可选**：公开投稿无需 Cookie；需登录可见的视频才需要配置 cookies.txt
