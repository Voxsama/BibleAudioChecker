"""
transcriber.py — speech-to-text engine for Bible audio verification.

Two modes:
  1. LOCAL: uses openai-whisper (runs on CPU/GPU locally, no internet needed)
  2. API:   uses OpenAI's Whisper API (requires API key + internet, better accuracy)

Supports all Indian languages via Whisper's multilingual models:
  Hindi, Tamil, Telugu, Kannada, Malayalam, Bengali, Marathi, Gujarati,
  Punjabi, Urdu, Odia, Assamese, Nepali, Sanskrit, etc.

Usage:
  transcriber = Transcriber(mode="local", model="medium", language="hi")
  result = transcriber.transcribe_segment(wav_path, start_s=12.5, end_s=45.2)
  print(result.text)
"""

from __future__ import annotations

import os
import struct
import subprocess
import tempfile
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from .wavio import read_wav_info, read_pcm

_LOCAL_MODEL_CACHE = {}

def detect_device(pref: str = "auto") -> str:
    """Pick the best compute device for Whisper (cuda > mps > cpu)."""
    try:
        import torch
    except Exception:
        return "cpu"
    pref = (pref or "auto").lower()
    if pref == "auto":
        if torch.cuda.is_available():
            return "cuda"
        if getattr(torch.backends, "mps", None) is not None and torch.backends.mps.is_available():
            return "mps"
        return "cpu"
    if pref == "cuda" and torch.cuda.is_available():
        return "cuda"
    if pref == "mps" and getattr(torch.backends, "mps", None) is not None and torch.backends.mps.is_available():
        return "mps"
    return "cpu"



# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------
@dataclass
class TranscriptionSegment:
    """A single transcribed audio segment."""
    verse_number: int = 0          # which verse this segment corresponds to
    start_s: float = 0.0           # start time in the WAV
    end_s: float = 0.0             # end time in the WAV
    text: str = ""                 # transcribed text
    language: str = ""             # detected/specified language
    confidence: float = 0.0        # average confidence (0.0-1.0) if available


@dataclass
class TranscriptionResult:
    """Full transcription result for a file."""
    segments: List[TranscriptionSegment] = field(default_factory=list)
    full_text: str = ""
    language: str = ""
    error: str = ""
    duration_s: float = 0.0
    model_used: str = ""

    @property
    def ok(self) -> bool:
        return not self.error and len(self.segments) > 0


@dataclass
class LanguageCandidate:
    code: str
    name: str
    confidence: float


@dataclass
class LanguageDetectionResult:
    language: str = ""
    language_name: str = ""
    confidence: float = 0.0
    candidates: List[LanguageCandidate] = field(default_factory=list)
    raw_language: str = ""
    raw_language_name: str = ""
    raw_confidence: float = 0.0
    resolution_source: str = ""
    resolution_note: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.language) and not self.error


class TranscriberError(RuntimeError):
    pass

def _srt_ts(seconds: float) -> str:
    """Seconds -> SRT timestamp HH:MM:SS,mmm."""
    if seconds < 0:
        seconds = 0.0
    ms = int(round(seconds * 1000))
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    sec, milli = divmod(rem, 1000)
    return "%02d:%02d:%02d,%03d" % (h, m, sec, milli)

def write_srt(result: "TranscriptionResult", path: str) -> str:
    """Write a .srt subtitle file from a transcription. Returns `path`."""
    lines: List[str] = []
    idx = 0
    for seg in result.segments:
        text = (seg.text or "").strip()
        if not text:
            continue
        idx += 1
        lines.append(str(idx))
        lines.append("%s --> %s" % (_srt_ts(seg.start_s), _srt_ts(seg.end_s)))
        lines.append(text)
        lines.append("")
    with open(path, "w", encoding="utf-8-sig") as stream:
        stream.write("\n".join(lines).rstrip("\n") + "\n")
    return path

