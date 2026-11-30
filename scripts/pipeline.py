#!/usr/bin/env python3
"""Pipeline orchestrator for the full video processing workflow.

Discovers new videos → downloads → transcribes → analyzes → pushes to Feishu.
Can be run as a cron job or manually triggered.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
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

    Uses model config from config/llm.yml by default.
    """
    cfg_file = Path(__file__).resolve().parent.parent / "config" / "llm.yml"
    if not model_config:
        if not cfg_file.exists():
            raise RuntimeError(f"LLM config not found: {cfg_file}")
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
        "max_tokens": 32000,
    }

    last_error = None
    for attempt in range(3):
        try:
            resp = requests.post(api_url, headers=headers, json=payload, timeout=120)
            resp.raise_for_status()
            data = resp.json()
            break
        except requests.RequestException as exc:
            last_error = exc
            if attempt == 2:
                raise
            wait_seconds = 2 ** attempt
            print(
                f"[WARN] LLM 请求失败，第 {attempt + 1} 次重试前等待 {wait_seconds}s: {exc}",
                file=sys.stderr,
            )
            time.sleep(wait_seconds)
    else:
        raise last_error or RuntimeError("LLM request failed")

    # Extract response content
    choices = data.get("choices", [])
    if not choices:
        raise RuntimeError(f"LLM returned empty response: {data}")

    message = choices[0].get("message", {})
    content = message.get("content", "") or ""
    # Fallback: some models return reasoning in 'reasoning' field instead of content
    if not content.strip():
        reasoning = message.get("reasoning", "") or ""
        if reasoning.strip():
            content = reasoning.strip()
            print(f"[WARN] LLM 返回空 content，使用 reasoning 字段作为内容", file=sys.stderr)
        else:
            raise RuntimeError(f"LLM returned empty content: {data}")
    return content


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


def _load_webhook_url(config: dict) -> str | None:
    """Load Feishu custom bot webhook URL from up-list.yaml config."""
    notify_cfg = config.get("notify", {})
    webhook_url = notify_cfg.get("webhook_url", "")
    if not webhook_url:
        print("[ERROR] 飞书 webhook_url 未配置，请在 config/up-list.yaml 中设置", file=sys.stderr)
        return None
    return webhook_url


def _parse_report_sections(report_content: str) -> tuple[str, list[tuple[str, str]]]:
    """Parse report into title and (heading, content) sections.

    Returns (title, [(heading, content), ...]).
    Handles both Markdown headings (## heading) and Chinese numeral headings (一、heading).
    """
    lines = report_content.split("\n")
    title = ""
    sections: list[tuple[str, str]] = []
    current_heading = ""
    current_body: list[str] = []

    header_lines: list[str] = []
    started = False

    # Chinese numeral pattern for section headings (with or without bold markers)
    cn_num_pattern = re.compile(r'^\*{0,2}[一二三四五六七八九十]+、\s*(.+?)\*{0,2}$')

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
        
        # Check for section heading patterns
        heading_match = None
        
        # Markdown headings (#, ##, or ###). The report title is consumed above;
        # later single-hash headings are section headings such as "# 一、...".
        if line.startswith("### ") or line.startswith("## ") or line.startswith("# "):
            started = True
            heading_match = line.lstrip("#").strip()
        # Chinese numeral headings (一、大盘核心判断) — always check, not just after started
        else:
            m = cn_num_pattern.match(line.strip())
            if m:
                heading_match = m.group(0)
        
        if heading_match:
            # Save previous section
            if current_heading and current_body:
                sections.append((current_heading, "\n".join(current_body).strip()))
            current_heading = heading_match
            current_body = []
            continue
        
        started = True
        current_body.append(line)

    # Save last section
    if current_heading and current_body:
        sections.append((current_heading, "\n".join(current_body).strip()))

    # Add video info to title if available
    if header_lines:
        video_info = " | ".join(header_lines[:2])
        if video_info:
            title = f"{title}\n{video_info}"

    return title, sections


