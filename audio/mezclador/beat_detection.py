"""Sigue una referencia rítmica elegida antes de iniciar la canción."""

import math
from dataclasses import dataclass

import numpy as np

from anda_player import PlayerError


@dataclass(frozen=True)
class BeatGrid:
    bpm: float
    phase: float  # Segundos desde el comienzo hasta el primer pulso.
    beats: tuple[float, ...] = ()


WINDOW = 512
HOP = 128


def _onset_bands(audio, rate, cancelled):
    windows = np.lib.stride_tricks.sliding_window_view(audio, WINDOW)[::HOP]
    window = np.hanning(WINDOW).astype(np.float32)
    flux = np.empty((3, len(windows) - 1), dtype=np.float32)
    # Separa los ataques graves, medios y agudos para que un instrumento
    # rápido y fuerte no oculte un ritmo más lento en otra banda.
    edges = [max(1, round(hz * WINDOW / rate)) for hz in (45, 245, 1700)]
    edges.append(WINDOW // 2 + 1)
    for start in range(0, flux.shape[1], 2048):
        if cancelled.is_set():
            return None
        stop = min(start + 2048, flux.shape[1])
        spectrum = np.log1p(10 * np.abs(np.fft.rfft(windows[start:stop + 1] * window, axis=1)))
        rise = np.maximum(0, np.diff(spectrum, axis=0))
        for band, (low, high) in enumerate(zip(edges, edges[1:])):
            flux[band, start:stop] = rise[:, low:high].mean(axis=1)
    return np.maximum(0, flux - np.median(flux, axis=1, keepdims=True))


def _main_rhythm(bands, analysis_rate):
    scales = np.maximum(np.percentile(bands, 96, axis=1), 0.08 * bands.max(axis=1))
    normalized = bands / np.maximum(scales[:, None], 1e-8)
    onsets = np.average(np.minimum(normalized, 2), axis=0, weights=(4, 4, 2))
    # Un salto de 16 ms limita el coste del tempograma en la Raspberry Pi.
    onset_envelope = np.maximum(onsets[0:-1:2], onsets[1::2]).astype(np.float32)
    try:
        import librosa

        tempo = librosa.feature.tempo(
            onset_envelope=onset_envelope, sr=analysis_rate, hop_length=2 * HOP,
            start_bpm=100, max_tempo=240,
        )
    except ImportError as exc:
        raise PlayerError(f"No se pudo cargar Librosa para analizar el BPM. {exc}") from exc
    bpm = float(np.asarray(tempo).item())
    return bpm if 30 <= bpm <= 240 else None


def _reference_band(bands, envelope_rate, bpm):
    # Librosa elige el tempo. Busca su fase y afina el redondeo del
    # tempograma dentro de un margen que conserva la misma subdivisión.
    ceilings = np.maximum(np.percentile(bands, 97, axis=1), 0.08 * bands.max(axis=1))
    onsets = np.minimum(bands, ceilings[:, None]).astype(np.float32)
    centered = onsets - onsets.mean(axis=1, keepdims=True)
    fft_size = 1 << (4 * bands.shape[1] - 1).bit_length()
    bin_hz = envelope_rate / fft_size
    expected = bpm / (60 * bin_hz)
    first, last = math.floor(0.965 * expected), math.ceil(1.035 * expected)
    spectrum = np.fft.rfft(centered, n=fft_size, axis=1)
    strength = np.abs(spectrum[:, first:last + 1]) / np.maximum(onsets.sum(axis=1, keepdims=True), 1e-8)
    scores = np.average(strength, axis=0, weights=(4, 4, 2))
    peak = int(scores.argmax())
    offset = 0.0
    if 0 < peak < len(scores) - 1:
        left, middle, right = scores[peak - 1:peak + 2]
        if left - 2 * middle + right < 0:
            offset = 0.5 * (left - right) / (left - 2 * middle + right)
    frequency = float((first + peak + offset) * bin_hz)
    band = int(strength[:, peak].argmax())
    moment = np.dot(centered[band], np.exp(-2j * np.pi * frequency / envelope_rate * np.arange(bands.shape[1])))
    period = envelope_rate / frequency
    return frequency, bands[band], float(-np.angle(moment)) * period / (2 * np.pi)


def _follow_pulse(flux, period, phase, cancelled):
    # Mantiene la banda y la subdivisión elegidas. Una señal débil o un ataque
    # lejos de la fase prevista deja avanzar el reloj sin corregirlo.
    ceiling = max(float(np.percentile(flux, 97)), float(flux.max()) * 0.08)
    envelope = np.minimum(flux, ceiling)
    beat = phase % period
    spacing = period
    intro = envelope[:round(7 * period)]
    mass = float(intro.sum())
    if mass > 1e-6:
        moment = np.dot(intro, np.exp(2j * np.pi * (np.arange(len(intro)) - beat) / period))
        shift = float(np.angle(moment)) * period / (2 * np.pi)
        if abs(moment) >= 0.22 * mass and abs(shift) <= 0.27 * period:
            beat = (beat + shift) % period
    positions = []
    while beat < len(flux):
        if cancelled.is_set():
            return ()
        width = 2.5 * spacing
        start, stop = max(0, math.ceil(beat - width)), min(len(flux), math.ceil(beat + width))
        distance = np.arange(start, stop) - beat
        weights = (1 - abs(distance) / width) * envelope[start:stop]
        mass = float(weights.sum())
        if mass > 1e-6:
            moment = np.dot(weights, np.exp(2j * np.pi * distance / spacing))
            shift = float(np.angle(moment)) * spacing / (2 * np.pi)
            if abs(moment) >= 0.18 * mass and abs(shift) <= 0.24 * period:
                beat += max(-0.052 * period, min(0.052 * period, 0.60 * shift))
                spacing = max(0.93 * period, min(1.07 * period, spacing + 0.083 * shift))
        if 0 <= beat < len(flux):
            positions.append(beat)
        beat += spacing
    return positions


def detect_beat_grid(audio: np.ndarray, rate: int, cancelled) -> BeatGrid | None:
    stride = max(1, rate // 16_000)
    analysis_rate = rate // stride
    frames = len(audio) // stride * stride
    if frames < 8 * rate or cancelled.is_set():
        return None
    mono = audio[:frames].reshape(-1, stride, audio.shape[1]).mean(axis=(1, 2))
    bands = _onset_bands(mono, analysis_rate, cancelled)
    if bands is None:
        return None

    if not np.any(bands) or cancelled.is_set():
        return None
    bpm = _main_rhythm(bands, analysis_rate)
    if bpm is None or cancelled.is_set():
        return None
    envelope_rate = analysis_rate / HOP
    frequency, band, phase = _reference_band(bands, envelope_rate, bpm)
    period = envelope_rate / frequency
    positions = _follow_pulse(band, period, phase, cancelled)
    if not positions:
        return None
    offset = (HOP + WINDOW / 2) / analysis_rate
    beats = tuple(position / envelope_rate + offset for position in positions)
    return BeatGrid(60 * frequency, beats[0], beats)
