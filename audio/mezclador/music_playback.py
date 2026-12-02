"""Carga, cambio de tempo y fundido de canciones en una sola salida."""

import math
import os
import subprocess
import tempfile
import threading
import time
from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from anda_player import (
    AUDIO_PAYLOAD_SIZE, AUDIO_SAMPLE_WIDTH, DEFAULT_PROFILE_INDEX, FREQUENCY_PROFILES, PlayerError,
)
from audio_engine import AudioSession, ESP32Output, stop_process
from audio_loops import PCM_CODEC, PCM_FORMAT, LoopRegion, prepare_cycle, probe_source
from beat_detection import BeatGrid, detect_beat_grid
from metronome import DEFAULT_BPM, PulseClock
from time_stretch import TimeStretch


FADE_BEATS = 2
PIPEWIRE_BLOCK = 256
LOAD_ERRORS = (OSError, PlayerError, subprocess.SubprocessError)


@dataclass(frozen=True)
class LoadedSong:
    path: Path
    audio: np.ndarray
    loop: LoopRegion
    online: bool
    grid: BeatGrid | None


@dataclass(frozen=True)
class SongChoice:
    path: Path | None
    original: float | None
    online: bool = False


@dataclass(frozen=True)
class MixSettings:
    bpm: int | None
    music: int
    click: int
    sound: str
    alignment: int
    music_enabled: bool


class GainRamp:
    def __init__(self, frames: int):
        self.frames = frames
        self.remaining = 0
        self.value = self.target = 0.0

    def apply(self, audio, target):
        if target != self.target:
            self.target = target
            self.remaining = self.frames
        if not self.remaining:
            audio *= self.target
            return
        count = min(self.remaining, audio.shape[-1])
        end = self.value + (self.target - self.value) * count / self.remaining
        audio[..., :count] *= np.linspace(self.value, end, count, endpoint=False, dtype=np.float32)
        audio[..., count:] *= self.target
        self.value = end
        self.remaining -= count


def load_song(path, rate, channels, serial_output, cancelled, online=False, grids=None):
    source = probe_source(path)
    if cancelled.is_set():
        return None
    filters = []
    if serial_output:
        profile = FREQUENCY_PROFILES[DEFAULT_PROFILE_INDEX]
        filters = ["-af", f"highpass=f={profile.highpass},lowpass=f={profile.lowpass}"]
    with ExitStack() as files:
        pcm = files.enter_context(os.fdopen(os.memfd_create("anda-loop"), "w+b"))
        errors = files.enter_context(tempfile.TemporaryFile())
        analysis_pcm = None
        analysis_output = []
        descriptors = ()
        analysis_rate = 16_000
        if online and serial_output and (grids is None or path not in grids):
            # El filtro de la ESP32 puede quitar el instrumento grave de referencia.
            analysis_pcm = files.enter_context(os.fdopen(os.memfd_create("anda-pulso"), "w+b"))
            descriptors = (analysis_pcm.fileno(),)
            analysis_output = [
                "-map", "0:a:0", "-ar", str(analysis_rate), "-ac", "1",
                "-c:a", PCM_CODEC, "-f", PCM_FORMAT, f"pipe:{descriptors[0]}",
            ]
        with subprocess.Popen(
            ["ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-filter_threads", "1", "-i", str(path),
             "-map", "0:a:0", *filters, "-ar", str(rate), "-ac", str(channels),
             "-c:a", PCM_CODEC, "-f", PCM_FORMAT, "-", *analysis_output],
            stdout=pcm, stderr=errors, pass_fds=descriptors,
        ) as process:
            while process.poll() is None:
                if cancelled.wait(0.015):
                    stop_process(process)
                    return None
            if process.returncode:
                errors.seek(0)
                detail = errors.read(800).decode("utf-8", "replace").strip()
                raise PlayerError(f"No se pudo cargar {path.name}. {detail}")
        loop = prepare_cycle(path, pcm, source, rate, channels)
        pcm.seek(0)
        audio = np.fromfile(pcm, dtype="<f4", count=loop.end * channels)
        if audio.size != loop.end * channels:
            raise PlayerError(f"El audio de {path.name} quedó incompleto al cargar.")
        audio = audio.reshape(-1, channels)
        grid = None
        if online:
            if grids is not None and path in grids:
                grid = grids[path]
            elif analysis_pcm is not None:
                analysis_pcm.seek(0)
                mono = np.fromfile(analysis_pcm, dtype="<f4").reshape(-1, 1)
                grid = detect_beat_grid(mono, analysis_rate, cancelled)
            else:
                grid = detect_beat_grid(audio, rate, cancelled)
            if cancelled.is_set():
                return None
        return LoadedSong(path, np.ascontiguousarray(audio.T), loop, online, grid)


