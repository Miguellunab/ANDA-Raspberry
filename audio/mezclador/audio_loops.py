"""Genera bucles continuos en la frecuencia de muestreo del MP3."""

import json
import math
import re
import struct
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from anda_player import PlayerError


BPM_SUFFIX = re.compile(r"(?<!\d)(\d{2,3})(?:\s*bpm)?$", re.IGNORECASE)
COUNT_IN = re.compile(r"(?:cumbia|electronica|jpop|rock|ryb|salsa|samba)\s*c\d{2,3}",
                      re.IGNORECASE)
BPM_OVERRIDES = {"rock c110": 100}
MP3_DECODER_DELAY = 529
PCM_FORMAT = "f32le"
PCM_CODEC = "pcm_f32le"
PCM_SAMPLE_BYTES = 4


@dataclass(frozen=True)
class LoopSource:
    rate: int
    channels: int
    program: tuple[int, int, int] | None


@dataclass(frozen=True)
class LoopRegion:
    first: int
    start: int
    end: int


def original_bpm(song: Path) -> int | None:
    if song.stem.casefold() in BPM_OVERRIDES:
        return BPM_OVERRIDES[song.stem.casefold()]
    match = BPM_SUFFIX.search(song.stem)
    return (int(match[1]) or None) if match else None


def _program_bounds(stream: dict, metadata: dict, rate: int) -> tuple[int, int, int] | None:
    """Reconoce exportaciones iTunes cuyo relleno sigue presente en el PCM."""
    if stream.get("codec_name") != "mp3" or stream.get("start_time") != "0.000000":
        return None
    tags = {key.casefold(): value for key, value in metadata.get("tags", {}).items()}
    fields = tags.get("itunsmpb", "").split()
    if len(fields) < 4:
        return None
    try:
        delay, padding, samples = (int(field, 16) for field in fields[1:4])
        stored_samples = round(float(metadata["duration"]) * rate)
    except (KeyError, ValueError, OverflowError):
        return None
    # Si el demuxer ya aplicó el recorte, no debemos volver a aplicarlo.
    if (delay < 0 or padding < MP3_DECODER_DELAY or samples < rate // 10
            or abs(stored_samples - (delay + padding + samples)) > 1):
        return None
    boundary = delay + MP3_DECODER_DELAY
    return boundary, samples, stored_samples


def probe_source(song: Path) -> LoopSource:
    command = [
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=codec_name,sample_rate,channels,start_time:format=duration:format_tags=iTunSMPB",
        "-of", "json", str(song),
    ]
    try:
        result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=6)
        probe = json.loads(result.stdout)
        stream = probe["streams"][0]
        rate = int(stream["sample_rate"])
        channels = int(stream["channels"])
        if rate <= 0 or channels <= 0:
            raise ValueError("formato de audio inválido")
    except (KeyError, IndexError, ValueError, subprocess.SubprocessError) as exc:
        raise PlayerError(f"No se pudo preparar el bucle de {song.name}.") from exc

    return LoopSource(rate, channels, _program_bounds(stream, probe.get("format", {}), rate))


def _crossfade(pcm: BinaryIO, start: int, end: int, fade: int, channels: int) -> None:
    frame_bytes = channels * PCM_SAMPLE_BYTES
    sample_format = f"<{fade * channels}f"
    pcm.seek((start - fade) * frame_bytes)
    head = struct.unpack(sample_format, pcm.read(fade * frame_bytes))
    pcm.seek((end - fade) * frame_bytes)
    tail = struct.unpack(sample_format, pcm.read(fade * frame_bytes))
    mixed = []
    for frame in range(fade):
        weight = 0.5 - 0.5 * math.cos(math.pi * frame / (fade - 1)) if fade > 1 else 1.0
        for channel in range(channels):
            i = frame * channels + channel
            mixed.append(tail[i] * (1 - weight) + head[i] * weight)
    pcm.seek((end - fade) * frame_bytes)
    pcm.write(struct.pack(sample_format, *mixed))
    pcm.flush()


def prepare_cycle(song: Path, pcm: BinaryIO, source: LoopSource,
                  rate: int, channels: int) -> LoopRegion:
    """Suaviza la unión en PCM y devuelve los límites de la introducción y el bucle."""
    frames = pcm.seek(0, 2) // (channels * PCM_SAMPLE_BYTES)
    if not frames:
        raise PlayerError(f"{song.name} no contiene muestras de audio.")

    bounds = source.program
    if bounds is None or abs(frames - bounds[2] * rate / source.rate) > 2:
        # Si el MP3 no declara el inicio y el final musicales, solapa las puntas.
        fade = min(frames // 8, round(rate * 0.025))
        first, start, end = 0, fade, frames
    else:
        boundary, samples, _ = bounds
        boundary = round(boundary * rate / source.rate)
        samples = round(samples * rate / source.rate)
        bpm = original_bpm(song)
        # Sitúa el corte antes del ataque, sin cambiar la duración del compás.
        lead = min(boundary, round(rate * 0.005))
        first = boundary - lead
        start = first
        if bpm and COUNT_IN.fullmatch(song.stem):
            count_in = round(rate * 240 / bpm)
            bar = rate * 240 / bpm
            bars = round((samples - count_in) / bar)
            if bars > 0 and abs(samples - count_in - bars * bar) <= rate * 0.002:
                start += count_in
        end = first + samples
        fade = min(start, max(1, round(rate * 0.008)))

    if fade:
        _crossfade(pcm, start, end, fade, channels)
    return LoopRegion(first, start, end)
