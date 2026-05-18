#!/usr/bin/env python3
"""State machine for video processing pipeline.

Maintains data/state.json with per-video status tracking.
Supports idempotent resume from any intermediate step.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Terminal states: done, or explicitly skipped
TERMINAL_STATES = {"done", "skipped_too_short", "skipped_no_audio"}

VALID_STATES = {
    "discovered", "transcribed", "analyzed", "notified", "done",
    "discovered_err", "transcribe_err", "analyze_err", "notify_err",
    "skipped_too_short", "skipped_no_audio",
}


class StateStore:
    """JSON-backed state store for video processing pipeline."""

    def __init__(self, state_file: Path):
        self.state_file = Path(state_file)
        self._data: dict = self._load()

    def _load(self) -> dict:
        if self.state_file.exists():
            try:
                return json.loads(self.state_file.read_text() or "{}")
            except (json.JSONDecodeError, ValueError):
                return {}
        return {}

    def save(self):
        """Persist state to disk atomically."""
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2))
        tmp.rename(self.state_file)

    def get(self, bvid: str) -> dict | None:
        """Get state entry for a video."""
        return self._data.get(bvid)

    def mark(self, bvid: str, status: str, **extra):
        """Update state for a video.

        Args:
            bvid: Video identifier
            status: New status (must be in VALID_STATES)
            **extra: Additional fields to store (retry_count, report, error, etc.)
        """
        if status not in VALID_STATES:
            raise ValueError(f"Invalid status '{status}', must be one of {VALID_STATES}")

        entry = self._data.setdefault(bvid, {})
        entry["status"] = status
        entry["retry_count"] = entry.get("retry_count", 0)
        # Increment retry count on error states
        if status.endswith("_err"):
            entry["retry_count"] += 1
        for k, v in extra.items():
            entry[k] = v
        self._data[bvid] = entry
        self.save()

    def is_terminal(self, bvid: str) -> bool:
        """Check if a video is in a terminal state."""
        entry = self._data.get(bvid)
        if not entry:
            return False
        return entry.get("status") in TERMINAL_STATES

    def should_skip_retry(self, bvid: str, max_retries: int) -> bool:
        """Check if a video should be skipped due to max retries."""
        entry = self._data.get(bvid)
        if not entry:
            return False
        return entry.get("retry_count", 0) >= max_retries

    def list_pending(self) -> list[dict]:
        """List all non-terminal, non-exhausted entries."""
        return [
            {**{"bvid": k}, **v}
            for k, v in self._data.items()
            if v.get("status") not in TERMINAL_STATES
        ]

    def reset(self, bvid: str | None = None):
        """Reset state for a specific video or all videos."""
        if bvid:
            self._data.pop(bvid, None)
        else:
            self._data.clear()
        self.save()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Manage pipeline state")
    p.add_argument("action", choices=["get", "mark", "list", "reset"])
    p.add_argument("bvid", nargs="?", help="Video BVid")
    p.add_argument("--state-file", type=Path, default=Path("data/state.json"))
    p.add_argument("--status", help="New status (for mark action)")
    p.add_argument("--extra", type=json.loads, default={},
                   help='Extra fields as JSON (e.g. {"retry_count":0})')
    args = p.parse_args(argv)

    store = StateStore(args.state_file)

    if args.action == "get":
        if not args.bvid:
            print("Error: bvid required for 'get'", file=sys.stderr)
            return 1
        entry = store.get(args.bvid)
        if entry:
            print(json.dumps(entry, ensure_ascii=False))
        else:
            print("null")
        return 0

    elif args.action == "mark":
        if not args.bvid or not args.status:
            print("Error: bvid and --status required for 'mark'", file=sys.stderr)
            return 1
        store.mark(args.bvid, args.status, **args.extra)
        print(f"Marked {args.bvid} -> {args.status}")
        return 0

    elif args.action == "list":
        pending = store.list_pending()
        print(json.dumps(pending, ensure_ascii=False, indent=2))
        return 0

    elif args.action == "reset":
        store.reset(args.bvid)
        print(f"Reset {'all' if not args.bvid else args.bvid}")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
