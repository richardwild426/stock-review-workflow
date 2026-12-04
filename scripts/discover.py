#!/usr/bin/env python3
"""Discover new video submissions from watched UP creators.

Queries Bilibili API for each UP in the watchlist, filters by recency
and duration, then diff against state.json to find new or resumable items.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import yaml

# Append parent directory for imports
sys.path.insert(0, str(Path(__file__).parent))
from bilibili_api import BiliAPI
from state import StateStore

DEFAULT_MAX_PAGES = 3
DEFAULT_LOOKBACK_DAYS = 7
DEFAULT_MIN_DURATION = 300  # 5 minutes
DEFAULT_MAX_RETRIES = 3


def _ensure_browser_cookies(data_dir: Path) -> Path | None:
    """Export cookies from Chrome browser using yt-dlp.

    Returns path to cookies file, or None if extraction fails.
    """
    import subprocess

    cookies_path = data_dir / "browser_cookies.txt"

    try:
        result = subprocess.run(
            [
                "yt-dlp", "--cookies-from-browser", "chrome",
                "--cookies", str(cookies_path),
                "https://www.bilibili.com",
                "--skip-download", "--no-download",
            ],
            capture_output=True, text=True, timeout=30,
        )
        if cookies_path.exists() and cookies_path.stat().st_size > 0:
            return cookies_path
    except Exception:
        pass

    return None


class DiscoverResult(list):
    """扫描结果：本身是 video dict 的 list（兼容 pipeline.py 调用），
    另带 failed_ups 属性记录本轮扫描失败的 UP 主。"""

    def __init__(self, videos=(), failed_ups=None):
        super().__init__(videos)
        self.failed_ups: list[dict] = failed_ups or []


def discover_new_videos(config_path: Path, state_file: Path,
                        latest_only: bool = False) -> DiscoverResult:
    """Scan all watched UPs for new videos not yet processed.

    Args:
        latest_only: If True, only take the latest video per UP.
                     If False (default), take all videos within lookback window.

    Returns DiscoverResult: video dicts ready for pipeline processing,
        with .failed_ups = [{"uid", "name", "error"}] for UPs whose scan
        failed this round (e.g. -352 风控在退避重试后仍失败).
    """
    cfg = yaml.safe_load(config_path.read_text())
    watchlist = cfg.get("watchlist", {})

    if not watchlist:
        print("[WARN] 未配置 watchlist，请在 config/up-list.yaml 中添加 UP 主 UID",
              file=sys.stderr)
        return DiscoverResult(failed_ups=[])

    monitor_cfg = cfg.get("monitor", {})
    max_pages = int(monitor_cfg.get("max_pages", DEFAULT_MAX_PAGES))
    lookback_days = int(monitor_cfg.get("lookback_days", DEFAULT_LOOKBACK_DAYS))
    min_duration = int(monitor_cfg.get("min_duration", DEFAULT_MIN_DURATION))
    max_retries = int((cfg.get("discover") or {}).get("max_retries", DEFAULT_MAX_RETRIES))
    title_exclude_keywords = list((cfg.get("discover") or {}).get("title_exclude_keywords", []))
    # -352/-412 风控退避重试间隔（秒），默认 [5, 10, 20]，即最多 3 次重试
    retry_backoff = [int(s) for s in (cfg.get("discover") or {}).get(
        "retry_backoff", [5, 10, 20]
    )]

    store = StateStore(state_file)

    # Try to get cookies from browser or config file
    data_dir = Path("data")
    data_dir.mkdir(parents=True, exist_ok=True)
    cookies_file = None

    # Priority 1: config/cookies.txt (user-provided)
    config_cookies = config_path.parent.parent / "config" / "cookies.txt"
    if config_cookies.exists():
        cookies_file = config_cookies
    # Priority 2: export from Chrome
    else:
        cached = data_dir / "browser_cookies.txt"
        # Re-export if cache is older than 24 hours or doesn't exist
        if not cached.exists() or (time.time() - cached.stat().st_mtime) > 86400:
            print("[INFO] 正在从 Chrome 导出 Cookie...", file=sys.stderr)
            cookies_file = _ensure_browser_cookies(data_dir)
        elif cached.exists():
            cookies_file = cached

    api = BiliAPI(cache_dir=data_dir / "cache", cookies_file=cookies_file,
                  retry_backoff=retry_backoff)

    all_candidates = []
    failed_ups = []
    for uid_str, nickname in watchlist.items():
        uid = int(uid_str)
        print(f"[INFO] 扫描 UP 主 {uid} ({nickname})...", file=sys.stderr)
        try:
            videos = api.get_all_recent_archives(
                uid, max_pages=max_pages, lookback_days=lookback_days
            )
            # Filter by minimum duration
            videos = [v for v in videos if v["duration"] >= min_duration]

            # Filter by title exclude keywords
            if title_exclude_keywords:
                original_count = len(videos)
                videos = [
                    v for v in videos
                    if not any(kw in v.get("title", "") for kw in title_exclude_keywords)
                ]
                excluded_count = original_count - len(videos)
                if excluded_count > 0:
                    print(f"  -> 标题过滤排除 {excluded_count} 个视频", file=sys.stderr)

            # Only keep the latest video per UP (API returns newest first)
            if latest_only:
                if videos:
                    latest = videos[0]
                    all_candidates.append(latest)
                    print(f"  -> 最新视频: {latest.get('title', '')} (共 {len(videos)} 个符合条件的视频，仅取最新)", file=sys.stderr)
                else:
                    print(f"  -> 无符合条件的视频", file=sys.stderr)
            else:
                all_candidates.extend(videos)
                print(f"  -> 找到 {len(videos)} 个待处理视频", file=sys.stderr)
        except Exception as e:
            print(f"[ERROR] UP 主 {uid} ({nickname}) 本轮扫描失败: {e}",
                  file=sys.stderr)
            failed_ups.append({"uid": uid_str, "name": nickname, "error": str(e)})

    if failed_ups:
        print(f"[WARN] 本轮有 {len(failed_ups)}/{len(watchlist)} 个 UP 主扫描失败，"
              f"建议稍后补跑: "
              + ", ".join(f"{f['name']}({f['uid']})" for f in failed_ups),
              file=sys.stderr)

    if not all_candidates:
        print("[INFO] 未发现新的待处理视频", file=sys.stderr)
        return DiscoverResult(failed_ups=failed_ups)

    print(f"[INFO] 共扫描到 {len(all_candidates)} 个视频", file=sys.stderr)

    # Diff against state: skip terminal and max-retry entries
    new_videos = []
    for v in all_candidates:
        bvid = v["bvid"]
        if store.is_terminal(bvid):
            continue
        if store.should_skip_retry(bvid, max_retries):
            continue
        # Add state info for resume if exists
        entry = store.get(bvid)
        if entry:
            v["_state"] = entry
        new_videos.append(v)

    return DiscoverResult(new_videos, failed_ups)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Discover new UP creator video submissions")
    p.add_argument("--config", type=Path, default=Path("config/up-list.yaml"),
                   help="up-list.yaml 路径")
    p.add_argument("--state-file", type=Path, default=Path("data/state.json"))
    p.add_argument("--dry-run", action="store_true",
                   help="只打印发现结果，不标记 discovered")
    args = p.parse_args(argv)

    videos = discover_new_videos(args.config, args.state_file)
    failed_ups = getattr(videos, "failed_ups", [])

    json.dump(videos, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")

    print(f"[SUMMARY] 发现 {len(videos)} 个待处理视频", file=sys.stderr)
    if failed_ups:
        print(f"[SUMMARY] 扫描失败 UP 主 {len(failed_ups)} 个: "
              + ", ".join(f"{f['name']}({f['uid']})" for f in failed_ups),
              file=sys.stderr)
    return 0 if videos else 1


if __name__ == "__main__":
    raise SystemExit(main())
