#!/usr/bin/env python3
"""Reproductor interactivo para los archivos de la carpeta Audios."""

from pathlib import Path
import re
import subprocess
import sys


CARPETA_AUDIOS = Path(__file__).resolve().parent / "Audios"
EXTENSIONES_COMPATIBLES = {".mp3", ".wav", ".ogg", ".flac"}


def buscar_canciones() -> list[Path]:
    """Devuelve los audios de la carpeta ordenados por nombre."""
    if not CARPETA_AUDIOS.is_dir():
        return []

    return sorted(
        (
            archivo
            for archivo in CARPETA_AUDIOS.iterdir()
            if archivo.is_file() and archivo.suffix.lower() in EXTENSIONES_COMPATIBLES
        ),
        key=lambda archivo: archivo.name.casefold(),
    )


def mostrar_canciones(canciones: list[Path], actual: int | None) -> None:
    print("\nCanciones disponibles:")
    for indice, cancion in enumerate(canciones, start=1):
        marca = " ->" if actual == indice - 1 else ""
        print(f"  {indice}) {cancion.name}{marca}")


def ejecutar_control(comando: list[str]) -> str | None:
    """Ejecuta un control de audio y devuelve su salida si tuvo éxito."""
    try:
        resultado = subprocess.run(
            comando,
            check=True,
            capture_output=True,
            text=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return None
    return resultado.stdout


def volumen_pipewire() -> int | None:
    comando = ["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"]
    salida = ejecutar_control(comando)
    coincidencia = re.search(r"Volume:\s*([0-9.]+)", salida or "")
    return round(float(coincidencia.group(1)) * 100) if coincidencia else None


def volumen_alsa() -> int | None:
    salida = ejecutar_control(["amixer", "-c", "Headphones", "get", "PCM"])
    coincidencia = re.search(r"\[(\d+)%\]", salida or "")
    return int(coincidencia.group(1)) if coincidencia else None


def pedir_volumen(nombre: str) -> int | None:
    valor = input(f"Nuevo volumen de {nombre} (0-100): ").strip()
    if not valor.isdigit() or not 0 <= int(valor) <= 100:
        print("Escribe un número entero entre 0 y 100.")
        return None
    return int(valor)


def mostrar_menu() -> None:
    pipewire = volumen_pipewire()
    alsa = volumen_alsa()
    texto_pipewire = f"{pipewire}%" if pipewire is not None else "no disponible"
    texto_alsa = f"{alsa}%" if alsa is not None else "no disponible"
    print(
        "\nControles:\n"
        "  [número] Reproducir una canción\n"
        "  p        Pausar o reanudar\n"
        "  n        Siguiente canción\n"
        "  a        Canción anterior\n"
        "  v        Cambiar volumen PipeWire (digital)\n"
        "  h        Cambiar volumen ALSA (jack)\n"
        "  d        Detener\n"
        "  l        Listar canciones\n"
        "  m        Mostrar nuevamente este menú\n"
        "  q        Salir\n\n"
        f"Volumen PipeWire: {texto_pipewire} | Volumen ALSA: {texto_alsa}"
    )


def main() -> int:
    try:
        import pygame
    except ImportError:
        print(
            "Falta pygame. Instálalo con: python3 -m pip install pygame",
            file=sys.stderr,
        )
        return 1

    canciones = buscar_canciones()
    if not canciones:
        print(f"No se encontraron audios en {CARPETA_AUDIOS}", file=sys.stderr)
        return 1

    try:
        pygame.mixer.init()
    except pygame.error as error:
        print(f"No se pudo iniciar la salida de audio: {error}", file=sys.stderr)
        return 1

    actual: int | None = None
    pausada = False
    # El reproductor no agrega otro nivel: el volumen se controla con PipeWire y ALSA.
    pygame.mixer.music.set_volume(1.0)

    def reproducir(indice: int) -> None:
        nonlocal actual, pausada
        pygame.mixer.music.load(str(canciones[indice]))
        pygame.mixer.music.play(loops=-1)
        actual = indice
        pausada = False
        print(f"Reproduciendo: {canciones[indice].name}")

    mostrar_canciones(canciones, actual)
    mostrar_menu()

    try:
        while True:
            opcion = input("\nElige una opción: ").strip().lower()

            if opcion.isdigit():
                indice = int(opcion) - 1
                if 0 <= indice < len(canciones):
                    reproducir(indice)
                else:
                    print("Ese número no corresponde a una canción.")
            elif opcion == "p":
                if actual is None:
                    print("Primero selecciona una canción.")
                elif pausada:
                    pygame.mixer.music.unpause()
                    pausada = False
                    print("Reproducción reanudada.")
                elif pygame.mixer.music.get_busy():
                    pygame.mixer.music.pause()
                    pausada = True
                    print("Reproducción pausada.")
                else:
                    print("La canción ya terminó; selecciónala de nuevo o cambia de canción.")
            elif opcion in {"n", "a"}:
                if actual is None:
                    nuevo_indice = 0 if opcion == "n" else len(canciones) - 1
                else:
                    cambio = 1 if opcion == "n" else -1
                    nuevo_indice = (actual + cambio) % len(canciones)
                reproducir(nuevo_indice)
            elif opcion == "v":
                nuevo_volumen = pedir_volumen("PipeWire")
                if nuevo_volumen is not None:
                    salida = ejecutar_control(
                        [
                            "wpctl",
                            "set-volume",
                            "@DEFAULT_AUDIO_SINK@",
                            f"{nuevo_volumen / 100:.2f}",
                        ]
                    )
                    if salida is None:
                        print("No se pudo cambiar el volumen de PipeWire.")
                    else:
                        print(f"Volumen PipeWire ajustado al {nuevo_volumen}%.")
            elif opcion == "h":
                nuevo_volumen = pedir_volumen("ALSA")
                if nuevo_volumen is not None:
                    salida = ejecutar_control(
                        [
                            "amixer",
                            "-c",
                            "Headphones",
                            "set",
                            "PCM",
                            f"{nuevo_volumen}%",
                        ]
                    )
                    if salida is None:
                        print("No se pudo cambiar el volumen ALSA del jack.")
                    else:
                        print(f"Volumen ALSA ajustado al {nuevo_volumen}%.")
            elif opcion == "d":
                pygame.mixer.music.stop()
                pausada = False
                print("Reproducción detenida.")
            elif opcion == "l":
                mostrar_canciones(canciones, actual)
            elif opcion == "m":
                mostrar_menu()
            elif opcion == "q":
                break
            else:
                print("Opción no válida.")
                mostrar_menu()
    except (EOFError, KeyboardInterrupt):
        print()
    finally:
        pygame.mixer.music.stop()
        pygame.mixer.quit()

    print("Reproductor cerrado.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
