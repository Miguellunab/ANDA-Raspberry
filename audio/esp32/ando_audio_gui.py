#!/usr/bin/env python3

import os
import socket
import struct
import subprocess
import threading
import time
import shutil
import sys
from array import array
from pathlib import Path
from queue import Queue, Empty

import tkinter as tk
from tkinter import ttk, messagebox


# ==========================================================
#                    CONFIGURACION
# ==========================================================

BT_ADDRESS = os.environ.get("ANDA_BT_ADDRESS", "")
RFCOMM_CHANNEL = 1

MUSIC_DIR = Path(os.environ.get(
    "ANDA_MUSIC_DIR", str(Path(__file__).resolve().parents[2] / "Canciones" / "Canciones")
)).expanduser()

SAMPLE_RATE = 32000
CHANNELS = 1
SAMPLE_BYTES = 2

AUDIO_BLOCK_SIZE = 2048


# ==========================================================
#              PROTOCOLO RASPBERRY -> ESP32
# ==========================================================

MAGIC = b"\xA5\x5A"

FRAME_AUDIO = 0x01
FRAME_CLEAR = 0x02
FRAME_STOP = 0x03


def make_frame(frame_type, payload=b""):
    if len(payload) > 65535:
        raise ValueError("Payload demasiado grande")

    return (
        MAGIC
        + bytes([frame_type])
        + struct.pack("<H", len(payload))
        + payload
    )


# ==========================================================
#                    ESTADO COMPARTIDO
# ==========================================================

app_running = threading.Event()
app_running.set()

connected = threading.Event()

state_lock = threading.Lock()

songs = []

selected_song = None
song_revision = 0

volume = 0.80

current_socket = None

ui_events = Queue()


# ==========================================================
#                    CARGAR CANCIONES
# ==========================================================

def load_songs():
    global songs

    if not MUSIC_DIR.exists():
        raise RuntimeError(
            f"No existe la carpeta:\n{MUSIC_DIR}"
        )

    songs = sorted(
        [
            p for p in MUSIC_DIR.iterdir()
            if p.is_file()
            and p.suffix.lower() == ".mp3"
        ],
        key=lambda p: p.name.lower()
    )

    if not songs:
        raise RuntimeError(
            f"No hay archivos MP3 en:\n{MUSIC_DIR}"
        )


# ==========================================================
#                         FFMPEG
# ==========================================================

def start_decoder(song_path):
    command = [
        "ffmpeg",
        "-nostdin",
        "-loglevel", "error",

        # Repetir para siempre
        "-stream_loop", "-1",

        "-i", str(song_path),

        "-vn",

        "-ac", str(CHANNELS),
        "-ar", str(SAMPLE_RATE),

        "-acodec", "pcm_s16le",
        "-f", "s16le",

        "pipe:1",
    ]

    return subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    )


def stop_decoder(process):
    if process is None:
        return

    try:
        process.terminate()
        process.wait(timeout=0.5)

    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()

    finally:
        if process.stdout:
            process.stdout.close()


def read_audio_block(process):
    block = bytearray()

    while (
        len(block) < AUDIO_BLOCK_SIZE
        and app_running.is_set()
    ):
        data = process.stdout.read(
            AUDIO_BLOCK_SIZE - len(block)
        )

        if not data:
            break

        block.extend(data)

    if len(block) < AUDIO_BLOCK_SIZE:
        block.extend(
            bytes(
                AUDIO_BLOCK_SIZE - len(block)
            )
        )

    return bytes(block)


# ==========================================================
#                  VOLUMEN DIGITAL EN VIVO
# ==========================================================

def apply_volume(pcm_data, gain):
    if gain <= 0.0:
        return bytes(len(pcm_data))

    if abs(gain - 1.0) < 0.0001:
        return pcm_data

    samples = array("h")
    samples.frombytes(pcm_data)

    # pcm_s16le siempre es little-endian.
    if sys.byteorder != "little":
        samples.byteswap()

    for i in range(len(samples)):
        value = int(samples[i] * gain)

        if value > 32767:
            value = 32767
        elif value < -32768:
            value = -32768

        samples[i] = value

    if sys.byteorder != "little":
        samples.byteswap()

    return samples.tobytes()


