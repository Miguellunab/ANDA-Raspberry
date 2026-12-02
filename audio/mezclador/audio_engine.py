"""Reproducción de ANDA con cambios de tempo y ganancia durante el streaming."""

import os
import select
import subprocess
import threading
from contextlib import ExitStack

from anda_player import (
    AUDIO_CHANNELS,
    AUDIO_SAMPLE_RATE,
    MAX_SAFE_GAIN,
    ESP32AudioTransport,
    PlayerError,
    choose_port,
)


class ESP32Output:
    """Mantiene abierto el puerto al detener o cambiar una canción."""

    def __init__(self, port: str | None):
        self.port = port
        self.transport: ESP32AudioTransport | None = None

    def connect(self) -> ESP32AudioTransport:
        if self.transport is None:
            transport = ESP32AudioTransport(choose_port(self.port))
            try:
                transport.open()
            except (OSError, PlayerError):
                transport.close()
                raise
            self.transport = transport
        return self.transport

    def close(self) -> None:
        if self.transport is not None:
            self.transport.close()
            self.transport = None


def stop_process(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


class AudioSession(threading.Thread):
    def __init__(self, usb: ESP32Output | None):
        super().__init__(name="anda-audio-app", daemon=True)
        self.usb = usb
        self.rate = AUDIO_SAMPLE_RATE if usb is not None else 48_000
        self.channels = AUDIO_CHANNELS if usb is not None else 2
        self.gain_limit = MAX_SAFE_GAIN if usb is not None else 1.0
        self.stopping = threading.Event()
        self.paused = threading.Event()
        self.ready = False
        self.error: str | None = None

    def run(self) -> None:
        try:
            self._play()
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            if self.usb is not None:
                self.usb.close()
            if not self.stopping.is_set():
                self.error = str(exc)

    def _open_output(self, cleanup: ExitStack):
        if self.usb is not None:
            return self.usb.connect(), None
        pipewire = cleanup.enter_context(subprocess.Popen(
            ["pw-play", "--raw", "--rate", str(self.rate), "--channels", str(self.channels),
             "--format", "s16", "--latency", "25ms", "--media-role", "Music", "-"],
            stdin=subprocess.PIPE, bufsize=0, pipesize=4096,
        ))
        cleanup.callback(stop_process, pipewire)
        os.set_blocking(pipewire.stdin.fileno(), False)
        return None, pipewire

    def _write_pipewire(self, process: subprocess.Popen, buffer: bytes | bytearray) -> bool:
        writer = process.stdin.fileno()
        remaining = memoryview(buffer)
        while remaining and not self.stopping.is_set():
            if self.paused.is_set():
                self.stopping.wait(0.025)
                continue
            if select.select([], [writer], [], 0.025)[1]:
                try:
                    written = os.write(writer, remaining)
                except BlockingIOError:
                    continue
                except BrokenPipeError as exc:
                    raise PlayerError("Se perdió la salida de audio de PipeWire.") from exc
                remaining = remaining[written:]
        return not remaining
