"""Transcription screen: run a local Whisper model on a recording."""

from __future__ import annotations

from PySide6.QtCore import QThread
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QGridLayout, QHBoxLayout,
    QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QProgressBar,
    QPushButton, QVBoxLayout)

from engine.model_packs import (
    available_model_packs, format_bytes, get_model_pack,
    is_model_pack_installed)
from engine.languages import whisper_language_options
from engine.transcriber import Transcriber, detect_device
from gui.workers import TranscribeWorker
from gui.model_pack_dialog import ModelPackDialog

# Whisper tiers, from fastest to most accurate.
_QUALITY_ORDER = ("tiny", "base", "small", "medium", "turbo", "large-v3")

_DEVICE_NAMES = {
    "cuda": "GPU (CUDA)",
    "mps": "Apple GPU (Metal)",
    "cpu": "CPU",
}


class TranscribeDialog(QDialog):
    """Transcribe a recording to text and subtitles with a local model."""

    def __init__(self, wav_path="", cfg=None, cfg_path="", parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.cfg_path = cfg_path
        self.thread = None
        self.worker = None

        self.setWindowTitle("Transcribe")
        self.setMinimumSize(760, 320)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        form = QGridLayout()
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(10)
        form.setColumnStretch(1, 1)

        # Source: read-only field + browse.
        self.source_edit = QLineEdit(wav_path)
        self.source_edit.setReadOnly(True)
        source_row = QHBoxLayout()
        source_row.addWidget(self.source_edit, 1)
        btn_browse = QPushButton("Browse…")
        btn_browse.clicked.connect(self._browse_source)
        source_row.addWidget(btn_browse)
        form.addWidget(self._label("Source"), 0, 0)
        form.addLayout(source_row, 0, 1)

        # Language: auto-detect plus the Whisper language table.
        self.language_combo = QComboBox()
        self.language_combo.addItem(
            "Auto-detect (recommended for mixed speech)", "")
        languages = dict(whisper_language_options())
        for code in sorted(languages, key=lambda c: languages[c].lower()):
            self.language_combo.addItem(languages[code], code)
        self._set_selected(self.language_combo, cfg.transcribe_language)
        form.addWidget(self._label("Language"), 1, 0)
        form.addWidget(self.language_combo, 1, 1)

        # Quality: tier list with install state, plus a download trigger.
        self.quality_combo = QComboBox()
        self._fill_quality()
        self._set_selected(self.quality_combo, cfg.transcribe_model)
        quality_row = QHBoxLayout()
        quality_row.addWidget(self.quality_combo, 1)
        btn_download = QPushButton("Download…")
        btn_download.clicked.connect(self._download_model)
        quality_row.addWidget(btn_download)
        form.addWidget(self._label("Quality (accuracy)"), 2, 0)
        form.addLayout(quality_row, 2, 1)

        # Device: resolved once, shown as a hint.
        device = detect_device(cfg.transcribe_device)
        device_label = QLabel("Will run on: %s"
                              % _DEVICE_NAMES.get(device, device))
        device_label.setObjectName("Subtitle")
        form.addWidget(self._label("Device"), 3, 0)
        form.addWidget(device_label, 3, 1)

        layout.addLayout(form)
        layout.addSpacing(4)

        # Word-level flags toggle.
        self.word_level_box = QCheckBox("Flag uncertain words (slower)")
        self.word_level_box.setChecked(bool(cfg.transcribe_word_level))
        layout.addWidget(self.word_level_box)

        # High-accuracy local decoding: beam search + silence-hallucination
        # suppression. ~5x slower than greedy, clearly better on narration.
        self.high_acc_box = QCheckBox("High accuracy (beam search, ~5x slower)")
        self.high_acc_box.setChecked(bool(getattr(cfg, "transcribe_high_accuracy", False)))
        layout.addWidget(self.high_acc_box)

        # Optional scripture text to steer spelling/script.
        prompt_hint = QLabel("Scripture text (optional):")
        prompt_hint.setObjectName("Label")
        layout.addWidget(prompt_hint)
        self.prompt_edit = QPlainTextEdit()
        self.prompt_edit.setPlaceholderText(
            "Paste the verses being read. Whisper keeps the right script and "
            "spelling for names and words it sees here.")
        self.prompt_edit.setFixedHeight(72)
        layout.addWidget(self.prompt_edit)

        # Output location note (beside source, no picker).
        out_label = QLabel("Text + subtitles saved next to the audio file")
        out_label.setObjectName("Subtitle")
        layout.addWidget(out_label)

        # Optional cloud model (needs internet + OpenAI key from Settings).
        cloud_hint = QLabel("Cloud model (optional, paid, needs OpenAI key):")
        cloud_hint.setObjectName("Label")
        layout.addWidget(cloud_hint)
        self.cloud_combo = QComboBox()
        self.cloud_combo.addItem("Off — use local model only", "")
        for model_id, label in (("gpt-4o-transcribe",
                                 "GPT-4o Transcribe (best, no subtitles)"),
                                 ("gpt-4o-mini-transcribe",
                                  "GPT-4o Mini (fast, subtitle timings)")):
            self.cloud_combo.addItem(label, model_id)
        layout.addWidget(self.cloud_combo)

        # Read-only transcript, revealed after a successful run.
        self.result_view = QPlainTextEdit()
        self.result_view.setReadOnly(True)
        self.result_view.setVisible(False)
        layout.addWidget(self.result_view, 1)

        # Progress + status.
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        self.progress.setVisible(False)
        layout.addWidget(self.progress)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setObjectName("Subtitle")
        layout.addWidget(self.status_label)

        # Actions.
        buttons = QHBoxLayout()
        self.btn_transcribe = QPushButton("Transcribe")
        self.btn_transcribe.setObjectName("Primary")
        self.btn_transcribe.clicked.connect(self._transcribe)
        buttons.addWidget(self.btn_transcribe)
        buttons.addStretch(1)
        btn_close = QPushButton("Close")
        btn_close.clicked.connect(self._close)
        buttons.addWidget(btn_close)
        layout.addLayout(buttons)

    # ------------------------------------------------------------------
    # Widget helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _label(text):
        label = QLabel(text)
        label.setStyleSheet("font-weight: 600;")
        return label

    def _fill_quality(self):
        packs = [p for p in available_model_packs() if p.backend == "whisper"]
        order = {key: i for i, key in enumerate(_QUALITY_ORDER)}
        packs.sort(key=lambda p: order.get(p.key, len(order)))
        for pack in packs:
            if is_model_pack_installed(pack.key):
                text = "%s — installed" % pack.display_name
            else:
                text = "%s — download %s" % (
                    pack.display_name, format_bytes(pack.approx_bytes))
            self.quality_combo.addItem(text, pack.key)

    def _set_selected(self, combo, value):
        index = combo.findData(value)
        combo.setCurrentIndex(index if index >= 0 else 0)

    def _browse_source(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Select an audio file", "",
            "Audio files (*.wav *.mp3 *.m4a *.flac *.ogg)")
        if paths:
            self.source_edit.setText(paths[0])

    def _download_model(self):
        key = self.quality_combo.currentData()
        if not key:
            return
        dialog = ModelPackDialog(self.cfg, self.cfg_path, self,
                                 select_model=key)
        dialog.exec()
        # Refresh the install-state labels after a download may have run.
        index = self.quality_combo.currentIndex()
        self._refresh_quality_labels()
        self.quality_combo.setCurrentIndex(index)

    def _refresh_quality_labels(self):
        for i in range(self.quality_combo.count()):
            pack = get_model_pack(self.quality_combo.itemData(i))
            if pack is None:
                continue
            if is_model_pack_installed(pack.key):
                text = "%s — installed" % pack.display_name
            else:
                text = "%s — download %s" % (
                    pack.display_name, format_bytes(pack.approx_bytes))
            self.quality_combo.setItemText(i, text)

    # ------------------------------------------------------------------
    # Transcription
    # ------------------------------------------------------------------
    def _transcribe(self):
        source = self.source_edit.text().strip()
        if not source:
            self.status_label.setText("Choose an audio file first")
            return

        model = self.quality_combo.currentData()
        language = self.language_combo.currentData()
        device = detect_device(self.cfg.transcribe_device)
        word_level = self.word_level_box.isChecked()
        high_acc = self.high_acc_box.isChecked()
        prompt_text = self.prompt_edit.toPlainText().strip()
        api_model = self.cloud_combo.currentData()

        if api_model:
            # Cloud path: GPT-4o Transcribe via OpenAI's API (paid).
            api_key = getattr(self.cfg, "openai_api_key", "").strip()
            if not api_key:
                self.status_label.setText(
                    "%s needs an OpenAI API key: add one in Settings > "
                    "Script STT, then try again. Or switch the cloud "
                    "model back to Off to use your local model." % api_model)
                return
            status = ("Calling %s on OpenAI's service (internet + API "
                      "key, not your machine)…" % api_model)
        else:
            api_key = ""
            probe = Transcriber(
                mode="local", model=model, language=language,
                device=device, word_level=word_level,
                high_accuracy=high_acc, prompt_text=prompt_text)
            if not probe.is_available():
                self.status_label.setText(probe.get_availability_message())
                return
            if not is_model_pack_installed(model):
                self.status_label.setText(
                    "Download the %s model first (the Download button "
                    "beside the quality picker)."
                    % self.quality_combo.currentText().split(" — ")[0])
                return
            name = self.quality_combo.currentText().split(" — ")[0]
            status = "Transcribing with %s…" % name
            if high_acc:
                status += " (beam search on — slower, more accurate)"

        self.btn_transcribe.setEnabled(False)
        self.progress.setVisible(True)
        self.progress.setValue(0)
        self.result_view.clear()
        self.result_view.setVisible(True)
        self.status_label.setText(status)

        self.thread = QThread()
        self.worker = TranscribeWorker(
            source, model, language, device, word_level,
            self.cfg.transcribe_out_dir,
            high_accuracy=high_acc, prompt_text=prompt_text,
            api_key=api_key, api_model=api_model)
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.run)
        self.worker.progress.connect(self._on_progress)
        self.worker.finished.connect(self._on_finished)
        self.worker.failed.connect(self._on_failed)
        self.worker.finished.connect(self.thread.quit)
        self.worker.failed.connect(self.thread.quit)
        self.thread.finished.connect(self._cleanup_thread)
        self.thread.start()

    def _on_progress(self, fraction):
        self.progress.setValue(int(float(fraction) * 1000))

    def _on_finished(self, payload):
        result, txt, srt = payload
        self.result_view.setPlainText(result.full_text)
        self.status_label.setText(
            "Detected language: %s — pick a language above and "
            "transcribe again to force it. Files: %s  %s"
            % (_language_display(result.language), txt, srt))
        self.btn_transcribe.setEnabled(True)

    def _on_failed(self, message):
        self.status_label.setText("Transcription failed: %s" % message)
        self.btn_transcribe.setEnabled(True)

    def _cleanup_thread(self):
        self.thread = None
        self.worker = None

    def _close(self):
        # Persist the chosen settings, then close (no-op if a run is live).
        self.accept()
        self.close()

    # ------------------------------------------------------------------
    # Save + close
    # ------------------------------------------------------------------
    def accept(self):
        if self.thread is not None:
            return
        self.cfg.transcribe_model = self.quality_combo.currentData()
        self.cfg.transcribe_language = self.language_combo.currentData()
        self.cfg.transcribe_word_level = self.word_level_box.isChecked()
        self.cfg.transcribe_high_accuracy = self.high_acc_box.isChecked()
        self.cfg.save(self.cfg_path)
        super().accept()

    def closeEvent(self, event):
        if self.thread is not None:
            QMessageBox.warning(
                self, "Transcription Running",
                "Wait for the current transcription to finish before "
                "closing this window.")
            event.ignore()
            return
        super().closeEvent(event)


def _language_display(code):
    if not code:
        return "unknown"
    return whisper_language_options().get(code, code)