class SongLoader:
    def __init__(self, executor, rate, channels, serial_output, grids):
        self.executor = executor
        self.format = (rate, channels, serial_output)
        self.grids = grids
        self.path = None
        self.future = None
        self.cancel = threading.Event()
        self.loaded = None
        self.error = None

    def poll(self, path, online):
        if path != self.path:
            self.cancel.set()
            if self.future is not None:
                self.future.cancel()
            self.path = path
            self.loaded = self.error = None
            self.future = None
            if path is not None:
                self.cancel = threading.Event()
                self.future = self.executor.submit(load_song, path, *self.format, self.cancel, online, self.grids)
        if self.future is not None and self.future.done():
            try:
                self.loaded = self.future.result()
                if self.loaded is not None and self.loaded.online:
                    self.grids[path] = self.loaded.grid
            except LOAD_ERRORS as exc:
                self.error = str(exc)
            self.future = None
        return self.loaded


class Track:
    def __init__(self, loaded, rate, channels, original, target, intro):
        self.loaded = loaded
        self.original = original
        self.rate = rate
        self.beat_anchor = loaded.grid.phase * rate if loaded.grid else 0.0
        self.beats = (
            tuple(point * rate for point in loaded.grid.beats if point * rate < loaded.loop.end)
            if loaded.grid else ()
        )
        self.first_loop_beat = bisect_left(self.beats, loaded.loop.start)
        self.beat_shift = 0.0
        self.cursor = loaded.loop.first if intro else loaded.loop.start
        if not intro and loaded.grid is not None:
            self.cursor = round(self.beat_anchor)
        self.position = float(self.cursor)
        self.stretch = TimeStretch(rate, channels, self._ratio(target))

    @property
    def path(self):
        return self.loaded.path

    def _ratio(self, target):
        return self.original / target if self.original else 1.0

    def _pulse_distances(self, position):
        loop = self.loaded.loop
        wrapped = position >= loop.end
        if wrapped:
            position = loop.start + (position - loop.end) % (loop.end - loop.start)
        first = self.first_loop_beat if wrapped else 0
        index = bisect_left(self.beats, position, lo=first)
        if index == len(self.beats):
            following = loop.end + self.beats[self.first_loop_beat] - loop.start
        else:
            following = self.beats[index]
        if index > first:
            previous = self.beats[index - 1]
        elif wrapped:
            previous = self.beats[-1] - (loop.end - loop.start)
        else:
            previous = following
        return previous - position, following - position

    def beat_offset(self, frames, target, realign=False):
        ratio = self._ratio(target)
        tolerance = 0.5 / ratio
        if self.first_loop_beat < len(self.beats) and math.isclose(
            self.original, self.loaded.grid.bpm, abs_tol=0.05
        ):
            position = self.position - self.beat_shift
            if realign:
                self.beat_shift -= min(self._pulse_distances(position), key=abs)
                return 0
            _, remaining = self._pulse_distances(position - tolerance)
            return min(frames, max(0, math.floor(remaining * ratio)))

        if realign:
            self.beat_anchor = self.position
            return 0
        period = 60 * self.rate / self.original
        elapsed = (self.position - self.beat_anchor) % period
        if elapsed * ratio <= 0.5:
            return 0
        return min(frames, math.floor((period - elapsed) * ratio + 0.5))

    def _feed(self, frames):
        loop = self.loaded.loop
        end = self.cursor + frames
        if end < loop.end:
            audio = self.loaded.audio[:, self.cursor:end]
            self.cursor = end
            return audio
        indices = np.arange(self.cursor, end)
        indices = np.where(indices < loop.end, indices, loop.start + (indices - loop.end) % (loop.end - loop.start))
        self.cursor = loop.start + (end - loop.end) % (loop.end - loop.start)
        return np.ascontiguousarray(self.loaded.audio[:, indices])

    def render(self, frames, target):
        ratio = self._ratio(target)
        self.position += frames / ratio
        return self.stretch.pull(frames, ratio, self._feed)

    def close(self):
        self.stretch.close()