# ==========================================================
#                   ESTADO DESDE LA GUI
# ==========================================================

def set_selected_song(song_path):
    global selected_song
    global song_revision

    with state_lock:
        selected_song = song_path
        song_revision += 1


def set_volume(value):
    global volume

    with state_lock:
        volume = max(
            0.0,
            min(1.0, float(value))
        )


# ==========================================================
#                   RECIBIR DESDE ESP32
# ==========================================================

def process_esp_message(message):
    if message.startswith("O,"):
        parts = message.split(",")

        if len(parts) != 4:
            return

        try:
            x = float(parts[1])
            y = float(parts[2])
            z = float(parts[3])
        except ValueError:
            return

        ui_events.put(
            ("orientation", (x, y, z))
        )

        return

    if message.startswith("S,"):
        parts = message.split(",")

        if len(parts) != 4:
            return

        try:
            buffer_bytes = int(parts[1])
            underruns = int(parts[2])
            dropped = int(parts[3])
        except ValueError:
            return

        ui_events.put(
            (
                "stats",
                (
                    buffer_bytes,
                    underruns,
                    dropped,
                ),
            )
        )

        return


def receiver_loop(sock, connection_lost):
    buffer = bytearray()

    try:
        while (
            app_running.is_set()
            and not connection_lost.is_set()
        ):
            data = sock.recv(1024)

            if not data:
                raise ConnectionError(
                    "ESP32 desconectado"
                )

            buffer.extend(data)

            while b"\n" in buffer:
                line, _, remaining = (
                    buffer.partition(b"\n")
                )

                buffer = bytearray(remaining)

                message = line.decode(
                    "utf-8",
                    errors="replace",
                ).strip()

                process_esp_message(message)

    except Exception as error:
        if app_running.is_set():
            ui_events.put(
                ("log", f"RX: {error}")
            )

    finally:
        connection_lost.set()


# ==========================================================
#                     ENVIAR AUDIO
# ==========================================================

def audio_sender(sock, connection_lost):
    decoder = None

    active_song = None
    active_revision = -1

    block_duration = (
        AUDIO_BLOCK_SIZE
        / (
            SAMPLE_RATE
            * CHANNELS
            * SAMPLE_BYTES
        )
    )

    next_send_time = time.monotonic()

    try:
        # Empezar explícitamente en silencio.
        sock.sendall(
            make_frame(FRAME_STOP)
        )

        while (
            app_running.is_set()
            and not connection_lost.is_set()
        ):
            with state_lock:
                requested_song = selected_song
                requested_revision = song_revision
                current_gain = volume

            # --------------------------------------------------
            # Cambio de cancion / stop
            # --------------------------------------------------

            if requested_revision != active_revision:
                active_revision = requested_revision

                stop_decoder(decoder)
                decoder = None

                active_song = requested_song

                # Limpiar audio viejo SIEMPRE al cambiar.
                if active_song is None:
                    sock.sendall(
                        make_frame(FRAME_STOP)
                    )

                    ui_events.put(
                        ("playing", "Silencio")
                    )

                    time.sleep(0.02)
                    continue

                # Vaciar buffer anterior antes de la nueva canción.
                sock.sendall(
                    make_frame(FRAME_CLEAR)
                )

                decoder = start_decoder(
                    active_song
                )

                ui_events.put(
                    (
                        "playing",
                        active_song.name,
                    )
                )

                # Reiniciar el reloj de streaming.
                next_send_time = (
                    time.monotonic()
                )

            # --------------------------------------------------
            # Nada seleccionado
            # --------------------------------------------------

            if active_song is None:
                time.sleep(0.05)
                continue

            # --------------------------------------------------
            # Recuperar decoder si murio
            # --------------------------------------------------

            if (
                decoder is None
                or decoder.poll() is not None
            ):
                stop_decoder(decoder)

                sock.sendall(
                    make_frame(FRAME_CLEAR)
                )

                decoder = start_decoder(
                    active_song
                )

                next_send_time = (
                    time.monotonic()
                )

            # --------------------------------------------------
            # Leer PCM
            # --------------------------------------------------

            pcm = read_audio_block(decoder)

            pcm = apply_volume(
                pcm,
                current_gain
            )

            # --------------------------------------------------
            # Enviar UN frame completo
            # --------------------------------------------------

            sock.sendall(
                make_frame(
                    FRAME_AUDIO,
                    pcm,
                )
            )

            # --------------------------------------------------
            # Pacing = tiempo real
            # --------------------------------------------------

            next_send_time += block_duration

            now = time.monotonic()
            delay = next_send_time - now

            if delay > 0:
                time.sleep(delay)

            elif delay < -0.20:
                # No intentar recuperar un atraso enviando
                # muchos bloques de golpe.
                next_send_time = time.monotonic()

    except Exception as error:
        if app_running.is_set():
            ui_events.put(
                ("log", f"TX: {error}")
            )

    finally:
        stop_decoder(decoder)
        connection_lost.set()


