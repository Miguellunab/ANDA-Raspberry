#!/usr/bin/env python3
"""ANDA: reproductor MP3 por USB-Serial para una ESP32.

El audio nunca se dirige a ALSA: ffmpeg entrega PCM filtrado por stdout y este
programa lo encapsula en el protocolo ANDA antes de enviarlo por pyserial.
"""

from __future__ import annotations

import argparse
import enum
import json
import math
import os
import select
import shutil
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
import tty
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

try:
    import serial
    from serial.tools import list_ports
except ImportError:  # Se informa de forma clara en main().
    serial = None
    list_ports = None


AUDIO_SAMPLE_RATE = 32_000
AUDIO_CHANNELS = 1
AUDIO_SAMPLE_WIDTH = 2
AUDIO_PAYLOAD_SIZE = 256
AUDIO_FORMAT = "s16le"
AUDIO_CODEC = "pcm_s16le"
BAUDRATE = 921_600
ACK_TIMEOUT = 2.0
READY_TIMEOUT = 12.0

# Único punto que debe cambiarse para elevar el techo durante pruebas futuras.
# 0.35 significa que 100 % en la interfaz equivale como máximo a ganancia 0.35.
MAX_SAFE_GAIN = 0.35
DEFAULT_VOLUME = 20
VOLUME_STEP = 5
TEST_TONE_AMPLITUDE = 0.10
TEST_TONE_DURATION = 3.0
SPEAKER_TONE_DURATION = 0.4
SPEAKER_PAUSE_DURATION = 0.12
SPEAKER_TEST_FREQUENCIES = (
    200, 300, 400, 500, 750, 1_000, 1_500, 2_000,
    3_000, 4_000, 6_000, 8_000, 10_000,
)
SWEEP_START_HZ = 200
SWEEP_END_HZ = 10_000
SWEEP_DURATION = 8.0
TEST_PAYLOAD_SIZES = (AUDIO_PAYLOAD_SIZE,)
NEAR_SATURATION_LEVEL = round(32767 * 0.99)

MAGIC = b"ANDA"
ACK = 0x06
NACK = 0x15
READY = b"ANDA_AUDIO_READY"


class PlayerError(RuntimeError):
    pass


class PacketNack(PlayerError):
    pass


class PacketTimeout(PlayerError):
    pass


class StreamInterrupted(Exception):
    pass


@dataclass(frozen=True)
class FrequencyProfile:
    name: str
    highpass: int
    lowpass: int


FREQUENCY_PROFILES = (
    FrequencyProfile("VOICE", 300, 4_500),
    FrequencyProfile("BALANCED", 200, 8_000),
    FrequencyProfile("WIDE", 150, 10_000),
)
DEFAULT_PROFILE_INDEX = 1


class Playlist:
    def __init__(self, songs_dir: Path):
        self.directory = songs_dir
        if not songs_dir.is_dir():
            raise PlayerError(f"No existe la carpeta de canciones: {songs_dir}")
        self.songs = sorted(
            (p for p in songs_dir.iterdir() if p.is_file() and p.suffix.lower() == ".mp3"),
            key=lambda p: p.name.casefold(),
        )
        if not self.songs:
            raise PlayerError(f"No hay archivos .mp3 en: {songs_dir}")
        self.index = 0

    @property
    def current(self) -> Path:
        return self.songs[self.index]

    def next(self) -> Path:
        self.index = (self.index + 1) % len(self.songs)
        return self.current

    def previous(self) -> Path:
        self.index = (self.index - 1) % len(self.songs)
        return self.current

    def select(self, one_based_index: int) -> Path:
        if not 1 <= one_based_index <= len(self.songs):
            raise PlayerError(f"Número fuera de rango (1-{len(self.songs)})")
        self.index = one_based_index - 1
        return self.current


