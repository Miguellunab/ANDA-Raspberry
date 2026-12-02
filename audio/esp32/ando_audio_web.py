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

from flask import Flask, jsonify, request, render_template_string


# ==========================================================
#                    CONFIGURACION
# ==========================================================

BT_ADDRESS = os.environ.get("ANDA_BT_ADDRESS", "")
RFCOMM_CHANNEL = 1

MUSIC_DIR = Path(os.environ.get(
    "ANDA_MUSIC_DIR", str(Path(__file__).resolve().parents[2] / "Canciones" / "Canciones")
)).expanduser()

SAMPLE_RATE = 16000
CHANNELS = 2
SAMPLE_BYTES = 2
AUDIO_BLOCK_SIZE = 2048

WEB_HOST = "0.0.0.0"
WEB_PORT = 5000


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
#                       ESTADO GLOBAL
# ==========================================================

app_running = threading.Event()
app_running.set()

state_lock = threading.Lock()

songs = []
selected_song = None
song_revision = 0
volume = 0.40
current_socket = None

state = {
    "connection": "Desconectado",
    "playing": "Silencio",
    "x": 0.0,
    "y": 0.0,
    "z": 0.0,
    "buffer": 0,
    "underruns": 0,
    "dropped": 0,
    "last_error": "",
}


# ==========================================================
#                    ESTADO AUXILIAR
# ==========================================================

def set_state(**kwargs):
    with state_lock:
        state.update(kwargs)


def snapshot_state():
    with state_lock:
        data = dict(state)
        data["volume"] = round(volume * 100.0, 1)
        data["selected"] = (
            None if selected_song is None else selected_song.name
        )
        data["songs"] = [song.name for song in songs]

    data["bt_address"] = BT_ADDRESS
    data["rfcomm_channel"] = RFCOMM_CHANNEL
    return data


# ==========================================================
#                    CARGAR CANCIONES
# ==========================================================

def load_songs():
    global songs

    if not MUSIC_DIR.exists():
        raise RuntimeError(f"No existe la carpeta: {MUSIC_DIR}")

    songs = sorted(
        [
            p for p in MUSIC_DIR.iterdir()
            if p.is_file() and p.suffix.lower() == ".mp3"
        ],
        key=lambda p: p.name.lower(),
    )

    if not songs:
        raise RuntimeError(f"No hay archivos MP3 en: {MUSIC_DIR}")


# ==========================================================
#                         FFMPEG
# ==========================================================

