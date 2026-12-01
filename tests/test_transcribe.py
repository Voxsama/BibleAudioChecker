"""
test_transcribe.py — pure-logic checks for the transcription export helpers
and device selection (no model weights, no network).

Run:  python3 -m tests.test_transcribe
"""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine.transcriber import (
    TranscriptionResult, TranscriptionSegment,
    _srt_ts, write_srt, write_txt, detect_device)

TMP = tempfile.mkdtemp(prefix="bac_transcribe_test_")
FAILS = []


def check(cond, msg):
    print("  [%s] %s" % ("ok  " if cond else "FAIL", msg))
    if not cond:
        FAILS.append(msg)


def main():
    print("transcriber: _srt_ts")
    check(_srt_ts(0.5) == "00:00:00,500", "0.5 -> 00:00:00,500")
    check(_srt_ts(3661.45) == "01:01:01,450", "3661.45 -> 01:01:01,450")
    check(_srt_ts(0) == "00:00:00,000", "0 -> 00:00:00,000")
    check(_srt_ts(-3) == "00:00:00,000", "negative clamps to 00:00:00,000")

    print("transcriber: write_srt")
    result = TranscriptionResult(
        segments=[
            TranscriptionSegment(verse_number=1, start_s=0.0, end_s=1.5, text="First verse."),
            TranscriptionSegment(verse_number=2, start_s=2.0, end_s=3.0, text=""),
            TranscriptionSegment(verse_number=3, start_s=4.0, end_s=5.25, text="Third verse."),
        ])
    srt_path = os.path.join(TMP, "out.srt")
    check(write_srt(result, srt_path) == srt_path, "write_srt returns the path")
    with open(srt_path, encoding="utf-8-sig") as stream:
        srt = stream.read()
    lines = srt.splitlines()
    check(lines[0] == "1", "first entry is indexed 1")
    check(lines[1] == "00:00:00,000 --> 00:00:01,500", "entry 1 timestamps")
    check(lines[2] == "First verse.", "entry 1 text")
    check(lines[3] == "", "blank line between entries")
    check(lines[4] == "2", "empty-text segment is skipped (next index is 2, not 3)")
    check(lines[5] == "00:00:04,000 --> 00:00:05,250", "entry 2 timestamps")
    check(lines[6] == "Third verse.", "entry 2 text")
    check(len(lines) == 7, "file holds exactly two numbered entries")

    print("transcriber: write_txt")
    result.full_text = "First verse. Third verse."
    txt_path = os.path.join(TMP, "out.txt")
    write_txt(result, txt_path, model_name="tiny", source_path="book.wav")
    with open(txt_path, encoding="utf-8-sig") as stream:
        txt = stream.read()
    check("Source: book.wav" in txt, "header has the Source line")
    check("Model: tiny" in txt, "header has the Model line")
    check("First verse. Third verse." in txt, "full text body is present")

    print("transcriber: detect_device")
    dev = detect_device("auto")
    check(dev in ("cuda", "mps", "cpu"), "auto returns %s" % dev)
    try:
        import torch
    except ImportError:
        print("  [skip] torch not installed; device fallback checks skipped")
    else:
        expected = "cuda" if torch.cuda.is_available() else "cpu"
        check(detect_device("cuda") == expected, "forced cuda -> %s" % expected)

    print("transcriber: TranscriptionResult default")
    check(TranscriptionResult().duration_s == 0.0, "duration_s defaults to 0.0")
    check(TranscriptionResult().model_used == "", "model_used defaults to ''")

    print("transcriber: accuracy options")
    from engine.transcriber import Transcriber
    tr = Transcriber(mode="local", model="large-v3", high_accuracy=True,
                     prompt_text="Genesis 1:1", word_level=True)
    check(tr.high_accuracy is True, "high_accuracy flag stored")
    check(tr.prompt_text == "Genesis 1:1", "prompt_text stored")
    check(tr.word_level is True, "word_level flag stored")
    check(tr.device_pref == "auto", "device defaults to auto")
    check(Transcriber(mode="api", api_model="gpt-4o-transcribe").api_model
          == "gpt-4o-transcribe", "cloud api_model stored")
    from engine.config import Config
    check(Config().transcribe_high_accuracy is False,
          "transcribe_high_accuracy defaults to off")

    print("\n" + "=" * 50)
    if FAILS:
        print("RESULT: %d assertion(s) FAILED" % len(FAILS))
        for f in FAILS:
            print("   - " + f)
        return 1
    print("RESULT: ALL ASSERTIONS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