def write_txt(result: "TranscriptionResult", path: str,
              model_name: str = "", source_path: str = "") -> str:
    """Write a readable .txt transcript (native script) with a header."""
    from .languages import whisper_language_options
    lang_name = ""
    if result.language:
        lang_name = whisper_language_options().get(result.language, result.language)
    lines = []
    lines.append("Transcript")
    lines.append("Source: %s" % (source_path or "(unknown)"))
    lines.append("Language: %s" % (lang_name or result.language or "auto"))
    if model_name:
        lines.append("Model: %s" % model_name)
    if result.duration_s:
        lines.append("Duration: %s" % _srt_ts(result.duration_s))
    lines.append("")
    lines.append(result.full_text or "")
    with open(path, "w", encoding="utf-8") as stream:
        stream.write("\n".join(lines) + "\n")
    return path



# ---------------------------------------------------------------------------
# Audio segment extraction (write a temp WAV for a time range)
# ---------------------------------------------------------------------------
def _extract_segment_wav(src_path: str, start_s: float, end_s: float,
                         dst_path: str) -> None:
    """Extract a time range from a WAV file and write it as a new WAV.

    Uses raw PCM reading from wavio to handle 24-bit/EXTENSIBLE formats.
    Writes a standard 16-bit PCM WAV that Whisper can read.
    """
    info = read_wav_info(src_path)
    sr = info.sample_rate
    sw = info.sampwidth
    ch = info.channels

    start_frame = max(0, int(start_s * sr))
    end_frame = min(info.n_frames, int(end_s * sr))
    n_frames = end_frame - start_frame

    if n_frames <= 0:
        raise TranscriberError("Segment is empty (%.2fs - %.2fs)" % (start_s, end_s))

    raw = read_pcm(src_path, info, start_frame, n_frames)

    # Convert to 16-bit mono PCM for Whisper compatibility
    samples_16 = _to_16bit_mono(raw, sw, ch)

    # Write standard WAV header + data
    _write_wav_16bit(dst_path, samples_16, sr)


def _to_16bit_mono(raw: bytes, sw: int, ch: int) -> bytes:
    """Convert raw PCM bytes (any bit depth, any channels) to 16-bit mono."""
    # First: decode to list of integers at original bit depth
    frame_count = len(raw) // (sw * ch)
    samples = []

    for i in range(frame_count):
        # Take only channel 0 (mono-ify by taking first channel)
        offset = i * sw * ch
        sample_bytes = raw[offset:offset + sw]

        if sw == 1:
            # 8-bit unsigned
            val = struct.unpack("<B", sample_bytes)[0] - 128
            val = int(val * 256)  # scale to 16-bit range
        elif sw == 2:
            # 16-bit signed
            val = struct.unpack("<h", sample_bytes)[0]
        elif sw == 3:
            # 24-bit signed (little-endian)
            b = sample_bytes
            val = b[0] | (b[1] << 8) | (b[2] << 16)
            if val & 0x800000:
                val -= 0x1000000
            val = val >> 8  # scale 24-bit to 16-bit
        elif sw == 4:
            # 32-bit signed
            val = struct.unpack("<i", sample_bytes)[0]
            val = val >> 16  # scale to 16-bit
        else:
            val = 0

        # Clamp to int16 range
        val = max(-32768, min(32767, val))
        samples.append(val)

    # Pack as 16-bit little-endian
    return struct.pack("<%dh" % len(samples), *samples)