def start_decoder(song_path):
    command = [
        "ffmpeg",
        "-nostdin",
        "-loglevel", "error",
        "-stream_loop", "-1",
        "-i", str(song_path),
        "-vn",
	"-af",
	"aresample=async=1"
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

    mono_bytes = process.stdout.read(
        AUDIO_BLOCK_SIZE // 2
    )

    if len(mono_bytes) < AUDIO_BLOCK_SIZE // 2:
        mono_bytes += bytes(
            AUDIO_BLOCK_SIZE // 2 -
            len(mono_bytes)
        )


    samples = array("h")
    samples.frombytes(mono_bytes)


    if sys.byteorder != "little":
        samples.byteswap()


    stereo = array("h")


    for sample in samples:
        stereo.append(sample) # izquierda
        stereo.append(sample) # derecha


    if sys.byteorder != "little":
        stereo.byteswap()


    return stereo.tobytes()

# ==========================================================
#                    VOLUMEN DIGITAL
# ==========================================================

def apply_volume(pcm_data, gain):
    if gain <= 0.0:
        return bytes(len(pcm_data))

    if abs(gain - 1.0) < 0.0001:
        return pcm_data

    samples = array("h")
    samples.frombytes(pcm_data)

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
#                    CONTROL DE AUDIO
# ==========================================================

def select_song(song_name):
    global selected_song, song_revision

    found = next((song for song in songs if song.name == song_name), None)
    if found is None:
        return False

    with state_lock:
        selected_song = found
        song_revision += 1
        state["playing"] = found.name

    return True


def stop_audio():
    global selected_song, song_revision

    with state_lock:
        selected_song = None
        song_revision += 1
        state["playing"] = "Silencio"


def change_volume(percent):
    global volume

    percent = max(0.0, min(100.0, float(percent)))

    with state_lock:
        volume = percent / 100.0


# ==========================================================
#                 MENSAJES DESDE ESP32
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

        set_state(x=x, y=y, z=z)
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

        set_state(
            buffer=buffer_bytes,
            underruns=underruns,
            dropped=dropped,
        )


# ==========================================================
#                    RECEPCION BLUETOOTH
# ==========================================================

def receiver_loop(sock, connection_lost):
    buffer = bytearray()

    try:
        while app_running.is_set() and not connection_lost.is_set():
            data = sock.recv(1024)
            if not data:
                raise ConnectionError("ESP32 desconectado")

            buffer.extend(data)

            while b"\n" in buffer:
                line, _, remaining = buffer.partition(b"\n")
                buffer = bytearray(remaining)

                message = line.decode(
                    "utf-8",
                    errors="replace",
                ).strip()

                process_esp_message(message)

    except Exception as error:
        if app_running.is_set():
            set_state(last_error=f"RX: {error}")
    finally:
        connection_lost.set()


# ==========================================================
#                      ENVIO DE AUDIO
# ==========================================================

def audio_sender(sock, connection_lost):
    decoder = None
    active_song = None
    active_revision = -1

    block_duration = (
        AUDIO_BLOCK_SIZE
        / (SAMPLE_RATE * CHANNELS * SAMPLE_BYTES)
    )

    next_send_time = time.monotonic()

    try:
        sock.sendall(make_frame(FRAME_STOP))

        while app_running.is_set() and not connection_lost.is_set():
            with state_lock:
                requested_song = selected_song
                requested_revision = song_revision
                current_gain = volume

            if requested_revision != active_revision:
                active_revision = requested_revision
                stop_decoder(decoder)
                decoder = None
                active_song = requested_song

                if active_song is None:
                    sock.sendall(make_frame(FRAME_STOP))
                    set_state(playing="Silencio")
                    time.sleep(0.02)
                    continue

                sock.sendall(make_frame(FRAME_CLEAR))
                decoder = start_decoder(active_song)
                set_state(playing=active_song.name)
                next_send_time = time.monotonic()

            if active_song is None:
                time.sleep(0.05)
                continue

            if decoder is None or decoder.poll() is not None:
                stop_decoder(decoder)
                sock.sendall(make_frame(FRAME_CLEAR))
                decoder = start_decoder(active_song)
                next_send_time = time.monotonic()

            pcm = read_audio_block(decoder)
            pcm = apply_volume(pcm, current_gain)

            sock.sendall(make_frame(FRAME_AUDIO, pcm))

            next_send_time += block_duration
            now = time.monotonic()
            delay = next_send_time - now

            if delay > 0:
                time.sleep(delay)
            elif delay < -0.20:
                next_send_time = time.monotonic()

    except Exception as error:
        if app_running.is_set():
            set_state(last_error=f"TX: {error}")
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
            set_state(connection="Conectando...", last_error="")

            sock = socket.socket(
                socket.AF_BLUETOOTH,
                socket.SOCK_STREAM,
                socket.BTPROTO_RFCOMM,
            )

            sock.settimeout(15.0)
            sock.connect((BT_ADDRESS, RFCOMM_CHANNEL))
            sock.settimeout(None)

            with state_lock:
                current_socket = sock

            set_state(connection="Conectado", last_error="")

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

            while app_running.is_set() and not connection_lost.is_set():
                time.sleep(0.1)

        except Exception as error:
            if app_running.is_set():
                set_state(
                    connection="Desconectado",
                    last_error=f"Bluetooth: {error}",
                )

        finally:
            with state_lock:
                if current_socket is sock:
                    current_socket = None

            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

                try:
                    sock.close()
                except OSError:
                    pass

        if app_running.is_set():
            set_state(connection="Reconectando...")
            time.sleep(2.0)


# ==========================================================
#                         WEB APP
# ==========================================================

app = Flask(__name__)

HTML = r'''<!doctype html>
<html lang="es">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>ANDA Control</title>
    <style>
        :root { color-scheme: dark; font-family: Inter, system-ui, sans-serif; }
        * { box-sizing: border-box; }
        body { margin: 0; background: #101114; color: #f2f3f5; }
        .page { width: min(1100px, calc(100% - 28px)); margin: 0 auto; padding: 24px 0 40px; }
        header { display: flex; gap: 16px; justify-content: space-between; align-items: center; margin-bottom: 22px; }
        h1 { margin: 0; font-size: 28px; }
        .subtitle { opacity: .65; font-size: 14px; margin-top: 4px; }
        .status { border: 1px solid #353840; padding: 9px 13px; border-radius: 999px; font-size: 14px; }
        .grid { display: grid; grid-template-columns: 1.35fr 1fr; gap: 16px; }
        .card { background: #191b20; border: 1px solid #2c2f36; border-radius: 16px; padding: 18px; }
        .card h2 { margin: 0 0 16px; font-size: 18px; }
        select { width: 100%; padding: 12px; background: #111318; color: #fff; border: 1px solid #373b44; border-radius: 10px; font-size: 15px; }
        .buttons { display: flex; gap: 10px; margin-top: 12px; }
        button { border: 0; border-radius: 10px; padding: 11px 18px; font-weight: 700; cursor: pointer; }
        button.primary { background: #fff; color: #111; }
        button.secondary { background: #30333b; color: #fff; }
        .volume-row { display: grid; grid-template-columns: 1fr 65px; align-items: center; gap: 12px; margin-top: 22px; }
        input[type="range"] { width: 100%; }
        .playing { margin-top: 20px; padding: 13px; background: #111318; border-radius: 10px; }
        .playing small { display: block; opacity: .6; margin-bottom: 4px; }
        .axes { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; }
        .axis { background: #111318; padding: 14px 8px; border-radius: 12px; text-align: center; }
        .axis .name { opacity: .6; font-size: 13px; }
        .axis .value { margin-top: 6px; font-size: 25px; font-weight: 800; }
        .stats { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; margin-top: 16px; }
        .stat { background: #111318; padding: 12px; border-radius: 10px; }
        .stat .name { opacity: .6; font-size: 12px; }
        .stat .value { font-size: 17px; font-weight: 700; margin-top: 4px; }
        .error { margin-top: 16px; padding: 11px; border-radius: 10px; background: #2a1717; display: none; overflow-wrap: anywhere; }
        @media (max-width: 760px) {
            .grid { grid-template-columns: 1fr; }
            header { align-items: flex-start; flex-direction: column; }
            .axes, .stats { grid-template-columns: 1fr; }
        }
    </style>
</head>
<body>
<div class="page">
    <header>
        <div>
            <h1>ANDA Control</h1>
            <div class="subtitle">
                ESP32 <span id="bt-address">--</span> · RFCOMM <span id="rfcomm">--</span>
            </div>
        </div>
        <div class="status" id="connection">Cargando...</div>
    </header>

    <div class="grid">
        <section class="card">
            <h2>Audio</h2>
            <select id="song-select">
                <option value="">Cargando canciones...</option>
            </select>

            <div class="buttons">
                <button class="primary" onclick="playSong()">Reproducir</button>
                <button class="secondary" onclick="stopSong()">Detener</button>
            </div>

            <div class="volume-row">
                <input id="volume" type="range" min="0" max="100" value="80" oninput="volumeInput()">
                <strong id="volume-value">80 %</strong>
            </div>

            <div class="playing">
                <small>Reproduciendo</small>
                <strong id="playing">Silencio</strong>
            </div>

            <div class="error" id="error"></div>
        </section>

        <section class="card">
            <h2>MPU6050</h2>
            <div class="axes">
                <div class="axis"><div class="name">X · Roll</div><div class="value" id="x">+0.00°</div></div>
                <div class="axis"><div class="name">Y · Pitch</div><div class="value" id="y">+0.00°</div></div>
                <div class="axis"><div class="name">Z · Yaw</div><div class="value" id="z">+0.00°</div></div>
            </div>

            <h2 style="margin-top:22px;">Diagnóstico de audio</h2>
            <div class="stats">
                <div class="stat"><div class="name">Buffer</div><div class="value" id="buffer">0 B</div></div>
                <div class="stat"><div class="name">Underruns</div><div class="value" id="underruns">0</div></div>
                <div class="stat"><div class="name">Descartados</div><div class="value" id="dropped">0</div></div>
            </div>
        </section>
    </div>
</div>

<script>
let songsLoaded = false;
let volumeTimer = null;

function fmtAngle(value) {
    const n = Number(value);
    return (n >= 0 ? "+" : "") + n.toFixed(2) + "°";
}

async function refreshStatus() {
    try {
        const response = await fetch("/api/status", {cache: "no-store"});
        const data = await response.json();

        document.getElementById("connection").textContent = data.connection;
        document.getElementById("playing").textContent = data.playing;
        document.getElementById("bt-address").textContent = data.bt_address;
        document.getElementById("rfcomm").textContent = data.rfcomm_channel;
        document.getElementById("x").textContent = fmtAngle(data.x);
        document.getElementById("y").textContent = fmtAngle(data.y);
        document.getElementById("z").textContent = fmtAngle(data.z);
        document.getElementById("buffer").textContent = data.buffer + " B";
        document.getElementById("underruns").textContent = data.underruns;
        document.getElementById("dropped").textContent = data.dropped;

        const errorBox = document.getElementById("error");
        if (data.last_error) {
            errorBox.style.display = "block";
            errorBox.textContent = data.last_error;
        } else {
            errorBox.style.display = "none";
            errorBox.textContent = "";
        }

        if (!songsLoaded) {
            const select = document.getElementById("song-select");
            select.innerHTML = "";

            for (const song of data.songs) {
                const option = document.createElement("option");
                option.value = song;
                option.textContent = song;
                select.appendChild(option);
            }

            songsLoaded = true;
        }

        const volumeControl = document.getElementById("volume");
        if (document.activeElement !== volumeControl) {
            volumeControl.value = data.volume;
            document.getElementById("volume-value").textContent = Math.round(data.volume) + " %";
        }
    } catch (error) {
        document.getElementById("connection").textContent = "Web sin conexión";
    }
}

async function playSong() {
    const song = document.getElementById("song-select").value;
    if (!song) return;

    await fetch("/api/play", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({song: song})
    });

    refreshStatus();
}

async function stopSong() {
    await fetch("/api/stop", {method: "POST"});
    refreshStatus();
}

function volumeInput() {
    const value = document.getElementById("volume").value;
    document.getElementById("volume-value").textContent = value + " %";

    if (volumeTimer) clearTimeout(volumeTimer);
    volumeTimer = setTimeout(setVolume, 120);
}

async function setVolume() {
    const value = Number(document.getElementById("volume").value);

    await fetch("/api/volume", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({volume: value})
    });
}

refreshStatus();
setInterval(refreshStatus, 300);
</script>
</body>
</html>
'''


@app.get("/")
def index():
    return render_template_string(HTML)


@app.get("/api/status")
def api_status():
    return jsonify(snapshot_state())


@app.post("/api/play")
def api_play():
    data = request.get_json(silent=True) or {}
    song_name = data.get("song", "")

    if not select_song(song_name):
        return jsonify({
            "ok": False,
            "error": "Canción no encontrada",
        }), 404

    return jsonify({
        "ok": True,
        "song": song_name,
    })


@app.post("/api/stop")
def api_stop():
    stop_audio()
    return jsonify({"ok": True})


@app.post("/api/volume")
def api_volume():
    data = request.get_json(silent=True) or {}

    try:
        percent = float(data.get("volume", 80))
    except (TypeError, ValueError):
        return jsonify({
            "ok": False,
            "error": "Volumen inválido",
        }), 400

    change_volume(percent)

    return jsonify({
        "ok": True,
        "volume": percent,
    })


# ==========================================================
#                           MAIN
# ==========================================================

def main():
    if shutil.which("ffmpeg") is None:
        raise RuntimeError(
            "FFmpeg no está instalado. Usa: sudo apt install ffmpeg"
        )

    load_songs()

    bt_thread = threading.Thread(
        target=connection_manager,
        daemon=True,
    )
    bt_thread.start()

    print()
    print("========================================")
    print("          ANDA CONTROL WEB")
    print("========================================")
    print(f"ESP32: {BT_ADDRESS}")
    print(f"RFCOMM: {RFCOMM_CHANNEL}")
    print(f"Carpeta: {MUSIC_DIR}")
    print()
    print(f"Servidor local: http://0.0.0.0:{WEB_PORT}")
    print(f"Desde otro equipo: http://IP_RASPBERRY:{WEB_PORT}")
    print("========================================")
    print()

    try:
        app.run(
            host=WEB_HOST,
            port=WEB_PORT,
            debug=False,
            threaded=True,
            use_reloader=False,
        )
    finally:
        app_running.clear()

        with state_lock:
            sock = current_socket

        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

            try:
                sock.close()
            except OSError:
                pass


if __name__ == "__main__":
    main()