def push_to_feishu(report_content: str, config: dict,
                   video_info: dict, max_chars: int = 30000) -> bool:
    """Push report to Feishu group chat via custom bot webhook (v2), as an interactive card."""
    webhook_url = _load_webhook_url(config)
    if not webhook_url:
        return False

    try:
        import requests
    except ImportError:
        print("[ERROR] 缺少 requests 模块", file=sys.stderr)
        return False

    # Parse report into structured sections
    report_title, sections = _parse_report_sections(report_content)

    date_str = datetime.fromtimestamp(video_info.get("pubdate", 0)).strftime("%Y-%m-%d")
    owner_name = video_info.get("owner_name", "未知UP主")
    title_str = f"{date_str}  {owner_name}"

    # Build card elements
    elements: list[dict] = []

    # Source info
    source_lines = []
    if report_title:
        for line in report_title.split("\n"):
            line = line.strip()
            if line.startswith(("视频：", "来源：", "BV号：")):
                source_lines.append(line)
    if source_lines:
        elements.append({
            "tag": "div",
            "text": {"tag": "lark_md", "content": "\n".join(source_lines)},
        })
        elements.append({"tag": "hr"})

    # Sections as markdown divs
    max_sections = 8
    for heading, content in sections[:max_sections]:
        md_text = f"**{heading}**\n{content}"
        elements.append({
            "tag": "div",
            "text": {"tag": "lark_md", "content": md_text},
        })

    if len(sections) > max_sections:
        elements.append({
            "tag": "div",
            "text": {"tag": "plain_text", "content": "…（内容过长，请查看完整报告文件）"},
        })

    # Build card object
    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title_str},
            "template": "blue",
        },
        "elements": elements,
    }

    # For v2 webhook: card is a top-level field (NOT nested in content)
    payload = {"msg_type": "interactive", "card": card}
    payload_json = json.dumps(payload, ensure_ascii=False)

    # If payload too large, reduce sections
    if len(payload_json) > 28000:
        elements = elements[:10]
        elements.append({
            "tag": "div",
            "text": {"tag": "plain_text", "content": "…（内容过长，请查看完整报告文件）"},
        })
        card["elements"] = elements
        payload["card"] = card
        payload_json = json.dumps(payload, ensure_ascii=False)

    resp = requests.post(webhook_url, data=payload_json.encode("utf-8"),
                         headers={"Content-Type": "application/json"}, timeout=15)
    resp_data = resp.json()
    if resp_data.get("code") != 0 and resp_data.get("StatusCode") != 0:
        print(f"[ERROR] 飞书 Webhook 发送失败: {resp_data}", file=sys.stderr)
        return False

    print(f"[INFO] 已推送卡片至飞书群聊 (Webhook)", file=sys.stderr)
    return True


def _format_weixin_message(report_content: str, video_info: dict) -> str:
    """Format report content for Weixin with best-practice styling."""
    report_title, sections = _parse_report_sections(report_content)

    date_str = datetime.fromtimestamp(video_info.get("pubdate", 0)).strftime("%Y-%m-%d")
    owner_name = video_info.get("owner_name", "未知UP主")

    # Chinese numeral mapping
    cn_nums = ["一", "二", "三", "四", "五", "六", "七", "八", "九", "十"]

    lines = []

    # Header
    lines.append(f"■ {date_str} 复盘 · {owner_name}")
    lines.append("")

    # Source info
    source_added = False
    if report_title:
        for line in report_title.split("\n"):
            line = line.strip()
            if line.startswith(("视频：", "来源：", "BV号：")):
                lines.append(line)
                source_added = True
    if source_added:
        lines.append("")
    lines.append("──────────────")
    lines.append("")

    # Sections
    max_sections = 10
    for i, (heading, content) in enumerate(sections[:max_sections], 1):
        cn_num = cn_nums[i - 1] if i <= 10 else str(i)

        # Remove existing numbering from heading if present (e.g., "一、" or "1.")
        clean_heading = heading
        clean_heading = re.sub(r'^[一二三四五六七八九十]+、\s*', '', clean_heading)
        clean_heading = re.sub(r'^\d+[.、]\s*', '', clean_heading)

        # Section title
        lines.append(f"■ {cn_num}、{clean_heading}")
        lines.append("")

        # Parse sub-items by ◆
        content_text = content.strip()

        if "◆" in content_text:
            sub_items = content_text.split("◆")
        else:
            # Split by bullet markers or sentences
            sub_items = content_text.split("\n")
            sub_items = [s.strip().lstrip("•-*.· ") for s in sub_items if s.strip()]

        for sub in sub_items:
            sub = sub.strip()
            if not sub:
                continue

            # Split long sub-items into smaller paragraphs (~60 chars per line)
            if "：" in sub:
                key, val = sub.split("：", 1)
                key = key.strip().lstrip("•-*.· ")
                val = val.strip()

                if val:
                    lines.append(f"  ◆ {key}：")
                    # Break long value into chunks
                    if len(val) > 80:
                        chunks = _break_text(val, chunk_size=70)
                        for chunk in chunks:
                            lines.append(f"    {chunk}")
                    else:
                        lines.append(f"    {val}")
                else:
                    # Header-only item (no content after colon)
                    lines.append(f"  ◆ {key}")
            else:
                # No colon, treat as content paragraph
                text = sub.lstrip("•-*.· ")
                if len(text) > 80:
                    chunks = _break_text(text, chunk_size=70)
                    for chunk in chunks:
                        lines.append(f"  {chunk}")
                else:
                    lines.append(f"  {text}")

            lines.append("")

        lines.append("──────────────")
        lines.append("")

    if len(sections) > max_sections:
        lines.append("…（内容过长，请查看完整报告文件）")
        lines.append("")

    return "\n".join(lines)


