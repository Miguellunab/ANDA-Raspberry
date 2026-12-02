"""Metrónomo sintetizado, con un reloj basado en muestras de audio."""

import math

import numpy as np


MIN_BPM = 30
MAX_BPM = 300
DEFAULT_BPM = 100
DEFAULT_CLICK_VOLUME = 45
# Duración en segundos y componentes (Hz, amplitud, amortiguamiento).
VOICES = {
    "Clic": (0.024, ((2250, 0.66, 195), (3400, 0.32, 290))),
    "Madera": (0.049, ((1050, 0.66, 108), (1550, 0.31, 150))),
    "Campana": (0.091, ((1540, 0.61, 56), (2340, 0.33, 86))),
    "Pitido": (0.063, ((880, 0.82, 12),)),
}


class PulseClock:
    def __init__(self, rate: int):
        self.rate = rate
        self.phase = 0.0
        self.alignment = 0
        self.wave = np.empty(0, dtype=np.float32)
        self.cursor = 0
        self.voices = {}
        for name, (duration, partials) in VOICES.items():
            seconds = np.arange(round(rate * duration)) / rate
            edge = np.minimum(np.minimum(1.0, seconds / 0.001), (duration - seconds) / 0.006)
            wave = sum(
                amplitude * np.sin(math.tau * frequency * seconds) * np.exp(-damping * seconds)
                for frequency, amplitude, damping in partials
            )
            self.voices[name] = (wave * edge).astype(np.float32)

    def align(self, alignment: int, phase: float = 0.0) -> None:
        self.alignment = alignment
        self.phase = phase % 1
        self.cursor = len(self.wave)

    def advance(self, frames: int, bpm: float, alignment: int) -> tuple[int, float]:
        if self.alignment != alignment:
            self.align(alignment)
        step = bpm / (60 * self.rate)
        beat = 0 if self.phase < 1e-9 else math.ceil((1 - self.phase) / step - 1e-9)
        self.phase = (self.phase + frames * step) % 1
        return beat, step

    def render(self, frames: int, beat: int, sound: str):
        audio = np.zeros(frames, dtype=np.float32)
        count = min(frames, beat, len(self.wave) - self.cursor)
        audio[:count] = self.wave[self.cursor:self.cursor + count]
        self.cursor += count
        if beat < frames:
            self.wave = self.voices[sound]
            self.cursor = min(frames - beat, len(self.wave))
            audio[beat:beat + self.cursor] = self.wave[:self.cursor]
        return audio