# ==========================================================
#                  CONEXION / RECONEXION
# ==========================================================

def connection_manager():
    global current_socket

    while app_running.is_set():
        sock = None

        try:
            ui_events.put(
                (
                    "status",
                    "Conectando...",
                )
            )

            sock = socket.socket(
                socket.AF_BLUETOOTH,
                socket.SOCK_STREAM,
                socket.BTPROTO_RFCOMM,
            )

            # Solo para connect().
            sock.settimeout(15.0)

            sock.connect(
                (
                    BT_ADDRESS,
                    RFCOMM_CHANNEL,
                )
            )

            # MUY IMPORTANTE:
            # Después de conectar dejamos el socket bloqueante.
            # sendall() puede aplicar backpressure en vez de
            # fallar por un timeout corto.
            sock.settimeout(None)

            with state_lock:
                current_socket = sock

            connected.set()

            ui_events.put(
                (
                    "status",
                    "Conectado",
                )
            )

            connection_lost = threading.Event()

            rx_thread = threading.Thread(
                target=receiver_loop,
                args=(sock, connection_lost),
                daemon=True,
            )

            tx_thread = threading.Thread(
                target=audio_sender,
                args=(sock, connection_lost),
                daemon=True,
            )

            rx_thread.start()
            tx_thread.start()

            while (
                app_running.is_set()
                and not connection_lost.is_set()
            ):
                time.sleep(0.1)

        except Exception as error:
            if app_running.is_set():
                ui_events.put(
                    (
                        "status",
                        "Desconectado",
                    )
                )

                ui_events.put(
                    (
                        "log",
                        f"Bluetooth: {error}",
                    )
                )

        finally:
            connected.clear()

            with state_lock:
                if current_socket is sock:
                    current_socket = None

            if sock is not None:
                try:
                    sock.shutdown(
                        socket.SHUT_RDWR
                    )
                except OSError:
                    pass

                try:
                    sock.close()
                except OSError:
                    pass

        if app_running.is_set():
            ui_events.put(
                (
                    "status",
                    "Reconectando...",
                )
            )

            time.sleep(2.0)


# ==========================================================
#                           GUI
# ==========================================================

