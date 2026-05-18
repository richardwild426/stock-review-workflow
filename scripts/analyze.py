#!/usr/bin/env python3
"""Generate structured analysis report from transcribed subtitles.

Uses LLM to analyze the subtitle text and produce a 5-section review report.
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


def load_prompt_template(path: Path) -> str:
    """Load the analysis prompt template."""
    return path.read_text(encoding="utf-8")


def generate_report(subtitle_text: str, video_info: dict,
                    prompt_template: str) -> str:
    """Generate analysis report using LLM.

    This function calls the LLM to analyze the subtitle text.
    The LLM call is delegated to the Clacky agent via the skill workflow.

    Returns the report markdown string.
    """
    # The actual LLM call is handled by the skill workflow (SKILL.md instructs
    # the agent to generate the report). This function is a placeholder that
    # returns instructions for the agent.

    date_str = datetime.fromtimestamp(video_info.get("pubdate", 0)).strftime("%Y-%m-%d")
    title = video_info.get("title", "")
    owner = video_info.get("owner_name", "")

    report_header = f"# {date_str} 复盘 - {owner}\n\n> 视频：{title}\n> 来源：{video_info.get('page_url', '')}\n\n"

    # Return the analysis request for the agent to handle
    return report_header + f"{{REPORT_PLACEHOLDER:{len(subtitle_text)} chars}}"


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
    """Print analysis request for the agent workflow."""
    p = argparse.ArgumentParser(
        description="Prepare for LLM analysis of transcribed subtitles"
    )
    p.add_argument("--bvid", type=str, required=True)
    p.add_argument("--state-file", type=Path, default=Path("data/state.json"))
    p.add_argument("--subtitle-file", type=Path,
                   help="Path to subtitle text file")
    p.add_argument("--prompt-file", type=Path,
                   default=Path("references/review-prompt.md"))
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

    # Print subtitle text and prompt for the agent to process
    print("[ANALYSIS_READY]", file=sys.stderr)
    print(f"__SUBTITLE_START__\n{subtitle_text}\n__SUBTITLE_END__")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