def _break_text(text: str, chunk_size: int = 70) -> list[str]:
    """Break long text into readable chunks at natural boundaries."""
    if len(text) <= chunk_size:
        return [text]

    chunks = []
    remaining = text

    while len(remaining) > chunk_size:
        # Find best break point near chunk_size
        break_pos = chunk_size

        # Try to break at sentence endings
        for punct in ["。", "；", "，", "！", "？"]:
            pos = remaining.rfind(punct, 0, break_pos + 10)
            if pos > chunk_size // 2:
                break_pos = pos + 1
                break

        chunks.append(remaining[:break_pos].strip())
        remaining = remaining[break_pos:].strip()

    if remaining:
        chunks.append(remaining)

    return chunks


def push_to_weixin(report_content: str, user_id: str, video_info: dict) -> bool:
    """Push report to a Weixin user via openclacky channel API with formatted styling."""
    if not user_id:
        print("[ERROR] 微信 user_id 未配置", file=sys.stderr)
        return False

    try:
        import requests
    except ImportError:
        print("[ERROR] 缺少 requests 模块", file=sys.stderr)
        return False

    # Format message with structured styling
    formatted_msg = _format_weixin_message(report_content, video_info)

    # Truncate if too long (Weixin has message size limits)
    max_len = 20000
    if len(formatted_msg) > max_len:
        formatted_msg = formatted_msg[:max_len] + "\n\n…（内容过长，已截断）"

    resp = requests.post(
        "http://127.0.0.1:7070/api/channels/weixin/send",
        headers={"Content-Type": "application/json"},
        json={"message": formatted_msg, "user_id": user_id},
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
                         override_weixin_uid: str | None = None,
                         force: bool = False) -> dict:
    """Process a single video through the full pipeline.

    Returns a result dict with status and details.
    """
    bvid = video_info["bvid"]
    store = StateStore(DATA_DIR / "state.json")
    result = {"bvid": bvid, "title": video_info.get("title", ""), "status": "pending"}
    video_path = None
    notify_cfg = config.get("notify", {})
    max_chars = notify_cfg.get("max_message_chars", 30000)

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
        can_analyze = (
            current_state
            and current_state.get("subtitle_file")
            and Path(current_state["subtitle_file"]).exists()
            and current_state.get("status") in (
                "transcribed", "analyze_err", "notify_err", "done"
            )
            and (current_state.get("status") != "done" or force)
        )
        if can_analyze:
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
        should_push = (current_state and current_state.get("status") == "analyzed") or \
                      (force and current_state and current_state.get("status") == "done" and
                       current_state.get("report_file"))
        if should_push:
            if skip_notify:
                print(f"[INFO] 跳过飞书推送 (单条模式)", file=sys.stderr)
                cleanup_video(video_path)
                result["status"] = "done_no_notify"
                return result

            notify_cfg = config.get("notify", {})
            report_file = Path(current_state["report_file"])
            report_content = report_file.read_text(encoding="utf-8")

            # Weixin push (CLI arg > config)
            weixin_uid = override_weixin_uid or notify_cfg.get("weixin_user_id", "")
            if weixin_uid and not skip_notify:
                push_to_weixin(report_content, weixin_uid, video_info)

            # Feishu push via webhook
            send_ok = push_to_feishu(report_content, config, video_info, max_chars)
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
    p.add_argument("--force", action="store_true",
                   help="强制重新处理（包括重新推送），即使状态已是 done")
    p.add_argument("--all", action="store_true",
                   help="扫描所有视频（默认仅取每个UP主最新一条）")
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
                                      override_weixin_uid=args.weixin_user_id,
                                      force=args.force)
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
    videos = discover_new_videos(args.config, args.state_file,
                                 latest_only=not args.all)

    print(f"[INFO] 开始处理 {len(videos)} 个视频...", file=sys.stderr)

    results = []
    for video in videos:
        if args.bvid and video["bvid"] != args.bvid:
            continue
        result = process_single_video(video, config, args.dry_run,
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
