#!/usr/bin/env python3
"""Transcribe video audio to text using FunASR.

Pipeline: video file -> extract audio -> FunASR ASR -> subtitle text
Supports embedded subtitles extraction (L1), fallback to ASR (L3).
Auto-handles FLV/MKV containers.
"""
from __future__ import annotations

import argparse
import hashlib
import subprocess
import sys
import tempfile
from pathlib import Path

# Append parent directory for imports
sys.path.insert(0, str(Path(__file__).parent))
from state import StateStore


def extract_embedded_subtitles(video_path: Path, out_dir: Path) -> Path | None:
    """Try to extract embedded subtitles (L1)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    sha = hashlib.sha1(str(video_path).encode()).hexdigest()[:12]
    srt_path = out_dir / f"{sha}.srt"
    txt_path = out_dir / f"{sha}.txt"

    # Try to extract subtitle stream
    result = subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(video_path),
            "-map", "0:s:0", "-c:s", "srt",
            str(srt_path),
        ],
        capture_output=True, text=True, timeout=120,
    )
    if result.returncode == 0 and srt_path.exists() and srt_path.stat().st_size > 100:
        # Convert SRT to plain text
        result2 = subprocess.run(
            [
                "ffmpeg", "-y", "-i", str(srt_path),
                "-f", "srt", str(txt_path),
            ],
            capture_output=True, text=True, timeout=60,
        )
        if result2.returncode == 0:
            # Extract only text lines from SRT
            text_lines = []
            with open(txt_path, encoding="utf-8", errors="ignore") as f:
                skip = False
                for line in f:
                    line = line.strip()
                    if not line:
                        skip = False
                        continue
                    if "-->" in line:
                        skip = True
                        continue
                    if line.isdigit():
                        continue
                    if not skip:
                        text_lines.append(line)
            text = " ".join(text_lines)
            txt_path.write_text(text, encoding="utf-8")
            return txt_path
    return None


def extract_audio_wav(video_path: Path, out_dir: Path) -> Path:
    """Extract 16kHz mono WAV from video."""
    out_dir.mkdir(parents=True, exist_ok=True)
    sha = hashlib.sha1(str(video_path).encode()).hexdigest()[:12]
    wav_path = out_dir / f"{sha}.wav"
    if wav_path.exists():
        return wav_path

    result = subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(video_path),
            "-ac", "1", "-ar", "16000", "-acodec", "pcm_s16le",
            str(wav_path),
        ],
        capture_output=True, text=True, timeout=600,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg audio extraction failed: {result.stderr}")
    return wav_path


def transcribe_with_funasr(wav_path: Path, out_dir: Path,
                           hotwords_file: Path | None = None) -> Path:
    """Transcribe audio using FunASR."""
    try:
        from funasr import AutoModel
    except ImportError:
        raise RuntimeError(
            "FunASR not installed. Run: pip install funasr modelscope torch torchaudio"
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    sha = hashlib.sha1(str(wav_path).encode()).hexdigest()[:12]
    txt_path = out_dir / f"{sha}.txt"

    # Load hotwords if available
    hotwords = []
    if hotwords_file and hotwords_file.exists():
        hotwords = [
            line.strip()
            for line in hotwords_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    model_kwargs = {
        "model": "paraformer-zh",
        "vad_model": "fsmn-vad",
        "punc_model": "ct-punc",
        "device": "cpu",  # Can be changed to "cuda" if available
    }
    if hotwords:
        model_kwargs["hotword"] = " ".join(hotwords)

    model = AutoModel(**model_kwargs)
    result = model.generate(input=str(wav_path))

    if result and len(result) > 0:
        text = result[0].get("text", "").strip()
        txt_path.write_text(text, encoding="utf-8")
        return txt_path
    raise RuntimeError("FunASR returned empty result")


def transcribe_video(video_path: Path, out_dir: Path,
                     hotwords_file: Path | None = None) -> tuple[Path, str]:
    """Full transcription pipeline: L1 embedded subtitles -> L3 FunASR.

    Returns (txt_file_path, method_used) where method is "L1" or "L3".
    """
    # L1: Try embedded subtitles
    txt_path = extract_embedded_subtitles(video_path, out_dir)
    if txt_path and len(txt_path.read_text(encoding="utf-8").strip()) > 100:
        return txt_path, "L1"

    # L3: FunASR transcription
    wav_path = extract_audio_wav(video_path, out_dir)
    txt_path = transcribe_with_funasr(wav_path, out_dir, hotwords_file)

    # Clean up WAV
    try:
        wav_path.unlink()
    except OSError:
        pass

    return txt_path, "L3"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Transcribe video audio to text")
    p.add_argument("video_path", type=Path, help="Path to video file")
    p.add_argument("--out-dir", type=Path, default=Path("data/subtitles"))
    p.add_argument("--hotwords", type=Path,
                   default=Path("references/funasr-hotwords.txt"))
    p.add_argument("--state-file", type=Path, default=Path("data/state.json"))
    p.add_argument("--bvid", type=str,
                   help="BVid for state tracking")
    args = p.parse_args(argv)

    if not args.video_path.exists():
        print(f"Error: Video file not found: {args.video_path}", file=sys.stderr)
        return 1

    try:
        txt_path, method = transcribe_video(args.video_path, args.out_dir, args.hotwords)
        text = txt_path.read_text(encoding="utf-8")
        text_len = len(text)
        print(f"[INFO] 转录完成 ({method}), 字幕长度: {text_len} 字符", file=sys.stderr)

        if args.bvid and text_len > 0:
            store = StateStore(args.state_file)
            store.mark(args.bvid, "transcribed", method=method,
                       subtitle_file=str(txt_path), subtitle_length=text_len)

        return 0 if text_len > 0 else 1
    except Exception as e:
        print(f"[ERROR] 转录失败: {e}", file=sys.stderr)
        if args.bvid:
            store = StateStore(args.state_file)
            store.mark(args.bvid, "transcribe_err", error=str(e))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
