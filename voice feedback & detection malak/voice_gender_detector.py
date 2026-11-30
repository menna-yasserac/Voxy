"""
voice_gender_detector.py – Lightweight speaker gender estimation for Voxy.

Estimates perceived voice characteristics (male/female) from a recorded audio
numpy array using fundamental-frequency (F0) analysis via autocorrelation.

Design constraints
------------------
* Uses only numpy + scipy (already installed — no extra dependencies).
* Works on the audio buffer already captured by audio_service_AI; no extra
  microphone session is started.
* Never stores audio permanently, never identifies the speaker's identity.
* Never raises an exception that propagates to the caller — silent fallback
  always returns None on any failure.
* Returns None when detection is uncertain (overlap region).
* Detection result is advisory only; callers must handle None gracefully.

Pitch ranges used (Hz):
  Male:   85 – 170 Hz  (typical adult male fundamental frequency)
  Female: 165 – 265 Hz  (typical adult female fundamental frequency)
  Overlap / uncertain: 155 – 175 Hz → returns None

The overlap region is intentionally wide to prefer a silent fallback over a
wrong detection.
"""

from __future__ import annotations

import logging

import numpy as np

log = logging.getLogger("voxy.gender")

# ---------------------------------------------------------------------------
# Pitch boundaries (all in Hz)
# ---------------------------------------------------------------------------
_MALE_MAX = 165      # above this is unambiguously female
_FEMALE_MIN = 155    # below this is unambiguously male
# 155–165 Hz is the overlap/uncertain region → returns None

_MIN_VOICED_FRAMES = 5   # need at least this many voiced frames to decide
_MIN_PITCH_HZ = 60       # ignore sub-bass artefacts
_MAX_PITCH_HZ = 350      # ignore high-pitched noise/clicks

_FRAME_MS = 30           # analysis frame length in milliseconds
_HOP_MS = 10             # hop between frames


def _autocorrelation_pitch(frame: np.ndarray, sr: int) -> float | None:
    """Return the fundamental frequency (Hz) of *frame*, or None if unvoiced.

    Uses normalised autocorrelation with a simple voiced/unvoiced threshold.
    """
    n = len(frame)
    if n < 2:
        return None

    # Window to reduce spectral leakage
    windowed = frame * np.hanning(n)

    # Normalised autocorrelation via FFT
    fft_len = 2 * n  # zero-pad to avoid circular correlation
    spec = np.fft.rfft(windowed, n=fft_len)
    acf = np.fft.irfft(spec * np.conj(spec))[:n]
    if acf[0] == 0:
        return None
    acf /= acf[0]  # normalise

    # Search within the pitch-period range
    lo = max(1, int(sr / _MAX_PITCH_HZ))
    hi = min(n - 1, int(sr / _MIN_PITCH_HZ))
    if lo >= hi:
        return None

    peak_idx = int(np.argmax(acf[lo:hi])) + lo
    peak_val = acf[peak_idx]

    # Voicing threshold: a correlogram peak > 0.45 indicates a voiced frame
    if peak_val < 0.45:
        return None

    return sr / peak_idx


def estimate_gender(
    audio: np.ndarray,
    sample_rate: int = 16000,
) -> str | None:
    """Return 'male', 'female', or None (uncertain / failed).

    Parameters
    ----------
    audio:
        1-D float32 numpy array of the recorded speech.
    sample_rate:
        Sampling rate of *audio* in Hz.
    """
    try:
        return _estimate(audio, sample_rate)
    except Exception as exc:  # noqa: BLE001
        log.debug("Gender detection failed silently: %r", exc)
        return None


def _estimate(audio: np.ndarray, sample_rate: int) -> str | None:
    if audio is None or len(audio) == 0:
        return None

    # Ensure 1-D float32
    audio = np.asarray(audio, dtype=np.float32).ravel()
    if len(audio) < sample_rate * 0.3:  # need at least 300 ms
        return None

    frame_len = int(sample_rate * _FRAME_MS / 1000)
    hop_len = int(sample_rate * _HOP_MS / 1000)

    pitches: list[float] = []
    start = 0
    while start + frame_len <= len(audio):
        frame = audio[start: start + frame_len]
        f0 = _autocorrelation_pitch(frame, sample_rate)
        if f0 is not None:
            pitches.append(f0)
        start += hop_len

    if len(pitches) < _MIN_VOICED_FRAMES:
        log.debug("Too few voiced frames (%d); returning None", len(pitches))
        return None

    # Use the median to be robust against outliers
    median_f0 = float(np.median(pitches))
    log.debug(
        "Median F0 = %.1f Hz over %d voiced frames", median_f0, len(pitches)
    )

    if median_f0 < _FEMALE_MIN:
        return "male"
    if median_f0 > _MALE_MAX:
        return "female"
    # Overlap zone → uncertain
    return None