def find_songs_directory(program_dir: Path, explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    # Instalación habitual: reproductor/Canciones. En este proyecto histórico la
    # colección está en el módulo hermano Canciones/Canciones.
    candidates = (
        program_dir / "Canciones",
        program_dir.parent / "Canciones" / "Canciones",
        program_dir.parent / "Canciones",
    )
    for candidate in candidates:
        if candidate.is_dir() and any(
            p.is_file() and p.suffix.lower() == ".mp3" for p in candidate.iterdir()
        ):
            return candidate
    return candidates[0]


def discover_ports() -> list:
    if list_ports is None:
        return []
    ports = list(list_ports.comports())

    def score(p) -> tuple[int, str]:
        text = " ".join(str(x or "") for x in (p.device, p.description, p.manufacturer, p.product, p.hwid)).lower()
        value = 0
        for marker, points in (("esp32", 100), ("cp210", 60), ("ch340", 50), ("ch341", 50), ("usb serial", 20)):
            if marker in text:
                value += points
        if p.device.startswith(("/dev/ttyUSB", "/dev/ttyACM")):
            value += 10
        return (-value, p.device)

    return sorted((p for p in ports if p.device.startswith(("/dev/ttyUSB", "/dev/ttyACM"))), key=score)


def print_port_identity(port: str) -> None:
    match = next((item for item in discover_ports() if item.device == port), None)
    if match is None:
        print(f"Dispositivo detectado: {port} (sin metadatos USB disponibles)")
        return
    print(f"Dispositivo detectado: {match.device}")
    print(f"Descripción USB: {match.description or '<no disponible>'}")
    print(f"HWID USB: {match.hwid or '<no disponible>'}")
    if match.vid is not None and match.pid is not None:
        print(f"VID:PID: {match.vid:04X}:{match.pid:04X}")
    if match.serial_number:
        print(f"Número de serie USB: {match.serial_number}")


class ESP32AudioTransport:
    def __init__(self, port: str, baudrate: int = BAUDRATE):
        if serial is None:
            raise PlayerError("Falta pyserial. Instálelo con: python3 -m pip install pyserial")
        self.port = port
        self.baudrate = baudrate
        self.serial = None
        self._lock = threading.Lock()

    def open(self) -> None:
        try:
            self.serial = serial.Serial(
                port=self.port,
                baudrate=self.baudrate,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=0.1,
                write_timeout=ACK_TIMEOUT,
                xonxoff=False,
                rtscts=False,
                dsrdtr=False,
            )
            # No forzamos un pulso de reset adicional; muchos adaptadores ya reinician
            # al abrir. Dejamos las líneas inactivas cuando el driver lo permite.
            try:
                self.serial.dtr = False
                self.serial.rts = False
            except (OSError, ValueError):
                pass
            self._wait_ready()
            self.serial.reset_input_buffer()
            self.serial.reset_output_buffer()
        except (serial.SerialException, OSError) as exc:
            self.close()
            raise PlayerError(f"No se pudo preparar {self.port}: {exc}") from exc

    def _wait_ready(self) -> None:
        assert self.serial is not None
        deadline = time.monotonic() + READY_TIMEOUT
        received = bytearray()
        while time.monotonic() < deadline:
            data = self.serial.read(max(1, self.serial.in_waiting))
            if data:
                received.extend(data)
                if READY in received:
                    return
                if len(received) > 4096:
                    del received[:-len(READY)]
        preview = bytes(received[-160:]).decode("utf-8", "replace").strip()
        detail = f" Último texto: {preview!r}." if preview else ""
        raise PlayerError(f"Timeout esperando ANDA_AUDIO_READY en {self.port}.{detail}")

    def send_packet(self, payload: bytes) -> None:
        if not payload or len(payload) > AUDIO_PAYLOAD_SIZE or len(payload) % AUDIO_SAMPLE_WIDTH:
            raise PlayerError(f"Payload PCM inválido: {len(payload)} bytes")
        frame = MAGIC + struct.pack("<H", len(payload)) + payload
        with self._lock:
            if self.serial is None or not self.serial.is_open:
                raise PlayerError("El puerto serie no está abierto")
            try:
                self.serial.write(frame)
                self.serial.flush()
            except (serial.SerialException, serial.SerialTimeoutException) as exc:
                raise PlayerError(f"Error enviando audio: {exc}") from exc
            response = self._read_ack()
            if response == ACK:
                return
            if response == NACK:
                raise PacketNack("ESP32 respondió NACK 0x15")
            raise PacketTimeout(f"TIMEOUT esperando ACK después de {ACK_TIMEOUT:g} s")

    def _read_ack(self) -> int | None:
        assert self.serial is not None
        deadline = time.monotonic() + ACK_TIMEOUT
        while time.monotonic() < deadline:
            value = self.serial.read(1)
            if not value:
                continue
            if value[0] in (ACK, NACK):
                return value[0]
            # Ignora texto/bytes residuales sin confundirlos con control de flujo.
        return None

    def close(self) -> None:
        if self.serial is not None:
            try:
                self.serial.close()
            except Exception:
                pass
            self.serial = None


def test_serial_link(transport: ESP32AudioTransport) -> None:
    """Envía una sola muestra cero y muestra la respuesta cruda, sin reintentos."""
    if transport.serial is None or not transport.serial.is_open:
        raise PlayerError("El puerto serie no está abierto")

    payload = b"\x00\x00"
    frame = MAGIC + struct.pack("<H", len(payload)) + payload
    print(f"TX: {frame.hex(' ').upper()}", flush=True)

    received = bytearray()
    first_rx_elapsed: float | None = None
    started = time.monotonic()
    try:
        transport.serial.write(frame)
        transport.serial.flush()
    except (serial.SerialException, serial.SerialTimeoutException) as exc:
        raise PlayerError(f"Error enviando prueba de enlace: {exc}") from exc

    deadline = started + ACK_TIMEOUT
    while time.monotonic() < deadline:
        waiting = transport.serial.in_waiting
        data = transport.serial.read(max(1, waiting))
        if data:
            if first_rx_elapsed is None:
                first_rx_elapsed = time.monotonic() - started
            received.extend(data)

    elapsed = time.monotonic() - started
    if received:
        print(f"RX: {received.hex(' ').upper()}")
        print(f"Primer RX tras: {first_rx_elapsed:.3f} s")
        print(f"Ventana total de recepción: {elapsed:.3f} s")
        print("Timeout: no")
    else:
        print("RX: <sin respuesta>")
        print(f"Tiempo esperado: {elapsed:.3f} s")
        print("Timeout: sí")


def wait_for_raw_ack(serial_port, timeout: float = ACK_TIMEOUT) -> tuple[int | None, float, bytes]:
    """Espera un ACK/NACK sin reintentar y conserva todos los bytes observados."""
    started = time.monotonic()
    received = bytearray()
    while time.monotonic() - started < timeout:
        data = serial_port.read(max(1, serial_port.in_waiting))
        if not data:
            continue
        received.extend(data)
        for value in data:
            if value in (ACK, NACK):
                return value, time.monotonic() - started, bytes(received)
    return None, time.monotonic() - started, bytes(received)


def test_payload_sizes(transport: ESP32AudioTransport) -> None:
    """Prueba una sola trama silenciosa por tamaño, sin reintentos."""
    if transport.serial is None or not transport.serial.is_open:
        raise PlayerError("El puerto serie no está abierto")

    print("Prueba de payloads silenciosos; una transmisión por tamaño, sin reintentos.")
    for index, size in enumerate(TEST_PAYLOAD_SIZES):
        if index:
            time.sleep(0.2)

        # Evita atribuir al paquete actual un ACK tardío del paquete anterior.
        residual_count = transport.serial.in_waiting
        residual = transport.serial.read(residual_count) if residual_count else b""
        if residual:
            print(f"  RX residual descartado: {residual.hex(' ').upper()}")

        payload = bytes(size)
        frame = MAGIC + struct.pack("<H", size) + payload
        try:
            transport.serial.write(frame)
            transport.serial.flush()
        except (serial.SerialException, serial.SerialTimeoutException) as exc:
            print(f"Payload {size} bytes -> ERROR TX: {exc}")
            continue

        response, elapsed, received = wait_for_raw_ack(transport.serial)
        milliseconds = elapsed * 1000.0
        if response == ACK:
            print(f"Payload {size} bytes -> ACK 0x06 - {milliseconds:.1f} ms")
        elif response == NACK:
            print(f"Payload {size} bytes -> NACK 0x15 - {milliseconds:.1f} ms")
        else:
            suffix = f"; RX: {received.hex(' ').upper()}" if received else ""
            print(f"Payload {size} bytes -> TIMEOUT - {milliseconds:.1f} ms{suffix}")
            print("  El siguiente paquete comienza nuevamente con ANDA; la resincronización depende del firmware.")


def generate_test_tone(frequency: float, duration: float = TEST_TONE_DURATION) -> tuple[list[int], bytes]:
    """Genera PCM mono signed 16-bit little-endian, sin encabezado."""
    if not 0 < frequency < AUDIO_SAMPLE_RATE / 2:
        raise PlayerError(
            f"Frecuencia de prueba inválida: debe estar entre 0 y {AUDIO_SAMPLE_RATE / 2:g} Hz"
        )
    sample_count = round(duration * AUDIO_SAMPLE_RATE)
    peak = round(32767 * TEST_TONE_AMPLITUDE)
    samples = [
        round(peak * math.sin(2.0 * math.pi * frequency * index / AUDIO_SAMPLE_RATE))
        for index in range(sample_count)
    ]
    pcm = struct.pack(f"<{sample_count}h", *samples)
    return samples, pcm


def generate_sweep(
    start_frequency: float = SWEEP_START_HZ,
    end_frequency: float = SWEEP_END_HZ,
    duration: float = SWEEP_DURATION,
) -> bytes:
    """Genera un chirp lineal s16le mono con amplitud de prueba conservadora."""
    if not 0 < start_frequency < end_frequency < AUDIO_SAMPLE_RATE / 2:
        raise PlayerError("Rango de sweep inválido para el sample rate configurado")
    sample_count = round(duration * AUDIO_SAMPLE_RATE)
    peak = round(32767 * TEST_TONE_AMPLITUDE)
    rate = (end_frequency - start_frequency) / duration
    samples = [
        round(
            peak
            * math.sin(
                2.0 * math.pi * (start_frequency * index / AUDIO_SAMPLE_RATE
                                  + 0.5 * rate * (index / AUDIO_SAMPLE_RATE) ** 2)
            )
        )
        for index in range(sample_count)
    ]
    return struct.pack(f"<{sample_count}h", *samples)


def analyze_pcm_block(pcm: bytes) -> str:
    """Resume un bloque s16le sin modificar las muestras que serán enviadas."""
    if not pcm or len(pcm) % AUDIO_SAMPLE_WIDTH:
        raise PlayerError(f"Bloque PCM inválido para diagnóstico: {len(pcm)} bytes")
    sample_count = len(pcm) // AUDIO_SAMPLE_WIDTH
    samples = struct.unpack(f"<{sample_count}h", pcm)
    rms = math.sqrt(sum(sample * sample for sample in samples) / sample_count)
    near_saturation = sum(abs(sample) >= NEAR_SATURATION_LEVEL for sample in samples)
    negative_clips = samples.count(-32768)
    positive_clips = samples.count(32767)
    return (
        f"PCM diagnóstico: primeras 20 muestras int16={list(samples[:20])}; "
        f"min={min(samples)}, max={max(samples)}, RMS={rms:.2f}, "
        f"cercanas a saturación={100.0 * near_saturation / sample_count:.4f}%, "
        f"-32768={negative_clips}, 32767={positive_clips}"
    )


def send_test_pcm(transport: ESP32AudioTransport, pcm: bytes) -> tuple[int, int, int, int]:
    """Envía PCM de prueba por el transporte normal y devuelve sus contadores."""
    if transport.serial is None or not transport.serial.is_open:
        raise PlayerError("El puerto serie no está abierto")
    packets_sent = 0
    acknowledgements = 0
    nacks = 0
    timeouts = 0

    for packet_number, offset in enumerate(range(0, len(pcm), AUDIO_PAYLOAD_SIZE), 1):
        payload = pcm[offset : offset + AUDIO_PAYLOAD_SIZE]
        if len(payload) % AUDIO_SAMPLE_WIDTH:
            raise PlayerError(f"Payload PCM desalineado en paquete {packet_number}: {len(payload)} bytes")
        try:
            transport.send_packet(payload)
        except PacketNack:
            packets_sent += 1
            nacks += 1
            print(f"NACK en paquete {packet_number}")
            break
        except PacketTimeout:
            packets_sent += 1
            timeouts += 1
            print(f"TIMEOUT en paquete {packet_number}")
            break
        packets_sent += 1
        acknowledgements += 1

    return packets_sent, acknowledgements, nacks, timeouts


def print_test_summary(counts: tuple[int, int, int, int], elapsed: float) -> None:
    packets_sent, acknowledgements, nacks, timeouts = counts
    print(f"Paquetes enviados: {packets_sent}")
    print(f"ACK recibidos: {acknowledgements}")
    print(f"NACK: {nacks}")
    print(f"Timeouts: {timeouts}")
    print(f"Tiempo real de reproducción: {elapsed:.2f} s")


def play_test_tone(transport: ESP32AudioTransport, frequency: float) -> None:
    samples, pcm = generate_test_tone(frequency)
    print(f"Primeras 20 muestras int16: {samples[:20]}")
    print(
        f"Tono diagnóstico: {frequency:g} Hz, {AUDIO_SAMPLE_RATE} Hz, mono, "
        f"{AUDIO_FORMAT}, amplitud {TEST_TONE_AMPLITUDE:.0%}, "
        f"duración {TEST_TONE_DURATION:g} s"
    )
    print(f"Iniciando tono {frequency:g} Hz")
    print(f"Payload: {AUDIO_PAYLOAD_SIZE} bytes")
    started = time.monotonic()
    counts = send_test_pcm(transport, pcm)
    print_test_summary(counts, time.monotonic() - started)


def play_speaker_test(transport: ESP32AudioTransport) -> None:
    totals = [0, 0, 0, 0]
    pause_pcm = bytes(round(SPEAKER_PAUSE_DURATION * AUDIO_SAMPLE_RATE) * AUDIO_SAMPLE_WIDTH)
    started = time.monotonic()
    print(
        f"Test del altavoz: {AUDIO_SAMPLE_RATE} Hz, {AUDIO_FORMAT}, mono, "
        f"amplitud {TEST_TONE_AMPLITUDE:.0%}, payload {AUDIO_PAYLOAD_SIZE} bytes"
    )
    for index, frequency in enumerate(SPEAKER_TEST_FREQUENCIES):
        print(f"Probando: {frequency} Hz", flush=True)
        _, pcm = generate_test_tone(frequency, SPEAKER_TONE_DURATION)
        counts = send_test_pcm(transport, pcm)
        totals = [total + count for total, count in zip(totals, counts)]
        if counts[2] or counts[3]:
            break
        if index != len(SPEAKER_TEST_FREQUENCIES) - 1:
            counts = send_test_pcm(transport, pause_pcm)
            totals = [total + count for total, count in zip(totals, counts)]
            if counts[2] or counts[3]:
                break
    print_test_summary(tuple(totals), time.monotonic() - started)


def play_sweep(transport: ESP32AudioTransport) -> None:
    print(
        f"Sweep: {SWEEP_START_HZ}-{SWEEP_END_HZ} Hz, {AUDIO_SAMPLE_RATE} Hz, "
        f"{AUDIO_FORMAT}, mono, amplitud {TEST_TONE_AMPLITUDE:.0%}"
    )
    started = time.monotonic()
    counts = send_test_pcm(transport, generate_sweep())
    print_test_summary(counts, time.monotonic() - started)


class State(enum.Enum):
    STOPPED = "Detenido"
    PLAYING = "Reproduciendo"
    PAUSED = "Pausado"
    ERROR = "Error"


@dataclass
class Snapshot:
    song: str
    state: str
    volume: int
    position: float
    duration: float
    profile: str
    highpass: int
    lowpass: int
    error: str | None


class AudioPlayer:
    def __init__(self, playlist: Playlist, transport: ESP32AudioTransport,
                 initial_profile: FrequencyProfile | None = None):
        self.playlist = playlist
        self.transport = transport
        self.volume = DEFAULT_VOLUME
        self.position = 0.0
        self.duration = 0.0
        self.state = State.STOPPED
        self.error: str | None = None
        self.profile = initial_profile or FREQUENCY_PROFILES[DEFAULT_PROFILE_INDEX]
        self._condition = threading.Condition()
        self._generation = 0
        self._shutdown = False
        self._process: subprocess.Popen | None = None
        self._thread = threading.Thread(target=self._worker, name="anda-audio", daemon=True)
        self._thread.start()

    def play_pause(self) -> None:
        with self._condition:
            if self.state == State.PLAYING:
                self.state = State.PAUSED
            else:
                if self.state in (State.STOPPED, State.ERROR) and self.position >= self.duration:
                    self.position = 0.0
                self.error = None
                self.state = State.PLAYING
            self._condition.notify_all()

    def stop(self) -> None:
        with self._condition:
            self.state = State.STOPPED
            self.position = 0.0
            self._generation += 1
            self._terminate_ffmpeg_locked()
            self._condition.notify_all()

    def next(self) -> None:
        self._change_song(1)

    def previous(self) -> None:
        self._change_song(-1)

    def select(self, index: int) -> None:
        with self._condition:
            was_stopped = self.state == State.STOPPED
            self.playlist.select(index)
            self.position = 0.0
            self.duration = 0.0
            self.error = None
            self._generation += 1
            self._terminate_ffmpeg_locked()
            self.state = State.STOPPED if was_stopped else State.PLAYING
            self._condition.notify_all()

    def _change_song(self, direction: int) -> None:
        with self._condition:
            was_stopped = self.state == State.STOPPED
            self.playlist.next() if direction > 0 else self.playlist.previous()
            self.position = self.duration = 0.0
            self.error = None
            self._generation += 1
            self._terminate_ffmpeg_locked()
            self.state = State.STOPPED if was_stopped else State.PLAYING
            self._condition.notify_all()

    def change_volume(self, delta: int) -> None:
        with self._condition:
            new_value = max(0, min(100, self.volume + delta))
            if new_value != self.volume:
                self.volume = new_value
                # Reiniciar desde los samples confirmados por ACK aplica el nuevo filtro.
                self._generation += 1
                self._terminate_ffmpeg_locked()
                self._condition.notify_all()

    def change_profile(self) -> None:
        with self._condition:
            old_profile = self.profile
            try:
                index = FREQUENCY_PROFILES.index(old_profile)
            except ValueError:  # Un perfil CUSTOM entra al ciclo por VOICE.
                index = -1
            self.profile = FREQUENCY_PROFILES[(index + 1) % len(FREQUENCY_PROFILES)]
            self._generation += 1
            self._terminate_ffmpeg_locked()
            self._condition.notify_all()
            print(
                f"\nPerfil cambiado: {old_profile.name} -> {self.profile.name}\n"
                f"Nuevo rango: {self.profile.highpass}-{self.profile.lowpass} Hz",
                flush=True,
            )

    def snapshot(self) -> Snapshot:
        with self._condition:
            return Snapshot(self.playlist.current.name, self.state.value, self.volume,
                            self.position, self.duration, self.profile.name,
                            self.profile.highpass, self.profile.lowpass, self.error)

    def close(self) -> None:
        with self._condition:
            self._shutdown = True
            self._generation += 1
            self._terminate_ffmpeg_locked()
            self._condition.notify_all()
        self._thread.join(timeout=3.0)
        self.transport.close()

    def _terminate_ffmpeg_locked(self) -> None:
        process = self._process
        if process is not None and process.poll() is None:
            process.terminate()

    def _probe_duration(self, song: Path) -> float:
        command = ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                   "-of", "json", str(song)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=10, check=True)
        return max(0.0, float(json.loads(result.stdout)["format"]["duration"]))

    def _ffmpeg_command(self, song: Path, position: float, volume: int,
                        profile: FrequencyProfile) -> list[str]:
        gain = MAX_SAFE_GAIN * volume / 100.0
        # aresample al final deja explícito el formato; no hay normalización ni AGC.
        audio_filter = (
            f"highpass=f={profile.highpass},lowpass=f={profile.lowpass},volume={gain:.6f},"
            f"aresample={AUDIO_SAMPLE_RATE}"
        )
        command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"]
        if position > 0:
            command += ["-ss", f"{position:.6f}"]
        command += ["-i", str(song), "-vn", "-af", audio_filter,
                    "-ac", str(AUDIO_CHANNELS),
                    "-ar", str(AUDIO_SAMPLE_RATE),
                    "-c:a", AUDIO_CODEC, "-f", AUDIO_FORMAT, "pipe:1"]
        return command

    def _worker(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._shutdown or self.state == State.PLAYING)
                if self._shutdown:
                    return
                generation = self._generation
                song = self.playlist.current
                start = self.position
                volume = self.volume
                profile = self.profile
            try:
                duration = self._probe_duration(song)
                with self._condition:
                    if generation != self._generation:
                        continue
                    self.duration = duration
                self._stream(song, start, volume, profile, generation)
                with self._condition:
                    if generation != self._generation or self.state != State.PLAYING:
                        continue
                    self.playlist.next()  # loop automático al terminar la última.
                    self.position = self.duration = 0.0
                    self._generation += 1
                    self._condition.notify_all()
            except StreamInterrupted:
                continue
            except Exception as exc:
                with self._condition:
                    if not self._shutdown and generation == self._generation:
                        self.error = str(exc)
                        self.state = State.ERROR

    def _stream(self, song: Path, start: float, volume: int,
                profile: FrequencyProfile, generation: int) -> None:
        command = self._ffmpeg_command(song, start, volume, profile)
        gain = MAX_SAFE_GAIN * volume / 100.0
        print(
            f"\nArchivo: {song}\n"
            f"Sample rate: {AUDIO_SAMPLE_RATE} Hz\n"
            f"Formato: {AUDIO_FORMAT}\n"
            f"Canales: {AUDIO_CHANNELS}\n"
            f"Payload: {AUDIO_PAYLOAD_SIZE} bytes\n"
            f"Perfil: {profile.name}\n"
            f"Filtro: {profile.highpass}-{profile.lowpass} Hz\n"
            f"Volumen: {volume}% (ganancia digital {gain:.4f})",
            flush=True,
        )
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        assert process.stdout is not None
        with self._condition:
            if generation != self._generation:
                process.terminate()
                raise StreamInterrupted
            self._process = process
        packets_sent = 0
        acknowledgements = 0
        nacks = 0
        timeouts = 0
        stream_started = time.monotonic()
        pcm_diagnosed = False

        def send_pcm(payload: bytes) -> None:
            nonlocal packets_sent, acknowledgements, nacks, timeouts
            packet_number = packets_sent + 1
            packets_sent += 1
            try:
                self.transport.send_packet(payload)
            except PacketNack:
                nacks += 1
                print(f"\nNACK en paquete {packet_number}", flush=True)
                raise
            except PacketTimeout:
                timeouts += 1
                print(f"\nTIMEOUT en paquete {packet_number}", flush=True)
                raise
            acknowledgements += 1

        try:
            pending = bytearray()
            while True:
                with self._condition:
                    while self.state == State.PAUSED and generation == self._generation and not self._shutdown:
                        # ffmpeg queda bloqueado por backpressure del pipe y no avanza el MP3.
                        self._condition.wait()
                    if self._shutdown or generation != self._generation or self.state != State.PLAYING:
                        raise StreamInterrupted
                chunk = process.stdout.read(AUDIO_PAYLOAD_SIZE - len(pending))
                with self._condition:
                    while self.state == State.PAUSED and generation == self._generation and not self._shutdown:
                        self._condition.wait()
                    if self._shutdown or generation != self._generation or self.state != State.PLAYING:
                        # Stop/Next/Previous descartan tanto chunk como pending.
                        raise StreamInterrupted
                if not chunk:
                    if pending:
                        if len(pending) % AUDIO_SAMPLE_WIDTH:
                            raise PlayerError(
                                f"ffmpeg produjo un byte PCM incompleto al final: {len(pending)} bytes"
                            )
                        send_pcm(bytes(pending))
                        with self._condition:
                            if generation != self._generation or self.state != State.PLAYING:
                                raise StreamInterrupted
                            self.position += len(pending) / (
                                AUDIO_SAMPLE_RATE * AUDIO_CHANNELS * AUDIO_SAMPLE_WIDTH
                            )
                    rc = process.wait(timeout=2)
                    if rc != 0:
                        stderr = process.stderr.read().decode("utf-8", "replace") if process.stderr else ""
                        raise PlayerError(f"ffmpeg terminó con código {rc}: {stderr.strip()}")
                    return
                pending.extend(chunk)
                if len(pending) == AUDIO_PAYLOAD_SIZE:
                    if not pcm_diagnosed:
                        print(analyze_pcm_block(bytes(pending)), flush=True)
                        pcm_diagnosed = True
                    send_pcm(bytes(pending))
                    with self._condition:
                        if generation != self._generation or self.state not in (State.PLAYING, State.PAUSED):
                            raise StreamInterrupted
                        self.position += len(pending) / (
                            AUDIO_SAMPLE_RATE * AUDIO_CHANNELS * AUDIO_SAMPLE_WIDTH
                        )
                    pending.clear()
        finally:
            elapsed = time.monotonic() - stream_started
            print(
                f"\nResumen streaming: paquetes enviados={packets_sent}, "
                f"ACK={acknowledgements}, NACK={nacks}, timeouts={timeouts}, "
                f"tiempo={elapsed:.2f} s",
                flush=True,
            )
            with self._condition:
                if self._process is process:
                    self._process = None
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            if process.stdout:
                process.stdout.close()
            if process.stderr:
                process.stderr.close()


