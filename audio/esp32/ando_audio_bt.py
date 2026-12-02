#!/usr/bin/env python3

import os
import socket
import subprocess
import threading
import time
import sys
import shutil

from pathlib import Path


# ==========================================================
#                    CONFIGURACION
# ==========================================================

DEVICE_NAME = "ESP32_ANDA_AUDIO"


# Carpeta donde estan los archivos MP3

MUSIC_DIR = Path(os.environ.get(
    "ANDA_MUSIC_DIR", str(Path(__file__).resolve().parents[2] / "Canciones" / "Canciones")
)).expanduser()


# Formato de audio

SAMPLE_RATE = 32000

CHANNELS = 1

SAMPLE_BYTES = 2


# Cada bloque contiene 10 ms de audio

AUDIO_BLOCK_SIZE = 2048


# Volumen inicial del audio
#
# 0.20 = 20 %
# 0.50 = 50 %
# 1.00 = 100 %

VOLUME = 0.80


# ==========================================================
#                    ESTADO GLOBAL
# ==========================================================

running = threading.Event()

running.set()


# Canciones disponibles

songs = []


# 0 significa silencio

selected_song = 0


# Proteccion para el cambio de cancion

song_lock = threading.Lock()


# ==========================================================
#                    BUSCAR CANCIONES
# ==========================================================

def load_songs():

    global songs

    if not MUSIC_DIR.exists():

        print(
            "\nERROR: No existe la carpeta de canciones:"
        )

        print(MUSIC_DIR)

        return False


    songs = sorted(

        [

            file

            for file in MUSIC_DIR.iterdir()

            if (
                file.is_file()
                and file.suffix.lower() == ".mp3"
            )

        ],

        key=lambda file: file.name.lower()

    )


    if not songs:

        print("\nNo se encontraron archivos MP3.")

        return False


    print("\n================================")

    print("       CANCIONES DISPONIBLES")

    print("================================")


    for index, song in enumerate(songs, start=1):

        print(
            f"{index} - {song.name}"
        )


    print()

    print("0 - Detener audio")

    print("q - Salir del programa")


    return True


# ==========================================================
#                    MOSTRAR MENU
# ==========================================================

def show_menu():

    print()

    print("================================")

    print("         CONTROL DE AUDIO")

    print("================================")


    for index, song in enumerate(songs, start=1):

        print(
            f"{index} - {song.name}"
        )


    print()

    print("0 - Silencio")

    print("q - Salir")

    print()


# ==========================================================
#                    SELECCIONAR CANCION
# ==========================================================

def music_menu():

    global selected_song


    while running.is_set():

        try:

            show_menu()


            option = input(
                "Selecciona una cancion: "
            ).strip()


            if option.lower() == "q":

                print("\nCerrando reproductor...")

                running.clear()

                break


            if not option.isdigit():

                print("\nOpcion no valida.")

                continue


            index = int(option)


            if index < 0 or index > len(songs):

                print("\nLa cancion no existe.")

                continue


            with song_lock:

                selected_song = index


            if index == 0:

                print("\nAudio detenido.")

            else:

                print()

                print(
                    "Reproduciendo:",
                    songs[index - 1].name
                )


        except EOFError:

            running.clear()

            break


        except Exception as error:

            print(
                "\nError en el menu:",
                error
            )


# ==========================================================
#                    INICIAR FFmpeg
# ==========================================================

def start_decoder(song_path):

    print()

    print(
        "[AUDIO] Abriendo:",
        song_path.name
    )


    command = [

        "ffmpeg",

        "-nostdin",

        "-loglevel",
        "error",


        # Repetir indefinidamente el archivo

        "-stream_loop",
        "-1",


        # Archivo de entrada

        "-i",
        str(song_path),


        # Ignorar video

        "-vn",


        # Volumen

        "-af",
        f"volume={VOLUME}",


        # Audio mono

        "-ac",
        str(CHANNELS),


        # Frecuencia de muestreo

        "-ar",
        str(SAMPLE_RATE),


        # Formato PCM de 16 bits

        "-acodec",
        "pcm_s16le",


        # Salida de audio sin encabezado

        "-f",
        "s16le",


        # Enviar audio por stdout

        "pipe:1"

    ]


    process = subprocess.Popen(

        command,

        stdout=subprocess.PIPE,

        stderr=subprocess.DEVNULL,

        bufsize=0

    )


    return process