class Playback(AudioSession):
    def __init__(self, selection: SongChoice, usb: ESP32Output | None, settings: MixSettings,
                 grids: dict[Path, BeatGrid | None]):
        super().__init__(usb)
        self.selection = selection
        self.settings = settings
        self.grids = grids
        self.notice = None
        self.following_song = False

    @staticmethod
    def _original(selection, loaded):
        return selection.original or (loaded.grid.bpm if loaded.grid else None)

    def _play(self):
        frames = PIPEWIRE_BLOCK if self.usb is None else AUDIO_PAYLOAD_SIZE // (self.channels * AUDIO_SAMPLE_WIDTH)
        clock = PulseClock(self.rate)
        music_gain = GainRamp(round(self.rate * 0.12))
        click_gain = GainRamp(round(self.rate * 0.025))
        fade = 0.0
        active = incoming = None
        deadline = time.monotonic()
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="anda-load") as executor, ExitStack() as output:
            loader = SongLoader(executor, self.rate, self.channels, self.usb is not None, self.grids)
            try:
                opened = False
                while not self.stopping.is_set():
                    selection = self.selection
                    settings = self.settings
                    song = selection.path if settings.music_enabled else None
                    destination = incoming or active
                    needs_load = destination is None or destination.path != song
                    loaded = loader.poll(song if needs_load else None, selection.online)
                    if destination is not None and destination.path == song:
                        destination.original = self._original(selection, destination.loaded)
                    original = self._original(selection, loaded) if loaded is not None else selection.original
                    bpm = settings.bpm or (active.original if active else original) or DEFAULT_BPM
                    if self.paused.is_set():
                        self.stopping.wait(0.02)
                        deadline = time.monotonic()
                        continue

                    if not opened:
                        if song is not None and loaded is None:
                            if loader.error:
                                raise PlayerError(loader.error)
                            if selection.online and song not in self.grids:
                                self.notice = "Analizando ritmo con Librosa…"
                            self.stopping.wait(0.01)
                            continue
                        transport, pipewire = self._open_output(output)
                        deadline = time.monotonic()
                        initial_click = settings.click / 100
                        if loaded is not None and loaded.online and original is None:
                            initial_click = 0
                        click_gain.value = click_gain.target = initial_click
                        opened = True

                    realign = clock.alignment != settings.alignment
                    beat, step = clock.advance(frames, bpm, settings.alignment)
                    tracked = active is not None and active.loaded.grid is not None and song is not None
                    if tracked:
                        beat = active.beat_offset(frames, bpm, realign)
                    self.notice = None
                    start = 0
                    offset = 0
                    if active is None and song is not None:
                        if loader.error:
                            self.notice = f"No se pudo cargar {song.stem}."
                        elif loaded is None:
                            self.notice = f"Cargando {song.stem}"
                        elif not self.ready or beat < frames:
                            start = beat if self.ready else 0
                            active = Track(loaded, self.rate, self.channels, original, bpm, intro=not self.ready)
                            tracked = loaded.grid is not None
                            if tracked:
                                beat = start + active.beat_offset(frames - start, bpm)
                            if not self.ready:
                                music_gain.value = music_gain.target = settings.music / 100
                        else:
                            self.notice = f"{song.stem} lista · Esperando el pulso"
                    elif incoming is None and song is not None and active.path != song:
                        if not original or not active.original:
                            self.notice = "Indica el BPM original de ambas canciones para hacer el puente."
                        elif loader.error:
                            self.notice = f"No se pudo cambiar a {song.stem}. Sigue sonando {active.path.stem}."
                        elif loaded is None:
                            self.notice = f"Cargando {song.stem} · Suena {active.path.stem}"
                        else:
                            self.notice = f"{song.stem} lista · Esperando el pulso"
                            if beat < frames:
                                offset = beat
                                incoming = Track(loaded, self.rate, self.channels, original, bpm, intro=False)
                                fade = 0.0

                    if active is not None and start == 0:
                        audio = active.render(frames, bpm)
                    else:
                        audio = np.zeros((self.channels, frames), dtype=np.float32)
                        if active is not None:
                            audio[:, start:] = active.render(frames - start, bpm)
                    audible_click = (
                        active is None or not active.loaded.online or active.original is not None
                        or (incoming is not None and incoming.original is not None)
                    )
                    if incoming is not None:
                        self.notice = f"Mezclando {active.path.stem} → {incoming.path.stem}"
                        count = frames - offset
                        weights = np.minimum(1, (fade + step * np.arange(count)) / FADE_BEATS)
                        weights = (0.5 - 0.5 * np.cos(np.pi * weights)).astype(np.float32)
                        audio[:, offset:] *= 1 - weights
                        audio[:, offset:] += incoming.render(count, bpm) * weights
                        fade += count * step
                        if fade >= FADE_BEATS:
                            active.close()
                            active, incoming = incoming, None
                            self.notice = None
                    music_gain.apply(audio, settings.music / 100 if song is not None and active is not None else 0)
                    self.following_song = tracked
                    if tracked and beat < frames:
                        clock.phase = ((frames - beat) * step) % 1
                    click = clock.render(frames, beat, settings.sound)
                    click_gain.apply(click, settings.click / 100 if audible_click or song is None else 0)
                    audio += click
                    pcm = (np.clip(audio.T, -1, 1) * (32767 * self.gain_limit)).astype("<i2").tobytes()
                    if transport is not None:
                        transport.send_packet(pcm)
                        now = time.monotonic()
                        deadline = max(deadline + frames / self.rate, now)
                        self.stopping.wait(max(0, deadline - now))
                    elif not self._write_pipewire(pipewire, pcm):
                        return
                    self.ready = True
            finally:
                loader.cancel.set()
                if active is not None:
                    active.close()
                if incoming is not None:
                    incoming.close()
