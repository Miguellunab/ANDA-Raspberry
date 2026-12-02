"""Interfaz para procesar el tempo de PCM con Rubber Band en tiempo real."""

from ctypes import CDLL, POINTER, c_double, c_float, c_int, c_uint, c_void_p
from functools import cache

import numpy as np

from anda_player import PlayerError


FLOAT_POINTER = POINTER(c_float)
PLANAR_POINTER = POINTER(FLOAT_POINTER)
REAL_TIME = 0x00000001
SHORT_WINDOW = 0x00100000
CHANNELS_TOGETHER = 0x10000000
INPUT_BLOCK = 512


@cache
def rubberband():
    try:
        library = CDLL("librubberband.so.2")
    except OSError as exc:
        raise PlayerError("Falta la biblioteca de audio librubberband.so.2.") from exc
    signatures = {
        "new": (c_void_p, (c_uint, c_uint, c_int, c_double, c_double)),
        "delete": (None, (c_void_p,)),
        "set_time_ratio": (None, (c_void_p, c_double)),
        "set_max_process_size": (None, (c_void_p, c_uint)),
        "get_preferred_start_pad": (c_uint, (c_void_p,)),
        "get_start_delay": (c_uint, (c_void_p,)),
        "get_samples_required": (c_uint, (c_void_p,)),
        "process": (None, (c_void_p, PLANAR_POINTER, c_uint, c_int)),
        "available": (c_int, (c_void_p,)),
        "retrieve": (c_uint, (c_void_p, PLANAR_POINTER, c_uint)),
    }
    for name, (result, arguments) in signatures.items():
        function = getattr(library, f"rubberband_{name}")
        function.restype = result
        function.argtypes = arguments
    return library


class TimeStretch:
    def __init__(self, rate: int, channels: int, ratio: float):
        self.library = rubberband()
        self.channels = channels
        self.pointer_array = FLOAT_POINTER * channels
        self.ratio = ratio
        self.state = self.library.rubberband_new(
            rate, channels, REAL_TIME | SHORT_WINDOW | CHANNELS_TOGETHER, ratio, 1.0
        )
        if not self.state:
            raise PlayerError("No se pudo iniciar el ajuste de tempo.")
        self.library.rubberband_set_max_process_size(self.state, INPUT_BLOCK)
        self.discard = self.library.rubberband_get_start_delay(self.state)
        pad = self.library.rubberband_get_preferred_start_pad(self.state)
        silence = np.zeros((channels, INPUT_BLOCK), dtype=np.float32)
        while pad:
            frames = min(pad, INPUT_BLOCK)
            self._process(silence, frames)
            pad -= frames

    def _pointers(self, planar):
        return self.pointer_array(*(channel.ctypes.data_as(FLOAT_POINTER) for channel in planar))

    def _process(self, planar, frames):
        self.library.rubberband_process(self.state, self._pointers(planar), frames, 0)

    def pull(self, frames, ratio, feed):
        if ratio != self.ratio:
            self.library.rubberband_set_time_ratio(self.state, ratio)
            self.ratio = ratio
        while self.library.rubberband_available(self.state) < frames + self.discard:
            required = self.library.rubberband_get_samples_required(self.state)
            count = min(required or INPUT_BLOCK, INPUT_BLOCK)
            self._process(feed(count), count)
        size = frames + self.discard
        output = np.empty((self.channels, size), dtype=np.float32)
        received = self.library.rubberband_retrieve(self.state, self._pointers(output), size)
        if received != size:
            raise PlayerError("El procesador de tempo entregó un bloque incompleto.")
        audio = output[:, self.discard:]
        self.discard = 0
        return audio

    def close(self):
        self.library.rubberband_delete(self.state)
