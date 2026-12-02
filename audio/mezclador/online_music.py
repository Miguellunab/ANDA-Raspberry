"""Busca con PiKaraoke y descarga audio en una carpeta privada de la sesión."""

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from pathlib import Path

from anda_player import PlayerError


PIKARAOKE_PYTHON = Path.home() / ".local/share/anda-pikaraoke/venv/bin/python"
MAX_AUDIO_BYTES = 24 * 1024 * 1024
MAX_SESSION_BYTES = 96 * 1024 * 1024
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")


@dataclass(frozen=True)
class OnlineSong:
    title: str
    video_id: str
    channel: str
    duration: str


class OnlineMusic:
    def __init__(self):
        self.temp = None
        self.process = None
        self.operation = None
        self.download_dir = None
        self.files: dict[str, Path] = {}

    def search(self, query: str) -> None:
        self._start("search", query, timeout=35)

    def download(self, song: OnlineSong) -> Path | None:
        if song.video_id in self.files:
            return self.files[song.video_id]
        if not VIDEO_ID.fullmatch(song.video_id):
            raise PlayerError("El resultado de YouTube no es válido.")
        used = sum(path.stat().st_size for path in self.files.values())
        limit = min(MAX_AUDIO_BYTES, MAX_SESSION_BYTES - used)
        if limit < 1024 * 1024:
            raise PlayerError("La memoria temporal de música está llena. Vuelve a abrir ANDA Audio.")
        self._start("download", song.video_id, str(limit), timeout=100)
        return None

    def _start(self, operation: str, *args: str, timeout: int) -> None:
        if not PIKARAOKE_PYTHON.is_file():
            raise PlayerError(f"No se encontró la instalación de PiKaraoke en {PIKARAOKE_PYTHON}.")
        if self.temp is None:
            runtime = Path(f"/run/user/{os.getuid()}")
            self.temp = tempfile.TemporaryDirectory(
                prefix="anda-musica-", dir=runtime if runtime.is_dir() else "/tmp",
            )
        directory = Path(self.temp.name)
        self.cancel()

        env = os.environ.copy()
        if shutil.which("node") is None:
            node_paths = (Path.home() / ".nvm/versions/node").glob("v[0-9]*/bin/node")
            node = max(node_paths, key=lambda path: tuple(map(int, re.findall(r"\d+", path.parents[1].name))),
                       default=None)
            if node is not None:
                env["PATH"] = os.pathsep.join((str(node.parent), env.get("PATH", os.defpath)))
        try:
            if operation == "download":
                target = directory / args[0]
                target.mkdir()
                self.download_dir = target
                args = (*args, str(target))
            with ExitStack() as logs:
                self.output = logs.enter_context(tempfile.TemporaryFile(dir=directory))
                self.errors = logs.enter_context(tempfile.TemporaryFile(dir=directory))
                self.process = subprocess.Popen(
                    [str(PIKARAOKE_PYTHON), str(Path(__file__).resolve()), operation, *args],
                    stdin=subprocess.DEVNULL, stdout=self.output, stderr=self.errors,
                    start_new_session=True, env=env,
                )
                self.logs = logs.pop_all()
        except OSError:
            self.cancel()
            raise
        self.operation = operation
        self.deadline = time.monotonic() + timeout

    def poll(self) -> tuple[str, list[OnlineSong] | Path] | None:
        if self.process is None:
            return None
        code = self.process.poll()
        if code is None:
            if time.monotonic() < self.deadline:
                return None
            self.cancel()
            raise PlayerError("PiKaraoke tardó demasiado. Intenta de nuevo.")

        operation = self.operation
        try:
            if code:
                self.errors.seek(0)
                errors = self.errors.read(4096).decode("utf-8", "replace").splitlines()
                detail = next((line for line in reversed(errors) if line.startswith("ERROR:")), "")
                message = "No se pudo buscar en YouTube" if operation == "search" else "No se pudo descargar el audio"
                raise PlayerError(f"{message}. {detail[:220]}".strip())
            if operation == "search":
                self.output.seek(0)
                return operation, [OnlineSong(**song) for song in json.load(self.output)]
            files = list(self.download_dir.iterdir())
            if len(files) != 1 or files[0].suffix in (".part", ".ytdl") or not files[0].stat().st_size:
                raise PlayerError("La descarga no se completó. El límite es de 15 minutos y hasta 24 MiB por pista.")
            path = self.files[self.download_dir.name] = files[0]
            self.download_dir = None
            return operation, path
        finally:
            self.cancel()

    def cancel(self) -> None:
        if self.process is not None:
            if self.process.poll() is None:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                self.process.wait()
            self.process = None
            self.operation = None
            self.logs.close()
        if self.download_dir is not None:
            shutil.rmtree(self.download_dir)
            self.download_dir = None

    def close(self) -> None:
        self.cancel()
        if self.temp is not None:
            self.temp.cleanup()
            self.temp = None
        self.files.clear()


def _worker(operation: str, *args: str) -> int:
    from pikaraoke.lib import youtube_dl

    command = youtube_dl.yt_dlp_cmd
    command.extend(("--ignore-config", "--no-cache-dir", "--socket-timeout", "8", "--retries", "1"))
    if operation == "search":
        print(json.dumps([
            asdict(OnlineSong(hit.title, hit.video_id, hit.channel, hit.duration))
            for hit in youtube_dl.get_search_results(args[0])
        ]))
        return 0

    import resource

    video_id, limit, directory = args
    max_bytes = int(limit)
    resource.setrlimit(resource.RLIMIT_FSIZE, (max_bytes, max_bytes))
    if shutil.which("node"):
        command += ["--js-runtimes", "node"]
    return subprocess.call([
        *command, "--no-playlist", "--no-progress", "--max-filesize", limit,
        "--match-filters", "duration <= 900 & !is_live",
        "-f", "bestaudio[protocol=https]/best[protocol=https][height<=360]",
        "-o", str(Path(directory) / "%(title).120B.%(ext)s"),
        "--", f"https://www.youtube.com/watch?v={video_id}",
    ])


if __name__ == "__main__":
    sys.exit(_worker(*sys.argv[1:]))