def format_time(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


class TerminalUI:
    def __init__(self, player: AudioPlayer):
        self.player = player
        self._old_settings = None

    def run(self) -> None:
        fd = sys.stdin.fileno()
        interactive = sys.stdin.isatty()
        if interactive:
            self._old_settings = termios.tcgetattr(fd)
            tty.setcbreak(fd)
        try:
            while True:
                snapshot = self.player.snapshot()
                line = (f"\rPerfil: {snapshot.profile} | Rango: "
                        f"{snapshot.highpass}-{snapshot.lowpass} Hz | "
                        f"Canción: {snapshot.song} | Estado: {snapshot.state} | "
                        f"Volumen: {snapshot.volume}% | Progreso: "
                        f"{format_time(snapshot.position)} / {format_time(snapshot.duration)}")
                if snapshot.error:
                    line += f" | ERROR: {snapshot.error}"
                print(line[: max(20, shutil.get_terminal_size().columns - 1)].ljust(
                    max(20, shutil.get_terminal_size().columns - 1)), end="", flush=True)
                readable, _, _ = select.select([sys.stdin], [], [], 0.25)
                if not readable:
                    continue
                key = os.read(fd, 1).decode("utf-8", "ignore")
                if key == " ":
                    self.player.play_pause()
                elif key.lower() == "n":
                    self.player.next()
                elif key.lower() == "p":
                    self.player.previous()
                elif key in ("+", "="):
                    self.player.change_volume(VOLUME_STEP)
                elif key in ("-", "_"):
                    self.player.change_volume(-VOLUME_STEP)
                elif key.lower() == "f":
                    self.player.change_profile()
                elif key.lower() == "s":
                    self.player.stop()
                elif key.lower() == "l":
                    self._show_list()
                elif key.lower() == "g":
                    self._select_song(fd)
                elif key.isdigit() and key != "0":
                    try:
                        self.player.select(int(key))
                    except PlayerError as exc:
                        print(f"\n{exc}")
                elif key.lower() == "q":
                    print()
                    return
        finally:
            if self._old_settings is not None:
                termios.tcsetattr(fd, termios.TCSADRAIN, self._old_settings)

    def _show_list(self) -> None:
        print("\n\nLista de canciones:")
        for number, song in enumerate(self.player.playlist.songs, 1):
            marker = "▶" if number - 1 == self.player.playlist.index else " "
            print(f" {marker} {number:2d}. {song.name}")
        print("\nSeleccione 1-9 directamente, G para cualquier número, o use N/P.")

    def _select_song(self, fd: int) -> None:
        # input() necesita temporalmente el modo normal incluso a través de SSH.
        if self._old_settings is not None:
            termios.tcsetattr(fd, termios.TCSADRAIN, self._old_settings)
        try:
            value = input("\nNúmero de canción: ").strip()
            self.player.select(int(value))
        except (ValueError, PlayerError) as exc:
            print(f"Selección inválida: {exc}")
        finally:
            if self._old_settings is not None:
                tty.setcbreak(fd)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Reproductor ANDA USB-Serial")
    parser.add_argument("--port", help="Puerto ESP32, por ejemplo /dev/ttyUSB0")
    parser.add_argument("--songs-dir", help="Carpeta alternativa de canciones")
    parser.add_argument("--baudrate", type=int, default=BAUDRATE)
    parser.add_argument("--highpass", type=int, metavar="HZ", help="High-pass personalizado (mínimo 150 Hz)")
    parser.add_argument("--lowpass", type=int, metavar="HZ", help="Low-pass personalizado (máximo 12000 Hz)")
    parser.add_argument("--list", action="store_true", help="Listar canciones y salir (no abre serial)")
    parser.add_argument("--probe", action="store_true", help="Comprobar READY y salir (no envía audio)")
    parser.add_argument(
        "--test-tone",
        type=float,
        metavar="HZ",
        help="Enviar durante 3 s un tono PCM generado en Python (por ejemplo, 1000)",
    )
    parser.add_argument(
        "--test-speaker",
        action="store_true",
        help="Probar brevemente tonos entre 200 y 10000 Hz al 10 %%",
    )
    parser.add_argument(
        "--sweep",
        action="store_true",
        help="Hacer un barrido de prueba de 200 a 10000 Hz al 10 %%",
    )
    parser.add_argument(
        "--test-link",
        action="store_true",
        help="Enviar un único paquete PCM cero y mostrar la respuesta serial cruda",
    )
    parser.add_argument(
        "--test-payload-sizes",
        action="store_true",
        help="Probar una trama silenciosa de 256 bytes, sin reintentos",
    )
    args = parser.parse_args()
    if (args.highpass is None) != (args.lowpass is None):
        parser.error("--highpass y --lowpass deben utilizarse juntos")
    if args.highpass is not None:
        if args.highpass < 150:
            parser.error("--highpass debe ser >= 150 Hz")
        if args.lowpass > 12_000:
            parser.error("--lowpass debe ser <= 12000 Hz")
        if args.lowpass <= args.highpass:
            parser.error("--lowpass debe ser mayor que --highpass")
    return args


def require_commands() -> None:
    missing = [name for name in ("ffmpeg", "ffprobe") if shutil.which(name) is None]
    if missing:
        raise PlayerError("Faltan dependencias del sistema: " + ", ".join(missing))
    if serial is None:
        raise PlayerError("Falta pyserial. Instálelo con: python3 -m pip install pyserial")


def choose_port(explicit: str | None) -> str:
    if explicit:
        return explicit
    ports = discover_ports()
    if not ports:
        raise PlayerError("No se detectó ningún puerto /dev/ttyUSB* ni /dev/ttyACM*")
    if len(ports) > 1:
        details = ", ".join(f"{p.device} ({p.description})" for p in ports)
        print(f"Varios puertos detectados; se probará el mejor candidato: {details}")
    return ports[0].device


def main() -> int:
    args = parse_args()
    try:
        require_commands()
        program_dir = Path(__file__).resolve().parent
        songs_dir = find_songs_directory(program_dir, args.songs_dir)
        playlist = Playlist(songs_dir)
        print("ANDA Audio Player")
        print(f"Carpeta: {songs_dir}")
        print(f"Canciones: {len(playlist.songs)}")
        if args.list:
            for number, song in enumerate(playlist.songs, 1):
                print(f"{number:2d}. {song.name}")
            return 0
        port = choose_port(args.port)
        print(f"Puerto: {port}; esperando {READY.decode()}...")
        transport = ESP32AudioTransport(port, args.baudrate)
        transport.open()
        print("ESP32 lista.")
        if args.probe:
            transport.close()
            return 0
        if args.test_link:
            try:
                print_port_identity(port)
                print(f"Enlace: {port} a {args.baudrate} baud; timeout de lectura: 0.1 s")
                test_serial_link(transport)
            finally:
                transport.close()
            return 0
        if args.test_payload_sizes:
            try:
                print_port_identity(port)
                print(f"Enlace: {port} a {args.baudrate} baud; timeout por tamaño: {ACK_TIMEOUT:g} s")
                test_payload_sizes(transport)
            finally:
                transport.close()
            return 0
        if args.test_tone is not None:
            try:
                play_test_tone(transport, args.test_tone)
            finally:
                transport.close()
            return 0
        if args.test_speaker:
            try:
                play_speaker_test(transport)
            finally:
                transport.close()
            return 0
        if args.sweep:
            try:
                play_sweep(transport)
            finally:
                transport.close()
            return 0
        initial_profile = None
        if args.highpass is not None:
            initial_profile = FrequencyProfile("CUSTOM", args.highpass, args.lowpass)
        player = AudioPlayer(playlist, transport, initial_profile)
        print("Controles: Espacio play/pausa | N siguiente | P anterior | F cambiar perfil | +/- volumen")
        print("           S detener | L lista | 1-9/G seleccionar | Q salir")
        try:
            TerminalUI(player).run()
        finally:
            player.close()
        return 0
    except (PlayerError, subprocess.SubprocessError, ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    raise SystemExit(main())
