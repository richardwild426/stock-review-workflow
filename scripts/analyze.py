#!/usr/bin/env python3
"""Generate structured analysis report from transcribed subtitles.

This module is kept for backward compatibility. The actual LLM analysis
is now handled directly by pipeline.py's analyze_and_report() function,
which calls the LLM API configured in ~/.clacky/config.yml.

Usage:
  python3 scripts/analyze.py --bvid BVxxx --subtitle-file data/subtitles/xxx.txt
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

# Append parent directory for imports
sys.path.insert(0, str(Path(__file__).parent))
from state import StateStore

# Minimum subtitle length for meaningful analysis
MIN_SUBTITLE_CHARS = 200


def generate_placeholder_report(video_info: dict, reason: str = "字幕过短") -> str:
    """Generate a placeholder report when analysis is not possible."""
    date_str = datetime.fromtimestamp(video_info.get("pubdate", 0)).strftime("%Y-%m-%d")
    return (
        f"# {date_str} 复盘 - {video_info.get('owner_name', '')}\n\n"
        f"> 视频：{video_info.get('title', '')}\n"
        f"> 来源：{video_info.get('page_url', '')}\n\n"
        f"**未生成详细复盘**：{reason}\n"
        f"字幕内容仅 {video_info.get('subtitle_length', 0)} 字符，"
        f"低于最低分析阈值。"
    )


def main(argv: list[str] | None = None) -> int:
    """Analyze subtitle text using LLM and generate report.

    Delegates to pipeline.py's call_llm() function for actual analysis.
    """
    p = argparse.ArgumentParser(
        description="Analyze transcribed subtitles with LLM"
    )
    p.add_argument("--bvid", type=str, required=True)
    p.add_argument("--state-file", type=Path, default=Path("data/state.json"))
    p.add_argument("--subtitle-file", type=Path,
                   help="Path to subtitle text file")
    p.add_argument("--prompt-file", type=Path,
                   default=Path("references/review-prompt.md"))
    p.add_argument("--out-dir", type=Path, default=Path("data/reports"),
                   help="Output directory for reports")
    p.add_argument("--video-info", type=json.loads, default={},
                   help='Video metadata as JSON')
    args = p.parse_args(argv)

    store = StateStore(args.state_file)

    if not args.subtitle_file or not args.subtitle_file.exists():
        print(f"Error: Subtitle file not found: {args.subtitle_file}",
              file=sys.stderr)
        return 1

    subtitle_text = args.subtitle_file.read_text(encoding="utf-8")
    print(f"[INFO] 字幕长度: {len(subtitle_text)} 字符", file=sys.stderr)

    if len(subtitle_text) < MIN_SUBTITLE_CHARS:
        print(f"[WARN] 字幕过短，跳过详细分析", file=sys.stderr)
        store.mark(args.bvid, "skipped_too_short",
                   reason=f"字幕仅 {len(subtitle_text)} 字符")
        return 1

    # Load analysis prompt
    if not args.prompt_file.exists():
        print(f"[ERROR] 分析提示词不存在: {args.prompt_file}", file=sys.stderr)
        return 1

    system_prompt = args.prompt_file.read_text(encoding="utf-8")

    # Delegate to pipeline.py's LLM function
    from pipeline import call_llm

    try:
        print(f"[INFO] 正在调用 LLM 分析字幕 ({len(subtitle_text)} 字符)...", file=sys.stderr)
        analysis_result = call_llm(system_prompt, subtitle_text)
    except Exception as e:
        print(f"[ERROR] LLM 分析失败: {e}", file=sys.stderr)
        return 1

    # Build report header
    video_info = args.video_info
    date_str = datetime.fromtimestamp(video_info.get("pubdate", 0)).strftime("%Y-%m-%d")
    report_name = f"{date_str}_{video_info.get('owner_name', 'unknown')}_{args.bvid[:8]}"
    report_file = args.out_dir / f"{report_name}.md"

    report_header = (
        f"# {date_str} 复盘 - {video_info.get('owner_name', '')}\n\n"
        f"> 视频：{video_info.get('title', '')}\n"
        f"> 来源：{video_info.get('page_url', '')}\n\n"
    )

    # Write report
    report_file.parent.mkdir(parents=True, exist_ok=True)
    report_file.write_text(report_header + analysis_result, encoding="utf-8")

    print(f"[INFO] 分析报告已生成: {report_file.name}", file=sys.stderr)
    store.mark(args.bvid, "analyzed", report_file=str(report_file))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
