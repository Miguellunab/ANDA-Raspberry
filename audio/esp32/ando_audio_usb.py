#!/usr/bin/env python3

import os
import sys
import glob
import time
import subprocess
import serial


# ==========================================================
# CONFIGURACION
# ==========================================================

SERIAL_PORT = "/dev/ttyUSB0"

BAUDRATE = 921600

SAMPLE_RATE = 32000
CHANNELS = 1
BITS = 16

CHUNK = 2048

BYTES_PER_SAMPLE = BITS // 8

AUDIO_BYTE_RATE = (
    SAMPLE_RATE *
    CHANNELS *
    BYTES_PER_SAMPLE
)

# 32000 * 1 * 2 = 64000 bytes/s


# ==========================================================
# MOSTRAR PUERTOS
# ==========================================================

def show_ports():

    ports = (
        glob.glob("/dev/ttyUSB*") +
        glob.glob("/dev/ttyACM*")
    )

    print("Puertos encontrados:")

    if not ports:
        print(
            "  No se encontraron "
            "/dev/ttyUSB* ni /dev/ttyACM*"
        )
        return

    for port in ports:
        print(" ", port)


# ==========================================================
# PEDIR VOLUMEN
# ==========================================================

def ask_volume():

    print()
    print("==========================================")
    print("              VOLUMEN")
    print("==========================================")
    print()
    print("0   = silencio")
    print("25  = recomendado para empezar")
    print("50  = mitad de amplitud")
    print("100 = nivel PCM original")
    print()

    while True:

        raw = input(
            "Volumen [0-100] "
            "(Enter = 25): "
        ).strip()

        if raw == "":
            return 25.0

        raw = raw.replace(",", ".")

        try:
            volume = float(raw)

        except ValueError:

            print(
                "Introduce un número "
                "entre 0 y 100."
            )

            continue

        if 0.0 <= volume <= 100.0:
            return volume

        print(
            "El volumen debe estar "
            "entre 0 y 100."
        )


# ==========================================================
# CONVERTIR MP3 -> PCM
# ==========================================================

def start_ffmpeg(filename, volume):

    # Ganancia digital.
    #
    # 25 % = amplitud x 0.25
    # 50 % = amplitud x 0.50
    # 100 % = amplitud original

    gain = volume / 100.0

    command = [

        "ffmpeg",

        "-hide_banner",
        "-loglevel", "error",

        "-i", filename,

        "-vn",

        # Volumen digital antes de convertir a PCM.
        "-af",
        f"volume={gain:.6f}",

        "-f", "s16le",
        "-acodec", "pcm_s16le",

        "-ar", str(SAMPLE_RATE),
        "-ac", str(CHANNELS),

        "-"
    ]

    return subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0
    )


# ==========================================================
# ESCRITURA SERIAL COMPLETA
# ==========================================================

def write_all(data):

    offset = 0

    while offset < len(data):

        written = ser.write(
            data[offset:]
        )

        if written is None:
            written = 0

        if written <= 0:
            raise RuntimeError(
                "No fue posible enviar "
                "datos por Serial."
            )

        offset += written


# ==========================================================
# REPRODUCIR
# ==========================================================

def play(filename, volume):

    print()
    print("==========================================")
    print("        ANDA - AUDIO USB DIRECTO")
    print("==========================================")
    print()

    print("Archivo:")
    print(" ", filename)

    print()

    print("Formato enviado:")
    print(
        f"  Sample rate : "
        f"{SAMPLE_RATE} Hz"
    )
    print(
        f"  Bits        : "
        f"{BITS}"
    )
    print(
        f"  Canales     : "
        f"{CHANNELS}"
    )
    print(
        "  Formato     : "
        "PCM signed little-endian"
    )

    print()
    print(
        f"Volumen digital: "
        f"{volume:.1f} %"
    )

    print()
    print(
        f"Velocidad PCM: "
        f"{AUDIO_BYTE_RATE} bytes/s"
    )

    print()
    print("Sin Bluetooth.")
    print()
    print("Iniciando FFmpeg...")

    ffmpeg = start_ffmpeg(
        filename,
        volume
    )

    total = 0

    # ------------------------------------------------------
    # RELOJ DE TRANSMISION
    # ------------------------------------------------------
    #
    # Este reloj es IMPORTANTISIMO.
    #
    # No enviamos el archivo tan rápido como permita
    # el puerto.
    #
    # Lo enviamos exactamente a la velocidad a la que
    # la ESP32 lo reproduce:
    #
    # 64000 bytes/s.
    #
    # ------------------------------------------------------

    start_time = time.monotonic()

    try:

        while True:

            data = ffmpeg.stdout.read(
                CHUNK
            )

            if not data:
                break

            # PCM 16-bit:
            # solamente muestras completas.

            if len(data) & 1:
                data = data[:-1]

            if not data:
                continue

            # ----------------------------------------------
            # ENVIAR
            # ----------------------------------------------

            write_all(data)

            total += len(data)

            # ----------------------------------------------
            # PACING
            # ----------------------------------------------
            #
            # Calculamos en qué instante debería terminar
            # de haberse enviado esta cantidad de audio.
            #
            # Ejemplo:
            #
            # 64000 bytes = 1 segundo
            #
            # ----------------------------------------------

            target_time = (
                start_time +
                (
                    total /
                    AUDIO_BYTE_RATE
                )
            )

            now = time.monotonic()

            delay = (
                target_time -
                now
            )

            if delay > 0:
                time.sleep(delay)

            seconds = (
                total /
                AUDIO_BYTE_RATE
            )

            print(
                f"\rReproducido: "
                f"{seconds:7.1f} s",
                end="",
                flush=True
            )

    except KeyboardInterrupt:

        print()
        print()
        print(
            "Reproduccion detenida."
        )

    finally:

        try:
            ffmpeg.terminate()
        except Exception:
            pass

        try:
            ffmpeg.wait(
                timeout=2
            )

        except subprocess.TimeoutExpired:

            ffmpeg.kill()

        try:
            ser.flush()
        except Exception:
            pass

    print()
    print("Fin.")


# ==========================================================
# MAIN
# ==========================================================

def main():

    global ser

    if len(sys.argv) < 2:

        print()
        print("Uso:")
        print()
        print(
            'python3 ando_audio_usb.py '
            '"cancion.mp3"'
        )
        print()

        show_ports()

        sys.exit(1)

    filename = sys.argv[1]

    if not os.path.isfile(filename):

        print()
        print("ERROR: no existe:")
        print(filename)

        sys.exit(1)

    # ------------------------------------------------------
    # VOLUMEN ANTES DE REPRODUCIR
    # ------------------------------------------------------

    volume = ask_volume()

    print()
    print(
        "Abriendo:",
        SERIAL_PORT
    )

    try:

        ser = serial.Serial(

            port=SERIAL_PORT,

            baudrate=BAUDRATE,

            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,

            timeout=1,
            write_timeout=2
        )

    except Exception as error:

        print()
        print(
            "ERROR abriendo "
            "el puerto:"
        )

        print(error)

        print()

        show_ports()

        sys.exit(1)

    try:

        # La apertura del puerto puede
        # reiniciar la ESP32.

        time.sleep(2)

        # Quitamos mensajes de arranque
        # que haya enviado la ESP32.

        ser.reset_input_buffer()

        play(
            filename,
            volume
        )

    finally:

        ser.close()


if __name__ == "__main__":
    main()
