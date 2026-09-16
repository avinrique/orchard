"""Local, offline voice I/O for the_term.

Two capabilities, both entirely on-device and both optional:

* **TTS** — Kokoro (``kokoro-onnx`` + ``onnxruntime``) turns text into natural
  speech. Model files live in ``~/models/kokoro/`` (override via config).
* **STT** — ``faster-whisper`` transcribes audio (and, with ``sounddevice``,
  the microphone) into text.

Everything is lazy and defensive: if a dependency or model file is missing, the
relevant capability simply reports unavailable (``.error`` explains why) and the
agent keeps working without speech. Nothing here is imported at module load.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import threading
from pathlib import Path

HOME = Path.home()
DEFAULT_MODEL = HOME / "models" / "kokoro" / "kokoro-v1.0.onnx"
DEFAULT_VOICES = HOME / "models" / "kokoro" / "voices-v1.0.bin"

_SAMPLE_RATE = 16000  # what whisper expects; also fine for mic capture


def clean_for_speech(text: str, max_chars: int = 1200) -> str:
    """Strip Markdown so spoken replies don't read out ``*`` and backticks.

    Code blocks are replaced with a short spoken marker rather than dictated.
    """
    if not text:
        return ""
    text = re.sub(r"```.*?```", " (code block omitted) ", text, flags=re.S)
    text = re.sub(r"`([^`]*)`", r"\1", text)              # inline code
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)  # links -> label
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.M)  # headers
    text = re.sub(r"[*_>#]+", "", text)                   # stray emphasis marks
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_chars]


class Voice:
    """Thin, lazily-initialised wrapper around Kokoro (TTS) + whisper (STT)."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.error: str | None = None
        self._kokoro = None
        self._whisper = None
        self._whisper_name: str | None = None

    # -- paths ---------------------------------------------------------
    @property
    def model_path(self) -> str:
        return getattr(self.cfg, "tts_model_path", "") or str(DEFAULT_MODEL)

    @property
    def voices_path(self) -> str:
        return getattr(self.cfg, "tts_voices_path", "") or str(DEFAULT_VOICES)

    # -- capability probes --------------------------------------------
    @property
    def tts_available(self) -> bool:
        try:
            import kokoro_onnx  # noqa: F401
            import soundfile  # noqa: F401
        except Exception:
            return False
        return Path(self.model_path).exists() and Path(self.voices_path).exists()

    @property
    def stt_available(self) -> bool:
        try:
            import faster_whisper  # noqa: F401
        except Exception:
            return False
        return True

    @property
    def mic_available(self) -> bool:
        try:
            import sounddevice  # noqa: F401
            import soundfile  # noqa: F401
        except Exception:
            return False
        return True

    # -- TTS -----------------------------------------------------------
    def _kokoro_engine(self):
        if self._kokoro is None:
            from kokoro_onnx import Kokoro
            self._kokoro = Kokoro(self.model_path, self.voices_path)
        return self._kokoro

    def voices(self) -> list[str]:
        try:
            return sorted(self._kokoro_engine().get_voices())
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
            return []

    def synthesize(self, text: str, out_path: str) -> float | None:
        """Render ``text`` to a WAV at ``out_path``. Returns duration (s) or None."""
        text = (text or "").strip()
        if not text:
            return None
        try:
            import soundfile as sf
            engine = self._kokoro_engine()
            samples, sr = engine.create(
                text,
                voice=getattr(self.cfg, "tts_voice", "af_heart"),
                speed=getattr(self.cfg, "tts_speed", 1.0),
                lang=getattr(self.cfg, "tts_lang", "en-us"),
            )
            sf.write(out_path, samples, sr)
            return len(samples) / sr
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
            return None

    def speak(self, text: str, block: bool = False) -> bool:
        """Synthesize ``text`` and play it aloud via ``afplay`` (macOS).

        Non-blocking by default so a spoken reply doesn't stall the REPL/app.
        Returns False (and sets ``.error``) if TTS isn't available.
        """
        if not self.tts_available:
            self.error = ("TTS unavailable — need kokoro-onnx + soundfile and "
                          f"model files at {self.model_path}")
            return False

        def _run():
            tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
            tmp.close()
            try:
                if self.synthesize(text, tmp.name):
                    subprocess.run(["afplay", tmp.name], check=False)
            finally:
                try:
                    os.unlink(tmp.name)
                except OSError:
                    pass

        if block:
            _run()
        else:
            threading.Thread(target=_run, daemon=True).start()
        return True

    # -- STT -----------------------------------------------------------
    def _whisper_engine(self):
        name = getattr(self.cfg, "stt_model", "small")
        if self._whisper is None or self._whisper_name != name:
            from faster_whisper import WhisperModel
            # int8 on CPU is the sweet spot on Apple Silicon
            self._whisper = WhisperModel(name, device="cpu", compute_type="int8")
            self._whisper_name = name
        return self._whisper

    def transcribe(self, audio_path: str) -> str | None:
        if not self.stt_available:
            self.error = "STT unavailable — pip install faster-whisper"
            return None
        try:
            model = self._whisper_engine()
            segments, _info = model.transcribe(audio_path, beam_size=5)
            return " ".join(s.text.strip() for s in segments).strip()
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
            return None

    def record(self, seconds: float | None = None,
               stop_event: "threading.Event | None" = None) -> str | None:
        """Record the default mic to a temp WAV.

        Stops when ``stop_event`` is set, or after ``seconds`` (a hard cap even
        when an event is supplied). Returns the WAV path or None.
        """
        if not self.mic_available:
            self.error = "mic capture needs `pip install sounddevice soundfile`"
            return None
        try:
            import numpy as np
            import sounddevice as sd
            import soundfile as sf
        except Exception as e:  # pragma: no cover - defensive
            self.error = f"{type(e).__name__}: {e}"
            return None

        frames: list = []

        def _cb(indata, *_):
            frames.append(indata.copy())

        try:
            with sd.InputStream(samplerate=_SAMPLE_RATE, channels=1, callback=_cb):
                if stop_event is not None:
                    stop_event.wait(timeout=seconds)  # event OR the cap, whichever first
                else:
                    sd.sleep(int((seconds or 8) * 1000))
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
            return None

        if not frames:
            self.error = "no audio captured (check mic permissions)"
            return None
        tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
        tmp.close()
        sf.write(tmp.name, np.concatenate(frames), _SAMPLE_RATE)
        return tmp.name

    def listen(self, seconds: float | None = None,
               stop_event: "threading.Event | None" = None) -> str | None:
        """Record from the mic, then transcribe. Returns text or None."""
        path = self.record(seconds=seconds, stop_event=stop_event)
        if not path:
            return None
        try:
            return self.transcribe(path)
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