class AndaAudioGUI:
    def __init__(self, root):
        self.root = root

        root.title(
            "ANDA - Audio Bluetooth + MPU6050"
        )

        root.geometry("850x560")
        root.minsize(760, 500)

        root.protocol(
            "WM_DELETE_WINDOW",
            self.close
        )

        self.status_var = tk.StringVar(
            value="Desconectado"
        )

        self.playing_var = tk.StringVar(
            value="Silencio"
        )

        self.x_var = tk.StringVar(
            value="+0.00°"
        )

        self.y_var = tk.StringVar(
            value="+0.00°"
        )

        self.z_var = tk.StringVar(
            value="+0.00°"
        )

        self.buffer_var = tk.StringVar(
            value="0 bytes"
        )

        self.underrun_var = tk.StringVar(
            value="0"
        )

        self.dropped_var = tk.StringVar(
            value="0"
        )

        self.log_var = tk.StringVar(
            value=""
        )

        self.volume_var = tk.DoubleVar(
            value=80.0
        )

        self.build_ui()

        self.root.after(
            50,
            self.process_ui_events
        )

    def build_ui(self):
        main = ttk.Frame(
            self.root,
            padding=16
        )

        main.pack(
            fill="both",
            expand=True
        )

        # --------------------------------------------------
        # Cabecera
        # --------------------------------------------------

        header = ttk.Frame(main)
        header.pack(
            fill="x",
            pady=(0, 14)
        )

        ttk.Label(
            header,
            text="ANDA",
            font=("TkDefaultFont", 18, "bold"),
        ).pack(side="left")

        ttk.Label(
            header,
            textvariable=self.status_var,
        ).pack(side="right")

        ttk.Label(
            header,
            text=(
                f"{BT_ADDRESS}  |  "
                f"RFCOMM {RFCOMM_CHANNEL}"
            ),
        ).pack(
            side="right",
            padx=(0, 20)
        )

        # --------------------------------------------------
        # Cuerpo
        # --------------------------------------------------

        body = ttk.Frame(main)
        body.pack(
            fill="both",
            expand=True
        )

        body.columnconfigure(
            0,
            weight=3
        )

        body.columnconfigure(
            1,
            weight=2
        )

        body.rowconfigure(
            0,
            weight=1
        )

        # --------------------------------------------------
        # Canciones
        # --------------------------------------------------

        music_frame = ttk.LabelFrame(
            body,
            text="Canciones",
            padding=10
        )

        music_frame.grid(
            row=0,
            column=0,
            sticky="nsew",
            padx=(0, 8)
        )

        music_frame.rowconfigure(
            0,
            weight=1
        )

        music_frame.columnconfigure(
            0,
            weight=1
        )

        self.song_list = tk.Listbox(
            music_frame,
            exportselection=False
        )

        self.song_list.grid(
            row=0,
            column=0,
            sticky="nsew"
        )

        scrollbar = ttk.Scrollbar(
            music_frame,
            orient="vertical",
            command=self.song_list.yview
        )

        scrollbar.grid(
            row=0,
            column=1,
            sticky="ns"
        )

        self.song_list.configure(
            yscrollcommand=scrollbar.set
        )

        for song in songs:
            self.song_list.insert(
                "end",
                song.name
            )

        self.song_list.bind(
            "<Double-Button-1>",
            lambda event: self.play_selected()
        )

        buttons = ttk.Frame(
            music_frame
        )

        buttons.grid(
            row=1,
            column=0,
            columnspan=2,
            sticky="ew",
            pady=(10, 0)
        )

        ttk.Button(
            buttons,
            text="Reproducir selección",
            command=self.play_selected,
        ).pack(
            side="left"
        )

        ttk.Button(
            buttons,
            text="Detener",
            command=self.stop_audio,
        ).pack(
            side="left",
            padx=8
        )

        ttk.Label(
            music_frame,
            text="Reproduciendo:",
        ).grid(
            row=2,
            column=0,
            sticky="w",
            pady=(12, 0)
        )

        ttk.Label(
            music_frame,
            textvariable=self.playing_var,
        ).grid(
            row=3,
            column=0,
            columnspan=2,
            sticky="w"
        )

        # --------------------------------------------------
        # Volumen
        # --------------------------------------------------

        ttk.Label(
            music_frame,
            text="Volumen",
        ).grid(
            row=4,
            column=0,
            sticky="w",
            pady=(16, 0)
        )

        self.volume_scale = ttk.Scale(
            music_frame,
            from_=0,
            to=100,
            variable=self.volume_var,
            command=self.on_volume_change,
        )

        self.volume_scale.grid(
            row=5,
            column=0,
            columnspan=2,
            sticky="ew"
        )

        self.volume_label = ttk.Label(
            music_frame,
            text="80 %"
        )

        self.volume_label.grid(
            row=6,
            column=0,
            sticky="w"
        )

        # --------------------------------------------------
        # MPU / diagnostico
        # --------------------------------------------------

        info_frame = ttk.LabelFrame(
            body,
            text="MPU6050 / Audio",
            padding=12
        )

        info_frame.grid(
            row=0,
            column=1,
            sticky="nsew",
            padx=(8, 0)
        )

        ttk.Label(
            info_frame,
            text="Orientación",
            font=("TkDefaultFont", 12, "bold"),
        ).pack(anchor="w")

        self.axis_row(
            info_frame,
            "X / Roll",
            self.x_var
        )

        self.axis_row(
            info_frame,
            "Y / Pitch",
            self.y_var
        )

        self.axis_row(
            info_frame,
            "Z / Yaw",
            self.z_var
        )

        ttk.Separator(
            info_frame
        ).pack(
            fill="x",
            pady=15
        )

        ttk.Label(
            info_frame,
            text="Diagnóstico de audio",
            font=("TkDefaultFont", 12, "bold"),
        ).pack(anchor="w")

        self.stat_row(
            info_frame,
            "Buffer",
            self.buffer_var
        )

        self.stat_row(
            info_frame,
            "Underruns",
            self.underrun_var
        )

        self.stat_row(
            info_frame,
            "Bytes descartados",
            self.dropped_var
        )

        ttk.Separator(
            info_frame
        ).pack(
            fill="x",
            pady=15
        )

        ttk.Label(
            info_frame,
            text="Estado",
        ).pack(anchor="w")

        ttk.Label(
            info_frame,
            textvariable=self.log_var,
            wraplength=280,
        ).pack(
            anchor="w",
            pady=(4, 0)
        )

    def axis_row(
        self,
        parent,
        label,
        variable
    ):
        frame = ttk.Frame(parent)

        frame.pack(
            fill="x",
            pady=7
        )

        ttk.Label(
            frame,
            text=label,
        ).pack(side="left")

        ttk.Label(
            frame,
            textvariable=variable,
            font=("TkDefaultFont", 14, "bold"),
        ).pack(side="right")

    def stat_row(
        self,
        parent,
        label,
        variable
    ):
        frame = ttk.Frame(parent)

        frame.pack(
            fill="x",
            pady=5
        )

        ttk.Label(
            frame,
            text=label,
        ).pack(side="left")

        ttk.Label(
            frame,
            textvariable=variable,
        ).pack(side="right")

    def play_selected(self):
        selection = (
            self.song_list.curselection()
        )

        if not selection:
            messagebox.showinfo(
                "ANDA",
                "Selecciona una canción."
            )
            return

        song = songs[
            selection[0]
        ]

        set_selected_song(song)

        self.playing_var.set(
            song.name
        )

    def stop_audio(self):
        set_selected_song(None)

        self.playing_var.set(
            "Silencio"
        )

    def on_volume_change(self, value):
        percent = float(value)

        self.volume_label.configure(
            text=f"{percent:.0f} %"
        )

        set_volume(
            percent / 100.0
        )

    def process_ui_events(self):
        try:
            while True:
                event_type, data = (
                    ui_events.get_nowait()
                )

                if event_type == "status":
                    self.status_var.set(
                        data
                    )

                elif event_type == "playing":
                    self.playing_var.set(
                        data
                    )

                elif event_type == "orientation":
                    x, y, z = data

                    self.x_var.set(
                        f"{x:+.2f}°"
                    )

                    self.y_var.set(
                        f"{y:+.2f}°"
                    )

                    self.z_var.set(
                        f"{z:+.2f}°"
                    )

                elif event_type == "stats":
                    (
                        buffer_bytes,
                        underruns,
                        dropped,
                    ) = data

                    self.buffer_var.set(
                        f"{buffer_bytes} bytes"
                    )

                    self.underrun_var.set(
                        str(underruns)
                    )

                    self.dropped_var.set(
                        str(dropped)
                    )

                elif event_type == "log":
                    self.log_var.set(
                        data
                    )

        except Empty:
            pass

        if app_running.is_set():
            self.root.after(
                50,
                self.process_ui_events
            )

    def close(self):
        app_running.clear()

        with state_lock:
            sock = current_socket

        if sock is not None:
            try:
                sock.shutdown(
                    socket.SHUT_RDWR
                )
            except OSError:
                pass

            try:
                sock.close()
            except OSError:
                pass

        self.root.destroy()


# ==========================================================
#                           MAIN
# ==========================================================

def main():
    if shutil.which("ffmpeg") is None:
        raise RuntimeError(
            "FFmpeg no está instalado. "
            "Instala con: sudo apt install ffmpeg"
        )

    load_songs()

    root = tk.Tk()

    app = AndaAudioGUI(root)

    bt_thread = threading.Thread(
        target=connection_manager,
        daemon=True
    )

    bt_thread.start()

    root.mainloop()


if __name__ == "__main__":
    try:
        main()

    except Exception as error:
        print(
            f"\nERROR: {error}\n"
        )