def _write_wav_16bit(path: str, pcm_data: bytes, sample_rate: int) -> None:
    """Write a standard 16-bit mono PCM WAV file."""
    n_channels = 1
    bits = 16
    byte_rate = sample_rate * n_channels * (bits // 8)
    block_align = n_channels * (bits // 8)
    data_size = len(pcm_data)
    file_size = 36 + data_size

    with open(path, "wb") as f:
        # RIFF header
        f.write(b"RIFF")
        f.write(struct.pack("<I", file_size))
        f.write(b"WAVE")
        # fmt chunk
        f.write(b"fmt ")
        f.write(struct.pack("<I", 16))  # chunk size
        f.write(struct.pack("<HHIIHH", 1, n_channels, sample_rate,
                            byte_rate, block_align, bits))
        # data chunk
        f.write(b"data")
        f.write(struct.pack("<I", data_size))
        f.write(pcm_data)


# ---------------------------------------------------------------------------
# Transcriber class
# ---------------------------------------------------------------------------
class Transcriber:
    """Speech-to-text transcriber with local (Whisper) and API modes."""

    def __init__(self, mode: str = "local", model: str = "medium",
                 language: str = "", api_key: str = "",
                 device: str = "auto", word_level: bool = False,
                 high_accuracy: bool = False, prompt_text: str = "",
                 api_model: str = "whisper-1"):
        """
        Args:
            mode: "local" for openai-whisper, "api" for OpenAI API
            model: model size (tiny, base, small, medium, large-v3, large-v3-turbo)
            language: code (e.g. "ml", "hi") or "" for auto-detect
            api_key: OpenAI API key (required for api mode)
            device: "auto", "cuda", "mps", or "cpu" for local mode
            word_level: request word timestamps (enables uncertain-word flags)
            high_accuracy: local mode uses beam search (5 beams) instead of
                greedy decoding and suppresses silence hallucinations; ~5x
                slower but noticeably better on clearly-spoken text
            prompt_text: expected scripture text; seeded into the decoder as
                an initial prompt so it keeps the right script and spelling
            api_model: "whisper-1" or "gpt-4o-transcribe"/"gpt-4o-mini-transcribe"
        """
        self.mode = mode
        self.model_name = model
        self.language = language
        self.api_key = api_key
        self.device_pref = device
        self.word_level = word_level
        self.high_accuracy = high_accuracy
        self.prompt_text = prompt_text
        self.api_model = api_model
        self.device_used = ""
        self._local_model = None  # lazy-loaded

    def is_available(self) -> bool:
        """Check if the transcription backend is available."""
        if self.mode == "local":
            return _whisper_local_available()
        elif self.mode == "api":
            return bool(self.api_key) and _openai_available()
        return False

    def get_availability_message(self) -> str:
        """Human-readable message about availability."""
        if self.mode == "local":
            if not _whisper_local_available():
                return ("openai-whisper is not installed. "
                        "Install with: pip install openai-whisper")
            return "Local Whisper model '%s' ready." % self.model_name
        elif self.mode == "api":
            if not self.api_key:
                return "OpenAI API key not configured."
            if not _openai_available():
                return ("openai package not installed. "
                        "Install with: pip install openai")
            return "OpenAI Whisper API ready."
        return "Unknown mode: %s" % self.mode

    def transcribe_file(self, wav_path: str, progress_callback=None) -> TranscriptionResult:
        """Transcribe an entire WAV file."""
        if self.mode == "local":
            return self._transcribe_local_full(wav_path, progress_callback=progress_callback)
        elif self.mode == "api":
            return self._transcribe_api_full(wav_path)
        return TranscriptionResult(error="Unknown mode: %s" % self.mode)

    def transcribe_segment(self, wav_path: str, start_s: float,
                           end_s: float, verse_number: int = 0) -> TranscriptionSegment:
        """Transcribe a specific time segment of a WAV file."""
        tmp_dir = tempfile.mkdtemp(prefix="bac_seg_")
        tmp_wav = os.path.join(tmp_dir, "segment.wav")

        try:
            _extract_segment_wav(wav_path, start_s, end_s, tmp_wav)

            if self.mode == "local":
                result = self._transcribe_local_full(tmp_wav)
            elif self.mode == "api":
                result = self._transcribe_api_full(tmp_wav)
            else:
                return TranscriptionSegment(
                    verse_number=verse_number, start_s=start_s, end_s=end_s)

            text = result.full_text if result.ok else ""
            return TranscriptionSegment(
                verse_number=verse_number,
                start_s=start_s,
                end_s=end_s,
                text=text,
                language=result.language or self.language,
            )
        except Exception as e:
            return TranscriptionSegment(
                verse_number=verse_number, start_s=start_s, end_s=end_s,
                text="[ERROR: %s]" % str(e))
        finally:
            # Cleanup
            try:
                os.remove(tmp_wav)
                os.rmdir(tmp_dir)
            except OSError:
                pass

    def transcribe_segments(self, wav_path: str,
                            segments: List[Tuple[float, float, int]]
                            ) -> List[TranscriptionSegment]:
        """Transcribe multiple segments. Each tuple is (start_s, end_s, verse_num).

        For local mode, it's more efficient to transcribe the whole file once
        and then map segments to the word-level timestamps.
        """
        if self.mode == "local" and _whisper_local_available():
            return self._transcribe_local_segments(wav_path, segments)

        # Fallback: transcribe each segment individually
        results = []
        for start_s, end_s, verse_num in segments:
            seg = self.transcribe_segment(wav_path, start_s, end_s, verse_num)
            results.append(seg)
        return results

    # ---------------------------------------------------------------------------
    # Local Whisper
    # ---------------------------------------------------------------------------
    def _get_local_model(self, progress_callback=None):
        """Lazy-load the local Whisper model on the best available device."""
        if self._local_model is None:
            import whisper
            from .model_packs import model_cache_dir
            device = detect_device(self.device_pref)
            self.device_used = device
            fp16 = (device == "cuda")  # fp16 only helps on CUDA
            cache_key = (self.model_name, device, fp16)
            self._local_model = _LOCAL_MODEL_CACHE.get(cache_key)
            if self._local_model is None:
                if progress_callback:
                    progress_callback(0.0)
                self._local_model = whisper.load_model(
                    self.model_name, device=device,
                    download_root=model_cache_dir())
                _LOCAL_MODEL_CACHE[cache_key] = self._local_model
                if progress_callback:
                    progress_callback(0.05)
        return self._local_model

    def detect_language(self, wav_path: str,
                        top_n: int = 3) -> LanguageDetectionResult:
        """Detect spoken language from a representative Whisper window."""
        if self.language:
            from .languages import whisper_language_options
            name = whisper_language_options().get(
                self.language, self.language)
            return LanguageDetectionResult(
                language=self.language, language_name=name, confidence=1.0,
                candidates=[LanguageCandidate(
                    self.language, name, 1.0)])
        if self.mode != "local":
            result = self.transcribe_file(wav_path)
            if not result.ok or not result.language:
                return LanguageDetectionResult(
                    error=result.error or "Language could not be detected.")
            from .languages import whisper_language_options
            name = whisper_language_options().get(
                result.language, result.language)
            return LanguageDetectionResult(
                language=result.language, language_name=name,
                confidence=0.0,
                candidates=[LanguageCandidate(
                    result.language, name, 0.0)])
        try:
            import whisper
            from .languages import whisper_language_options
            model = self._get_local_model()
            audio = whisper.load_audio(wav_path)
            audio = whisper.pad_or_trim(audio)
            n_mels = getattr(getattr(model, "dims", None), "n_mels", 80)
            mel = whisper.log_mel_spectrogram(
                audio, n_mels=n_mels).to(model.device)
            _token, probabilities = model.detect_language(mel)
            languages = whisper_language_options()
            ranked = sorted(
                probabilities.items(), key=lambda item: item[1],
                reverse=True)[:max(1, top_n)]
            candidates = [
                LanguageCandidate(
                    code=code, name=languages.get(code, code),
                    confidence=float(confidence))
                for code, confidence in ranked]
            best = candidates[0]
            return LanguageDetectionResult(
                language=best.code, language_name=best.name,
                confidence=best.confidence, candidates=candidates)
        except Exception as exc:
            return LanguageDetectionResult(
                error="Language detection failed: %s" % exc)

    def _transcribe_local_full(self, wav_path: str,
                               progress_callback=None) -> TranscriptionResult:
        """Transcribe using local openai-whisper."""
        try:
            import whisper
        except ImportError:
            return TranscriptionResult(
                error="openai-whisper not installed. Install with: pip install openai-whisper")

        try:
            model = self._get_local_model(progress_callback=progress_callback)
            options = {"condition_on_previous_text": False,
                       "word_timestamps": self.word_level}
            if self.language:
                options["language"] = self.language
            if self.high_accuracy:
                # Beam search finds more accurate word sequences; the
                # silence threshold stops the model inventing text on pauses.
                options["beam_size"] = 5
                options["hallucination_silence_threshold"] = 2.0
            if self.prompt_text:
                # Seed the decoder with the expected scripture so it keeps
                # the right script/spelling for names and cross-script words.
                options["initial_prompt"] = self.prompt_text.strip()

            result = model.transcribe(wav_path, **options)

            segments = []
            last_end = 0.0
            for seg in result.get("segments", []):
                last_end = seg.get("end", last_end)
                seg_conf = seg.get("avg_logprob", 0.0)
                if self.word_level:
                    words = [w for w in seg.get("words", [])]
                    if words:
                        seg_conf = sum(w.get("probability", 0.5)
                                       for w in words) / len(words)
                segments.append(TranscriptionSegment(
                    start_s=seg.get("start", 0.0),
                    end_s=seg.get("end", 0.0),
                    text=seg.get("text", "").strip(),
                    language=result.get("language", self.language),
                    confidence=seg_conf,
                ))

            return TranscriptionResult(
                segments=segments,
                full_text=result.get("text", "").strip(),
                language=result.get("language", self.language),
                duration_s=float(last_end),
                model_used="whisper-%s" % self.model_name,
            )
        except Exception as e:
            return TranscriptionResult(error="Local transcription failed: %s" % e)

    def _transcribe_local_segments(self, wav_path: str,
                                   segments: List[Tuple[float, float, int]]
                                   ) -> List[TranscriptionSegment]:
        """Transcribe whole file locally, then map text to verse segments."""
        try:
            import whisper
            model = self._get_local_model()
            options = {"word_timestamps": True}
            if self.language:
                options["language"] = self.language

            result = model.transcribe(wav_path, **options)
            whisper_segments = result.get("segments", [])

            # Build a timeline of transcribed words with timestamps
            word_timeline = []
            for seg in whisper_segments:
                for word_info in seg.get("words", []):
                    word_timeline.append({
                        "start": word_info.get("start", seg.get("start", 0)),
                        "end": word_info.get("end", seg.get("end", 0)),
                        "word": word_info.get("word", "").strip(),
                    })

            # If word-level timestamps aren't available, fall back to segment-level
            if not word_timeline:
                for seg in whisper_segments:
                    word_timeline.append({
                        "start": seg.get("start", 0),
                        "end": seg.get("end", 0),
                        "word": seg.get("text", "").strip(),
                    })

            # Map words to verse segments by time overlap
            results = []
            for start_s, end_s, verse_num in segments:
                verse_words = []
                for w in word_timeline:
                    # Word overlaps with segment if word midpoint is within range
                    w_mid = (w["start"] + w["end"]) / 2.0
                    if start_s <= w_mid <= end_s:
                        verse_words.append(w["word"])

                text = " ".join(verse_words).strip()
                results.append(TranscriptionSegment(
                    verse_number=verse_num,
                    start_s=start_s,
                    end_s=end_s,
                    text=text,
                    language=result.get("language", self.language),
                ))

            return results

        except Exception as e:
            # Fall back to per-segment transcription
            results = []
            for start_s, end_s, verse_num in segments:
                seg = self.transcribe_segment(wav_path, start_s, end_s, verse_num)
                results.append(seg)
            return results

    # ---------------------------------------------------------------------------
    # OpenAI API
    # ---------------------------------------------------------------------------
    def _transcribe_api_full(self, wav_path: str) -> TranscriptionResult:
        """Transcribe using OpenAI's Whisper API."""
        try:
            from openai import OpenAI
        except ImportError:
            return TranscriptionResult(
                error="openai package not installed. Install with: pip install openai")

        if not self.api_key:
            return TranscriptionResult(error="OpenAI API key not configured.")

        try:
            client = OpenAI(api_key=self.api_key)

            with open(wav_path, "rb") as f:
                kwargs = {"model": self.api_model, "file": f,
                          "response_format": "verbose_json"}
                # whisper-1 and gpt-4o-mini-transcribe take a language;
                # gpt-4o-transcribe rejects it (auto-detects only).
                if self.language and self.api_model != "gpt-4o-transcribe":
                    kwargs["language"] = self.language
                if self.prompt_text and self.api_model != "gpt-4o-transcribe":
                    # Both whisper-1 and the gpt-4o-mini transcription
                    # models accept a prompt to steer the expected wording.
                    kwargs["prompt"] = self.prompt_text.strip()
                response = client.audio.transcriptions.create(**kwargs)

            segments = []
            for seg in getattr(response, "segments", []):
                segments.append(TranscriptionSegment(
                    start_s=seg.get("start", 0.0) if isinstance(seg, dict) else getattr(seg, "start", 0.0),
                    end_s=seg.get("end", 0.0) if isinstance(seg, dict) else getattr(seg, "end", 0.0),
                    text=(seg.get("text", "") if isinstance(seg, dict) else getattr(seg, "text", "")).strip(),
                    language=getattr(response, "language", self.language),
                ))

            full_text = getattr(response, "text", "")
            if not segments and full_text.strip():
                # gpt-4o-transcribe returns no timestamps; span one entry
                # across the whole file so the SRT is still usable.
                try:
                    info = read_wav_info(wav_path)
                    duration = (info.n_frames / info.sample_rate
                                if info.sample_rate else 0.0)
                except Exception:
                    duration = 0.0
                segments.append(TranscriptionSegment(
                    start_s=0.0, end_s=duration,
                    text=full_text.strip(),
                    language=getattr(response, "language", self.language)))

            return TranscriptionResult(
                segments=segments,
                full_text=full_text.strip(),
                language=getattr(response, "language", self.language),
                duration_s=float(getattr(response, "duration", 0.0) or 0.0),
                model_used=self.api_model,
            )
        except Exception as e:
            return TranscriptionResult(error="API transcription failed: %s" % e)


# ---------------------------------------------------------------------------
# Availability checks
# ---------------------------------------------------------------------------
def _whisper_local_available() -> bool:
    try:
        import whisper  # noqa: F401
        return True
    except ImportError:
        return False


def _openai_available() -> bool:
    try:
        import openai  # noqa: F401
        return True
    except ImportError:
        return False


def whisper_available(mode: str = "local", api_key: str = "") -> bool:
    """Check if speech-to-text is available for the given mode."""
    if mode == "local":
        return _whisper_local_available()
    elif mode == "api":
        return bool(api_key) and _openai_available()
    return False


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print("Usage: python -m engine.transcriber <file.wav> [language]")
        print("  Available: local=%s, api=%s" % (
            _whisper_local_available(), _openai_available()))
        sys.exit(1)

    lang = sys.argv[2] if len(sys.argv) > 2 else ""
    t = Transcriber(mode="local", model="base", language=lang)
    if not t.is_available():
        print("Whisper not available: %s" % t.get_availability_message())
        sys.exit(1)

    print("Transcribing: %s (language=%s)" % (sys.argv[1], lang or "auto"))
    result = t.transcribe_file(sys.argv[1])
    if result.error:
        print("ERROR: %s" % result.error)
    else:
        print("Language: %s" % result.language)
        print("Text: %s" % result.full_text[:500])
        print("Segments: %d" % len(result.segments))
