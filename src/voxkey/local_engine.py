"""Offline speech-to-text with GigaAM (Sber), run on this computer.

Two models, picked by the Language setting:
  ru or empty   GigaAM v3 e2e CTC: Russian with punctuation and capitals
  kk, ky, uz    GigaAM Multilingual CTC: Kazakh, Kyrgyz, Uzbek (lower case, no punctuation)

English is refused on purpose: the multilingual model shares one character set
for Cyrillic and Latin and mixes them in English ("хелло toдay"), measured on
14.12.2026. English goes to Groq or OpenAI instead.

Each model is about 225 MB (int8). It is downloaded from Hugging Face on first
use into %APPDATA%\\Voxkey\\models and loaded once per process; after that no
network is needed. The packages are optional: pip install "voxkey[local]".
"""

from __future__ import annotations

import io
import logging
import os
import threading
import time
import wave
from pathlib import Path

import numpy as np

from . import config, strings

logger = logging.getLogger(__name__)

RUSSIAN_MODEL = 'gigaam-v3-e2e-ctc'
MULTILINGUAL_MODEL = 'gigaam-multilingual-ctc'
MODELS = (RUSSIAN_MODEL, MULTILINGUAL_MODEL)
RUSSIAN_LANGUAGES = frozenset({'', 'ru'})
MULTILINGUAL_LANGUAGES = frozenset({'kk', 'ky', 'uz'})
# 4 threads recognise as fast as 16 on a 10-core laptop and leave the rest free.
THREADS = 4
# Up to this length a take is one pass; longer takes are cut at pauses, because
# attention memory grows with the square of the length.
CHUNK_SECONDS = 30
PAUSE_SEARCH_SECONDS = 6
PAUSE_WINDOW_SECONDS = 0.3


class LocalEngineError(Exception):
    """A user-facing reason the offline engine cannot run."""


def pick_model(settings: config.Settings) -> str:
    """The model for this dictation: an explicit choice, else by language."""
    chosen = settings.model.strip()
    if chosen in MODELS:
        return chosen
    language = settings.language.strip().lower()[:2]
    if language in RUSSIAN_LANGUAGES:
        return RUSSIAN_MODEL
    if language in MULTILINGUAL_LANGUAGES:
        return MULTILINGUAL_MODEL
    raise LocalEngineError(strings.ERROR_LOCAL_LANGUAGE.format(language=language))


def models_dir() -> Path:
    override = os.environ.get('VOXKEY_MODELS_DIR')
    return Path(override) if override else config.config_dir() / 'models'


class Engine:
    """One loaded model. recognize() is serialised: the session is not re-entrant."""

    def __init__(self, name: str, path: Path) -> None:
        try:
            import onnx_asr  # heavy imports, paid only when the offline engine is used
            import onnxruntime as rt
        except ImportError as error:
            raise LocalEngineError(strings.ERROR_LOCAL_NOT_INSTALLED) from error

        options = rt.SessionOptions()
        options.intra_op_num_threads = THREADS
        path.mkdir(parents=True, exist_ok=True)
        try:
            self._model = onnx_asr.load_model(name, path, quantization='int8', sess_options=options)
        except Exception as error:  # noqa: BLE001 - download and load errors look alike to the user
            logger.exception('local: %s failed to load from %s', name, path)
            raise LocalEngineError(strings.ERROR_LOCAL_LOAD.format(model=name, reason=type(error).__name__)) from error
        self._lock = threading.Lock()
        # The first run allocates buffers and is several times slower: pay it now.
        self._model.recognize(np.zeros(16000, dtype=np.float32), sample_rate=16000)

    def recognize(self, samples: np.ndarray, sample_rate: int) -> str:
        with self._lock:
            texts = [
                self._model.recognize(piece, sample_rate=sample_rate).strip()
                for piece in split_at_pauses(samples, sample_rate)
            ]
        return ' '.join(t for t in texts if t)


_engines: dict[str, Engine] = {}
_engines_lock = threading.Lock()


def engine(name: str) -> Engine:
    """The loaded model, created once per process (first use may download it)."""
    with _engines_lock:
        if name not in _engines:
            started = time.monotonic()
            _engines[name] = Engine(name, models_dir() / name)
            logger.info('local: %s ready in %.1fs', name, time.monotonic() - started)
        return _engines[name]


def transcribe(wav_bytes: bytes, settings: config.Settings) -> str:
    samples, rate = wav_samples(wav_bytes)
    return engine(pick_model(settings)).recognize(samples, rate)


def wav_samples(wav_bytes: bytes) -> tuple[np.ndarray, int]:
    """The recorder's 16-bit mono WAV as float32 samples in -1..1."""
    with wave.open(io.BytesIO(wav_bytes)) as wav:
        rate = wav.getframerate()
        pcm = np.frombuffer(wav.readframes(wav.getnframes()), dtype=np.int16)
    return pcm.astype(np.float32) / 32768.0, rate


def split_at_pauses(samples: np.ndarray, rate: int) -> list[np.ndarray]:
    """Pieces of at most CHUNK_SECONDS, each cut in the quietest
    PAUSE_WINDOW_SECONDS of the PAUSE_SEARCH_SECONDS before the limit."""
    limit = int(CHUNK_SECONDS * rate)
    search = int(PAUSE_SEARCH_SECONDS * rate)
    window = int(PAUSE_WINDOW_SECONDS * rate)
    pieces: list[np.ndarray] = []
    start = 0
    while len(samples) - start > limit:
        low = start + limit - search
        energy = np.cumsum(np.square(samples[low:start + limit], dtype=np.float64))
        sums = energy[window:] - energy[:-window]
        cut = low + int(np.argmin(sums)) + window // 2
        pieces.append(samples[start:cut])
        start = cut
    pieces.append(samples[start:])
    return pieces
