"""
config.py — user-editable settings with sane defaults, persisted to a JSON file
next to the app so studio-specific thresholds survive restarts.
"""

from __future__ import annotations

import logging
import json
import os
from dataclasses import dataclass, asdict

log = logging.getLogger(__name__)


@dataclass
class Config:
    # Loudness
    target_lufs: float = -18.0
    lufs_tolerance: float = 0.5        # pass if |measured - target| <= tolerance
    true_peak_max: float = -1.0        # pass if measured true peak <= this (dBTP)

    # Silence (head + tail)
    silence_seconds: float = 2.0
    silence_tolerance: float = 0.5     # seconds
    silence_threshold_dbfs: float = -60.0

    # Format (the studio spec)
    expected_sample_rate: int = 48000
    expected_bits: int = 24
    check_format: bool = True

    # Marker names (literal words). Comparison is case-insensitive, trimmed.
    chapter_title_name: str = "Chapter Title"
    heading_name: str = "Heading"
    verse_word: str = "Verse"          # verse markers look like "Verse 1", "Verse 2"...

    # Behaviour
    require_chapter_title: bool = True
    require_heading: bool = False      # headings are optional / vary by chapter
    strict_verse_spelling: bool = True # flag "Vers 3", "verse3", wrong casing, etc.
    auto_mark_headings: bool = True    # create markers from PDF section headings
    show_quick_start: bool = True      # show the packaged-user guide at startup
    check_updates_at_startup: bool = True  # quietly check the official feed
    update_channel: str = "beta"      # beta receives beta + stable; stable only stable

    # ---------------------------------------------------------------------------
    # Toggle-able checks — enable/disable entire check categories
    # ---------------------------------------------------------------------------
    enable_format: bool = True         # check sample rate / bit depth
    enable_loudness: bool = True       # check integrated LUFS
    enable_true_peak: bool = True      # check true peak dBTP
    enable_head_silence: bool = True   # check head silence duration
    enable_tail_silence: bool = True   # check tail silence duration
    enable_markers: bool = True        # check marker presence, spelling, chapter title
    enable_verses: bool = True         # check verse completeness against KJV DB
    enable_script_verification: bool = False  # compare audio transcription against PDF script

    # Silence repair / mastering scope. These are independent so a studio can
    # enforce two seconds only at the front, only at the back, or at both ends.
    fix_head_silence: bool = True
    fix_tail_silence: bool = True

    # Mastering processing chain. Each "master_X" field feeds MasteringSettings.X
    # (see mastering_chain_settings). Make-up gain is always automatic.
    master_pre_normalize_lufs: float = -28.0
    master_apply_noise_gate: bool = True
    master_noise_gate_threshold_db: float = -60.0
    master_noise_gate_attack_ms: float = 5.0
    master_noise_gate_release_ms: float = 50.0
    master_highpass_freq: float = 80.0          # 0 = off
    master_low_shelf_hz: float = 100.0
    master_low_shelf_db: float = 0.0            # 0 = flat (off)
    master_high_shelf_hz: float = 8000.0
    master_high_shelf_db: float = 0.0           # 0 = flat (off)
    master_comp_threshold_db: float = -20.0
    master_comp_ratio: float = 2.0              # 1.0 = no compression
    master_comp_attack_ms: float = 10.0
    master_comp_release_ms: float = 50.0
    master_limiter_release_ms: float = 200.0

    # ---------------------------------------------------------------------------
    # VST3 plugin settings
    # ---------------------------------------------------------------------------
    use_vst_plugins: bool = False      # toggle to use VSTs instead of built-in effects
    vst_compressor_path: str = ""      # path to user's compressor VST3 plugin
    vst_limiter_path: str = ""         # path to user's limiter VST3 plugin
    vst_eq_path: str = ""              # path to user's EQ VST3 plugin
    vst_chain: list = None             # ordered list of {"name": str, "path": str} dicts

    def __post_init__(self):
        if self.vst_chain is None:
            self.vst_chain = []

    def mastering_chain_settings(self) -> dict:
        """The master_* fields as MasteringSettings keyword arguments."""
        return {name[len("master_"):]: getattr(self, name)
                for name in self.__dataclass_fields__
                if name.startswith("master_")}

    # ---------------------------------------------------------------------------
    # Script verification settings
    # ---------------------------------------------------------------------------
    whisper_mode: str = "local"        # "local" (openai-whisper) or "api" (OpenAI API)
    whisper_model: str = "large-v3"    # local model size; large-v3 recommended for Assamese accuracy
    whisper_language: str = "as"       # ISO code; "as" = Assamese, empty = auto-detect
    reader_id: str = ""                # optional narrator/profile for correction learning
    openai_api_key: str = ""           # API key for OpenAI Whisper API mode
    script_match_threshold: float = 0.6  # minimum similarity ratio to consider a match (0.0-1.0)
    alignment_backend: str = "auto"    # auto, whisper-script, or pause

    # Standalone transcription (audio -> text). Kept separate from the
    # verse-marker flow so a transcribe run never touches marker language.
    transcribe_model: str = "large-v3"      # quality tier; large-v3 = best
    transcribe_language: str = ""           # "" = auto-detect
    transcribe_device: str = "auto"         # auto, cuda, mps, cpu
    transcribe_word_level: bool = False     # flag uncertain words (slower)
    transcribe_high_accuracy: bool = False  # beam search + silence-hallucination guard
    transcribe_out_dir: str = ""           # "" = write beside the source file

    # OpenRouter review preferences only. Its key is session-only, never saved.
    ai_review_model: str = "openrouter/free"
    ai_review_free_only: bool = True
    ai_review_deny_collection: bool = True
    ai_review_report_language: str = "English"

    def save(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(asdict(self), f, indent=2)

    @classmethod
    def load(cls, path: str) -> "Config":
        if not os.path.isfile(path):
            return cls()
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
            return cls(**known)
        except Exception:
            log.exception("Could not read config %s; using defaults", path)
            return cls()


def default_config_path() -> str:
    base = os.path.join(os.path.expanduser("~"), ".bible_audio_checker")
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, "config.json")