# ==========================================================
#                    DETENER FFmpeg
# ==========================================================

def stop_decoder(process):

    if process is None:

        return


    try:

        process.terminate()

        process.wait(timeout=1.0)


    except subprocess.TimeoutExpired:

        process.kill()

        process.wait()


    finally:

        if process.stdout:

            process.stdout.close()


# ==========================================================
#                    LEER BLOQUE DE AUDIO
# ==========================================================

def read_audio_block(process):

    if process is None:

        return bytes(AUDIO_BLOCK_SIZE)


    block = bytearray()


    while len(block) < AUDIO_BLOCK_SIZE:

        data = process.stdout.read(

            AUDIO_BLOCK_SIZE - len(block)

        )


        if not data:

            break


        block.extend(data)


    # Completar con silencio si faltaron muestras

    if len(block) < AUDIO_BLOCK_SIZE:

        block.extend(

            bytes(
                AUDIO_BLOCK_SIZE - len(block)
            )

        )


    return bytes(block)


# ==========================================================
#                    PROCESAR DATOS RECIBIDOS
# ==========================================================

def process_message(message):

    # ======================================================
    #                    DATOS DEL MPU6050
    # ======================================================

    if message.startswith("O,"):

        parts = message.split(",")

        if len(parts) != 4:
            return

        try:

            x = float(parts[1])
            y = float(parts[2])
            z = float(parts[3])

            print(
                f"\nMPU6050 | "
                f"X: {x:+7.2f}° | "
                f"Y: {y:+7.2f}° | "
                f"Z: {z:+7.2f}°",
                flush=True
            )

        except ValueError:
            pass

        return


    # ======================================================
    #                    OTROS MENSAJES
    # ======================================================

    if message:

        print(
            "\n[ESP32]",
            message
        )
# ==========================================================
#                    RECIBIR BLUETOOTH
# ==========================================================

def bluetooth_receiver(sock):

    buffer = bytearray()


    try:

        while running.is_set():

            try:

                data = sock.recv(1024)


            except socket.timeout:

                continue


            if not data:

                print(
                    "\n[BLUETOOTH] ESP32 desconectado."
                )

                running.clear()

                break


            # La informacion de control y el MPU
            # llegan como mensajes terminados en \n

            buffer.extend(data)


            while b"\n" in buffer:

                line, _, remaining = buffer.partition(
                    b"\n"
                )


                buffer = bytearray(remaining)


                message = line.decode(
                    "utf-8",
                    errors="replace"
                ).strip()


                process_message(message)


    except OSError as error:

        if running.is_set():

            print(
                "\n[BLUETOOTH] Error:",
                error
            )


    finally:

        running.clear()


# ==========================================================
#                    TRANSMITIR AUDIO
# ==========================================================
def audio_sender(sock):

    global selected_song

    current_song = -1
    decoder = None

    # Duracion real de cada bloque PCM.
    #
    # 2048 bytes
    # 32000 muestras/s
    # 2 bytes/muestra
    #
    # = 0.032 segundos

    block_duration = (
        AUDIO_BLOCK_SIZE
        / (SAMPLE_RATE * CHANNELS * SAMPLE_BYTES)
    )


    print()
    print("[AUDIO] Streaming continuo iniciado.")
    print(
        f"[AUDIO] {SAMPLE_RATE} Hz / "
        f"16 bits / mono"
    )

    print(
        f"[AUDIO] Bloque: "
        f"{AUDIO_BLOCK_SIZE} bytes "
        f"({block_duration * 1000:.1f} ms)"
    )


    # Reloj para mantener velocidad real.

    next_send_time = time.monotonic()


    try:

        while running.is_set():

            # --------------------------------------------------
            # Consultar cancion seleccionada
            # --------------------------------------------------

            with song_lock:

                requested_song = selected_song


            # --------------------------------------------------
            # Cambio de cancion
            # --------------------------------------------------

            if requested_song != current_song:

                stop_decoder(decoder)

                decoder = None

                current_song = requested_song


                if current_song > 0:

                    song_path = songs[
                        current_song - 1
                    ]

                    decoder = start_decoder(
                        song_path
                    )


                    print(
                        "[AUDIO] Reproduciendo:",
                        song_path.name
                    )


                else:

                    print(
                        "[AUDIO] Silencio"
                    )


            # --------------------------------------------------
            # Crear bloque de audio
            # --------------------------------------------------

            if current_song == 0:

                # Silencio PCM

                audio_block = bytes(
                    AUDIO_BLOCK_SIZE
                )

            else:

                audio_block = read_audio_block(
                    decoder
                )


                # Si FFmpeg murio inesperadamente

                if (
                    decoder is None
                    or decoder.poll()
                    is not None
                ):

                    print(
                        "[AUDIO] Reiniciando decoder..."
                    )


                    stop_decoder(
                        decoder
                    )


                    song_path = songs[
                        current_song - 1
                    ]


                    decoder = start_decoder(
                        song_path
                    )


                    audio_block = (
                        read_audio_block(
                            decoder
                        )
                    )


            # --------------------------------------------------
            # Enviar bloque completo
            # --------------------------------------------------

            sock.sendall(
                audio_block
            )


            # --------------------------------------------------
            # Mantener velocidad REAL del audio
            # --------------------------------------------------

            next_send_time += (
                block_duration
            )


            now = time.monotonic()


            delay = (
                next_send_time - now
            )


            if delay > 0:

                time.sleep(delay)


            # Si el sistema se atraso demasiado,
            # NO intentar mandar todo de golpe.

            elif delay < -0.25:

                next_send_time = (
                    time.monotonic()
                )


    except OSError as error:

        print(
            "\n[AUDIO] Error Bluetooth:",
            error
        )


    except Exception as error:

        print(
            "\n[AUDIO] Error:",
            error
        )


    finally:

        stop_decoder(
            decoder
        )

        running.clear()
