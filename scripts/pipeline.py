#!/usr/bin/env python3
"""Pipeline orchestrator for the full video processing workflow.

Discovers new videos → downloads → transcribes → analyzes → pushes to Feishu.
Can be run as a cron job or manually triggered.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import yaml

# Append parent directory for imports
sys.path.insert(0, str(Path(__file__).parent))
from state import StateStore
from trading_calendar import is_trading_day

PROJECT_ROOT = Path(__file__).parent.parent
DATA_DIR = PROJECT_ROOT / "data"
VIDEOS_DIR = DATA_DIR / "videos"
SUBTITLES_DIR = DATA_DIR / "subtitles"
REPORTS_DIR = DATA_DIR / "reports"


def download_video(bvid: str, page_url: str) -> Path | None:
    """Download a Bilibili video using yt-dlp.

    Returns the path to the downloaded video file.
    """
    VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
    output_template = str(VIDEOS_DIR / f"{bvid}.%(ext)s")

    cmd = [
        "yt-dlp",
        "-f", "bv*+ba/best",
        "--merge-output-format", "mp4",
        "-o", output_template,
        "--no-playlist",
        page_url,
    ]

    # Try with cookies if available
    cookies_file = PROJECT_ROOT / "config" / "cookies.txt"
    if cookies_file.exists():
        cmd.extend(["--cookies", str(cookies_file)])

    print(f"[INFO] 下载视频: {page_url}", file=sys.stderr)
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)

    if result.returncode != 0:
        print(f"[ERROR] 下载失败: {result.stderr[-500:]}", file=sys.stderr)
        return None

    # Find downloaded file
    for ext in (".mp4", ".flv", ".mkv"):
        video_path = VIDEOS_DIR / f"{bvid}{ext}"
        if video_path.exists():
            return video_path

    # Fallback: find any new file in videos dir
    for f in VIDEOS_DIR.iterdir():
        if f.name.startswith(bvid) and f.suffix in (".mp4", ".flv", ".mkv"):
            return f

    print("[ERROR] 下载完成但找不到视频文件", file=sys.stderr)
    return None


def transcribe_video(video_path: Path, bvid: str) -> tuple[Path, str] | None:
    """Transcribe video using transcribe.py.

    Returns (subtitle_file_path, method) or None on failure.
    """
    cmd = [
        sys.executable, str(PROJECT_ROOT / "scripts" / "transcribe.py"),
        str(video_path),
        "--out-dir", str(SUBTITLES_DIR),
        "--hotwords", str(PROJECT_ROOT / "references" / "funasr-hotwords.txt"),
        "--state-file", str(DATA_DIR / "state.json"),
        "--bvid", bvid,
    ]

    result = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    if result.returncode != 0:
        print(f"[ERROR] 转录失败: {result.stderr[-500:]}", file=sys.stderr)
        return None

    # Find subtitle file
    for f in SUBTITLES_DIR.iterdir():
        if f.suffix == ".txt" and f.stat().st_mtime > video_path.stat().st_mtime - 10:
            return f, "L1"  # Method is tracked by state.py

    print("[ERROR] 转录完成但找不到字幕文件", file=sys.stderr)
    return None


def call_llm(system_prompt: str, user_content: str,
              model_config: dict | None = None) -> str:
    """Call LLM API to generate analysis report.

    Uses model config from ~/.clacky/config.yml by default.
    """
    cfg_file = Path.home() / ".clacky" / "config.yml"
    if not model_config:
        if not cfg_file.exists():
            raise RuntimeError(f"Clacky config not found: {cfg_file}")
        clacky_cfg = yaml.safe_load(cfg_file.read_text())
        models = clacky_cfg.get("models", [])
        # Use first model, prefer qwen or default
        model_config = models[0] if models else {}
        for m in models:
            if m.get("type") == "default":
                model_config = m
                break

    base_url = model_config.get("base_url", "")
    api_key = model_config.get("api_key", "")
    model_name = model_config.get("model", "qwen-plus")

    if not api_key:
        raise RuntimeError("LLM API key not configured")

    import requests

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    # OpenAI-compatible chat completions API
    api_url = base_url.rstrip("/") + "/chat/completions"

    payload = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        "temperature": 0.3,
        "max_tokens": 4000,
    }

    resp = requests.post(api_url, headers=headers, json=payload, timeout=120)
    resp.raise_for_status()
    data = resp.json()

    # Extract response content
    choices = data.get("choices", [])
    if not choices:
        raise RuntimeError(f"LLM returned empty response: {data}")

    return choices[0].get("message", {}).get("content", "")


def analyze_and_report(subtitle_file: Path, bvid: str,
                       video_info: dict) -> Path | None:
    """Analyze video subtitles using LLM and generate structured report.

    Uses review-prompt.md as system prompt for stock market analysis.
    """
    subtitle_text = subtitle_file.read_text(encoding="utf-8")

    # Load analysis prompt
    prompt_file = PROJECT_ROOT / "references" / "review-prompt.md"
    if not prompt_file.exists():
        print(f"[ERROR] 分析提示词不存在: {prompt_file}", file=sys.stderr)
        return None

    system_prompt = prompt_file.read_text(encoding="utf-8")

    date_str = datetime.fromtimestamp(video_info.get("pubdate", 0)).strftime("%Y-%m-%d")
    report_name = f"{date_str}_{video_info.get('owner_name', 'unknown')}_{bvid[:8]}"
    report_file = REPORTS_DIR / f"{report_name}.md"

    report_header = (
        f"# {date_str} 复盘 - {video_info.get('owner_name', '')}\n\n"
        f"> 视频：{video_info.get('title', '')}\n"
        f"> 来源：{video_info.get('page_url', '')}\n\n"
    )

    # Call LLM to generate analysis
    try:
        print(f"[INFO] 正在调用 LLM 分析字幕 ({len(subtitle_text)} 字符)...", file=sys.stderr)
        analysis_result = call_llm(system_prompt, subtitle_text)
    except Exception as e:
        print(f"[ERROR] LLM 分析失败: {e}", file=sys.stderr)
        return None

    # Write final report
    report_file.parent.mkdir(parents=True, exist_ok=True)
    report_file.write_text(
        report_header + analysis_result,
        encoding="utf-8",
    )

    print(f"[INFO] 分析报告已生成: {report_file.name}", file=sys.stderr)
    return report_file


def _get_feishu_token(domain: str, app_id: str, app_secret: str) -> str | None:
    """Get Feishu tenant_access_token."""
    import requests
    token_resp = requests.post(
        f"{domain}/open-apis/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": app_secret},
        timeout=10,
    )
    token_data = token_resp.json()
    if token_data.get("code") != 0:
        print(f"[ERROR] 获取 token 失败: {token_data}", file=sys.stderr)
        return None
    return token_data["tenant_access_token"]


def _load_feishu_config() -> tuple[str, str, str] | None:
    """Load Feishu config from channels.yml. Returns (app_id, app_secret, domain) or None."""
    cfg_file = Path.home() / ".clacky" / "channels.yml"
    if not cfg_file.exists():
        print(f"[ERROR] 飞书配置文件不存在: {cfg_file}", file=sys.stderr)
        return None

    ch_cfg = yaml.safe_load(cfg_file.read_text())
    feishu = ch_cfg.get("channels", {}).get("feishu", {})
    app_id = feishu.get("app_id", "")
    app_secret = feishu.get("app_secret", "")
    domain = feishu.get("domain", "https://open.feishu.cn")

    if not app_id or not app_secret:
        print("[ERROR] 飞书 app_id/app_secret 未配置", file=sys.stderr)
        return None
    return app_id, app_secret, domain


def _parse_report_sections(report_content: str) -> tuple[str, list[tuple[str, str]]]:
    """Parse report into title and (heading, content) sections.

    Returns (title, [(heading, content), ...]).
    """
    lines = report_content.split("\n")
    title = ""
    sections: list[tuple[str, str]] = []
    current_heading = ""
    current_body: list[str] = []

    header_lines: list[str] = []
    started = False

    for line in lines:
        # Extract title from first H1
        if line.startswith("# ") and not title:
            title = line[2:].strip()
            continue
        # Skip blockquote header lines
        if line.startswith("> ") and not started:
            header_lines.append(line[2:].strip())
            continue
        if line.strip() == "" and not started:
            continue
        # H2/H3 headings mark section boundaries
        if line.startswith("### ") or line.startswith("## "):
            started = True
            if current_heading and current_body:
                sections.append((current_heading, "\n".join(current_body).strip()))
            current_heading = line.lstrip("#").strip()
            current_body = []
            continue
        if line.startswith("## "):
            started = True
            if current_heading and current_body:
                sections.append((current_heading, "\n".join(current_body).strip()))
            current_heading = line.lstrip("#").strip()
            current_body = []
            continue
        started = True
        current_body.append(line)

    if current_heading and current_body:
        sections.append((current_heading, "\n".join(current_body).strip()))

    # Add video info to title if available
    if header_lines:
        video_info = " | ".join(header_lines[:2])
        if video_info:
            title = f"{title}\n{video_info}"

    return title, sections


def _build_card(card_title: str, sections: list[tuple[str, str]],
                source_info: str = "",
                max_sections: int = 6) -> dict:
    """Build a Feishu interactive card from parsed sections."""
    elements = []

    # Source line if available
    if source_info:
        elements.append({
            "tag": "markdown",
            "content": source_info,
        })
        elements.append({"tag": "hr"})

    # Limit sections to avoid card size limits
    for heading, content in sections[:max_sections]:
        elements.append({
            "tag": "markdown",
            "content": f"**{heading}**\n{content}",
        })

    if len(sections) > max_sections:
        elements.append({
            "tag": "markdown",
            "content": "\n...（内容过长，请查看完整报告文件）",
        })

    elements.append({"tag": "hr"})

    card = {
        "config": {
            "wide_screen_mode": True,
        },
        "header": {
            "title": {
                "content": card_title,
                "tag": "plain_text",
            },
            "template": "blue",
        },
        "elements": elements,
    }
    return card


def push_to_feishu(report_content: str, chat_id: str,
                   video_info: dict, max_chars: int = 30000) -> bool:
    """Push report to Feishu group chat as an interactive card."""
    cfg = _load_feishu_config()
    if not cfg:
        return False
    app_id, app_secret, domain = cfg

    try:
        import requests
    except ImportError:
        print("[ERROR] 缺少 requests 模块", file=sys.stderr)
        return False

    token = _get_feishu_token(domain, app_id, app_secret)
    if not token:
        return False

    # Build card title from video info
    date_str = datetime.fromtimestamp(video_info.get("pubdate", 0)).strftime("%Y-%m-%d")
    owner_name = video_info.get("owner_name", "未知UP主")
    card_title = f"{date_str}  {owner_name}"

    # Parse report into structured sections
    report_title, sections = _parse_report_sections(report_content)

    # Build card - header shows "日期  UP主", body shows source info
    # Build card - try with all sections first, fall back to fewer if too large
    for max_s in [8, 6, 4, 2]:
        card = _build_card(card_title, sections, source_info=report_title, max_sections=max_s)
        card_json = json.dumps(card, ensure_ascii=False)
        if len(card_json) <= 28000:  # Feishu card size limit
            break

    # Send as interactive card message
    msg_resp = requests.post(
        f"{domain}/open-apis/im/v1/messages?receive_id_type=chat_id",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "receive_id": chat_id,
            "msg_type": "interactive",
            "content": card_json,
        },
        timeout=15,
    )
    msg_data = msg_resp.json()
    if msg_data.get("code") != 0:
        print(f"[ERROR] 飞书卡片发送失败: {msg_data}", file=sys.stderr)
        return False

    print(f"[INFO] 已推送卡片至飞书群聊 {chat_id}", file=sys.stderr)
    return True


def push_to_weixin(report_content: str, user_id: str) -> bool:
    """Push report to a Weixin user via openclacky channel API."""
    if not user_id:
        print("[ERROR] 微信 user_id 未配置", file=sys.stderr)
        return False

    try:
        import requests
    except ImportError:
        print("[ERROR] 缺少 requests 模块", file=sys.stderr)
        return False

    # Truncate if too long (Weixin has message size limits)
    max_len = 20000
    if len(report_content) > max_len:
        report_content = report_content[:max_len] + "\n...（内容过长，已截断）"

    resp = requests.post(
        "http://127.0.0.1:7070/api/channels/weixin/send",
        headers={"Content-Type": "application/json"},
        json={"message": report_content, "user_id": user_id},
        timeout=30,
    )
    data = resp.json()
    if resp.status_code == 200 and data.get("ok"):
        print(f"[INFO] 已推送至微信用户 {user_id[:12]}...", file=sys.stderr)
        return True

    error = data.get("message", data.get("error", "未知错误"))
    print(f"[ERROR] 微信推送失败 (HTTP {resp.status_code}): {error}", file=sys.stderr)
    return False


def cleanup_video(video_path: Path):
    """Remove downloaded video file after processing."""
    try:
        if video_path and video_path.exists():
            video_path.unlink()
            print(f"[INFO] 已清理视频文件: {video_path.name}", file=sys.stderr)
    except OSError as e:
        print(f"[WARN] 清理视频文件失败: {e}", file=sys.stderr)


def process_single_video(video_info: dict, config: dict,
                         dry_run: bool = False,
                         skip_notify: bool = False,
                         override_chat_id: str | None = None,
                         override_weixin_uid: str | None = None) -> dict:
    """Process a single video through the full pipeline.

    Returns a result dict with status and details.
    """
    bvid = video_info["bvid"]
    store = StateStore(DATA_DIR / "state.json")
    result = {"bvid": bvid, "title": video_info.get("title", ""), "status": "pending"}
    video_path = None

    if dry_run:
        print(f"[DRY RUN] 跳过处理: {bvid} - {video_info.get('title', '')}",
              file=sys.stderr)
        result["status"] = "dry_run"
        return result

    try:
        # Step 1: Download
        current_state = store.get(bvid)
        if not current_state or current_state.get("status") in (None, "discovered", "discovered_err"):
            store.mark(bvid, "discovered")
            video_path = download_video(bvid, video_info.get("page_url", ""))
            if not video_path:
                store.mark(bvid, "discovered_err", error="下载失败")
                result["status"] = "download_failed"
                return result
        else:
            video_path = VIDEOS_DIR / f"{bvid}.mp4"
            if not video_path.exists():
                # Try other extensions
                found = False
                for ext in (".mp4", ".flv", ".mkv"):
                    p = VIDEOS_DIR / f"{bvid}{ext}"
                    if p.exists():
                        video_path = p
                        found = True
                        break
                if not found:
                    video_path = download_video(bvid, video_info.get("page_url", ""))
                    if not video_path:
                        store.mark(bvid, "discovered_err", error="下载失败")
                        result["status"] = "download_failed"
                        return result

        # Step 2: Transcribe
        current_state = store.get(bvid)
        if current_state and current_state.get("status") == "discovered":
            transcribe_result = transcribe_video(video_path, bvid)
            if not transcribe_result:
                store.mark(bvid, "transcribe_err", error="转录失败")
                cleanup_video(video_path)
                result["status"] = "transcribe_failed"
                return result

            subtitle_file, method = transcribe_result
            store.mark(bvid, "transcribed", method=method,
                       subtitle_file=str(subtitle_file),
                       subtitle_length=len(subtitle_file.read_text(encoding="utf-8")))

        # Step 3: Analyze (LLM generates report)
        current_state = store.get(bvid)
        if current_state and current_state.get("status") == "transcribed":
            report_file = analyze_and_report(
                Path(current_state["subtitle_file"]), bvid, video_info
            )
            if not report_file:
                store.mark(bvid, "analyze_err", error="LLM 分析失败")
                cleanup_video(video_path)
                result["status"] = "analyze_failed"
                return result
            store.mark(bvid, "analyzed", report_file=str(report_file))

        # Step 4: Push to Feishu (skip if single-video mode with skip_notify)
        current_state = store.get(bvid)
        if current_state and current_state.get("status") == "analyzed":
            if skip_notify:
                print(f"[INFO] 跳过飞书推送 (单条模式)", file=sys.stderr)
                cleanup_video(video_path)
                result["status"] = "done_no_notify"
                return result

            report_file = Path(current_state["report_file"])
            report_content = report_file.read_text(encoding="utf-8")

            # Priority: CLI argument > config chat_id > config lark_chat_id (legacy)
            notify_cfg = config.get("notify", {})
            chat_id = override_chat_id
            if not chat_id:
                chat_id = notify_cfg.get("chat_id", "") or notify_cfg.get("lark_chat_id", "")
            max_chars = int(notify_cfg.get("max_message_chars", 30000))

            if not chat_id:
                store.mark(bvid, "notify_err", error="飞书 chat_id 未配置")
                cleanup_video(video_path)
                result["status"] = "notify_failed"
                return result

            # Weixin push (CLI arg > config)
            weixin_uid = override_weixin_uid or notify_cfg.get("weixin_user_id", "")
            if weixin_uid and not skip_notify:
                push_to_weixin(report_content, weixin_uid)

            # Feishu push
            send_ok = push_to_feishu(report_content, chat_id, video_info, max_chars)
            if not send_ok:
                store.mark(bvid, "notify_err", error="飞书发送失败")
                cleanup_video(video_path)
                result["status"] = "notify_failed"
                return result
            store.mark(bvid, "notified")

        # Step 5: Done + cleanup
        store.mark(bvid, "done")
        cleanup_video(video_path)
        result["status"] = "done"

    except Exception as e:
        print(f"[ERROR] 处理 {bvid} 时异常: {e}", file=sys.stderr)
        current_state = store.get(bvid)
        status = current_state.get("status") if current_state else None
        if status in ("discovered", "discovered_err"):
            store.mark(bvid, "discovered_err", error=str(e))
        elif status == "transcribed":
            store.mark(bvid, "analyze_err", error=str(e))
        elif status in ("analyzed", "notified"):
            store.mark(bvid, "notify_err", error=str(e))
        else:
            store.mark(bvid, "discovered_err", error=str(e))
        cleanup_video(video_path)
        result["status"] = f"error: {e}"

    return result


def extract_bvid_from_url(url: str) -> str:
    """Extract BVid from a Bilibili video URL.

    Supports formats like:
    - https://www.bilibili.com/video/BV1xx4y1c7mF
    - https://b23.tv/xxx (short link, not resolved here)
    - BV1xx4y1c7mF (raw BVid)
    """
    if url.startswith("BV") or url.startswith("bv"):
        return url
    # Extract from URL
    import re
    match = re.search(r"(BV[\w]+)", url)
    if match:
        return match.group(1)
    raise ValueError(f"无法从 URL 提取 BVid: {url}")


def main(argv: list[str] | None = None) -> int:
    """Main pipeline entry point."""
    p = argparse.ArgumentParser(
        description="Full pipeline: discover → download → transcribe → analyze → push"
    )
    p.add_argument("--config", type=Path,
                   default=Path("config/up-list.yaml"))
    p.add_argument("--state-file", type=Path,
                   default=Path("data/state.json"))
    p.add_argument("--dry-run", action="store_true",
                   help="只扫描不处理")
    p.add_argument("--skip-trading-check", action="store_true",
                   help="跳过交易日检查")
    p.add_argument("--bvid", type=str,
                   help="只处理指定 BVid（单条模式，跳过 discover）")
    p.add_argument("--url", type=str,
                   help="B 站视频 URL（单条模式，跳过 discover）")
    p.add_argument("--no-notify", action="store_true",
                   help="单条模式下不推送飞书")
    p.add_argument("--latest-only", action="store_true",
                   help="扫描模式下只处理最新的 1 个视频（定时任务推荐）")
    p.add_argument("--chat-id", type=str,
                   help="飞书群聊 ID（覆盖配置文件中的 lark_chat_id）")
    p.add_argument("--weixin-user-id", type=str,
                   help="微信用户 ID（覆盖配置文件中的 weixin_user_id）")
    args = p.parse_args(argv)

    if not args.config.exists():
        print(f"Error: 配置文件不存在: {args.config}", file=sys.stderr)
        return 1

    import yaml
    config = yaml.safe_load(args.config.read_text())
    store = StateStore(args.state_file)

    # --- Single video mode: skip discover ---
    if args.bvid or args.url:
        bvid = args.bvid or extract_bvid_from_url(args.url)
        page_url = args.url or f"https://www.bilibili.com/video/{bvid}"

        # Fetch video metadata from Bilibili API
        from bilibili_api import get_video_info
        video_meta = get_video_info(bvid)
        if not video_meta:
            print(f"[ERROR] 无法获取视频信息: {bvid}", file=sys.stderr)
            return 1

        video_info = {
            "bvid": bvid,
            "page_url": page_url,
            "title": video_meta.get("title", ""),
            "owner_name": video_meta.get("owner", {}).get("name", ""),
            "uid": video_meta.get("owner", {}).get("mid", ""),
            "pubdate": video_meta.get("pubdate", 0),
        }

        skip_notify = args.no_notify
        result = process_single_video(video_info, config,
                                      dry_run=args.dry_run,
                                      skip_notify=skip_notify,
                                      override_chat_id=args.chat_id,
                                      override_weixin_uid=args.weixin_user_id)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["status"] in ("done", "done_no_notify", "dry_run") else 1

    # --- Scan mode: discover new videos from watchlist ---
    # Trading day check
    if not args.skip_trading_check:
        if not is_trading_day():
            print("[INFO] 今天不是交易日，跳过执行", file=sys.stderr)
            return 0

    # Run discover
    from discover import discover_new_videos
    videos = discover_new_videos(args.config, args.state_file)

    if not videos:
        print("[INFO] 没有待处理的视频", file=sys.stderr)
        return 0

    # For cron/daily mode: keep only the single most recent video
    if args.latest_only:
        videos = [max(videos, key=lambda v: v.get("pubdate", 0))]
        print(f"[INFO] latest-only 模式，仅处理最新视频", file=sys.stderr)

    print(f"[INFO] 开始处理 {len(videos)} 个视频...", file=sys.stderr)

    results = []
    for video in videos:
        if args.bvid and video["bvid"] != args.bvid:
            continue
        result = process_single_video(video, config, args.dry_run,
                                      override_chat_id=args.chat_id,
                                      override_weixin_uid=args.weixin_user_id)
        results.append(result)

    # Summary
    done = sum(1 for r in results if r["status"] == "done")
    failed = len(results) - done
    print(f"\n[SUMMARY] 处理完成: 成功 {done}, 失败 {failed}", file=sys.stderr)

    # Print results as JSON
    json.dump(results, sys.stdout, ensure_ascii=False, indent=2)
    print()

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