# ==========================================================
#                    CONECTAR BLUETOOTH CLASICO
# ==========================================================

def connect_bluetooth(address, channel):

    print()

    print("================================")

    print("       CONEXION BLUETOOTH")

    print("================================")


    print(
        "Direccion:",
        address
    )

    print(
        "Canal RFCOMM:",
        channel
    )


    sock = socket.socket(

        socket.AF_BLUETOOTH,

        socket.SOCK_STREAM,

        socket.BTPROTO_RFCOMM

    )


    try:

        print("\nConectando con ESP32...")

        sock.settimeout(20.0)


        sock.connect(

            (
                address,
                channel
            )

        )


        print()

        print("================================")

        print("          ESP32 CONECTADO")

        print("================================")


        # Timeout para la recepcion.

        sock.settimeout(1.0)


        return sock


    except Exception:

        sock.close()

        raise


# ==========================================================
#                    PROGRAMA PRINCIPAL
# ==========================================================

def main():

    if len(sys.argv) < 2:

        print()

        print("Uso:")

        print(
            "python3 anda_audio_bt.py "
            "DIRECCION_BLUETOOTH [CANAL]"
        )

        print()

        print(
            "Ejemplo: python3 anda_audio_bt.py "
            "AA:BB:CC:DD:EE:FF 1"
        )

        return


    address = sys.argv[1]


    # El canal predeterminado sera 1.
    # Debe coincidir con el canal publicado por el ESP32.

    channel = 1


    if len(sys.argv) >= 3:

        channel = int(
            sys.argv[2]
        )


    # Verificar FFmpeg

    if shutil.which("ffmpeg") is None:

        print(
            "\nERROR: FFmpeg no esta instalado."
        )

        return


    # Cargar canciones

    if not load_songs():

        return


    sock = None


    try:

        # Establecer conexion Bluetooth

        sock = connect_bluetooth(

            address,
            channel

        )


        # ==================================================
        #                    RECEPCION
        # ==================================================

        receiver_thread = threading.Thread(

            target=bluetooth_receiver,

            args=(sock,),

            daemon=True

        )


        receiver_thread.start()


        # ==================================================
        #                    MENU DE CANCIONES
        # ==================================================

        menu_thread = threading.Thread(

            target=music_menu,

            daemon=True

        )


        menu_thread.start()


        # ==================================================
        #                    ENVIO DE AUDIO
        # ==================================================

        audio_sender(sock)


    except KeyboardInterrupt:

        print(
            "\nPrograma detenido por el usuario."
        )


    except Exception as error:

        print(
            "\nERROR:",
            error
        )


    finally:

        running.clear()


        if sock is not None:

            try:

                sock.shutdown(
                    socket.SHUT_RDWR
                )

            except OSError:

                pass


            sock.close()


        print(
            "\nConexion Bluetooth cerrada."
        )


# ==========================================================
#                    INICIO
# ==========================================================

if __name__ == "__main__":

    main()
