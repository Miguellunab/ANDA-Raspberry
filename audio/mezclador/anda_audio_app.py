#!/usr/bin/env python3
"""Control gráfico de canciones, BPM y volumen para ANDA."""

import argparse
import signal
import time
import tkinter as tk
from collections import deque
from itertools import pairwise
from pathlib import Path
from statistics import median
from tkinter import messagebox, ttk

from anda_player import DEFAULT_VOLUME, Playlist, PlayerError, find_songs_directory
from audio_engine import ESP32Output
from audio_loops import original_bpm
from beat_detection import BeatGrid
from metronome import DEFAULT_BPM, DEFAULT_CLICK_VOLUME, MAX_BPM, MIN_BPM, VOICES
from music_playback import MixSettings, Playback, SongChoice
from online_music import OnlineMusic, OnlineSong


BACKGROUND = "#10151c"
PANEL = "#19222c"
TEXT = "#f0f4f8"
SECONDARY = "#a6b8cb"
ACCENT = "#a9edc6"
OUTPUTS = {"Raspberry Pi · PipeWire": "pipewire", "ESP32 · USB": "esp32"}


class AudioApp:
    def __init__(self, root: tk.Tk, playlist: Playlist | None, port: str | None):
        self.root = root
        self.songs = playlist.songs if playlist else []
        self.usb = ESP32Output(port)
        self.originals: dict[Path, float] = {
            song: bpm for song in self.songs if (bpm := original_bpm(song))
        }
        self.beat_grids: dict[Path, BeatGrid | None] = {}

        self.song = next(iter(self.songs), None)
        self.visible_songs = []
        self.playback: Playback | None = None
        self.start_requested = False
        self.closing = False
        self.shutdown_requested = False
        self.online = OnlineMusic()
        self.online_results: list[OnlineSong] = []
        self.online_titles: dict[Path, str] = {}
        self.pending_song: OnlineSong | None = None
        self.current_mode = "music"
        self.mode = tk.StringVar(value=self.current_mode)
        self.sound = tk.StringVar(value=next(iter(VOICES)))
        self.taps = deque(maxlen=6)
        self.alignment = 0
        self.search = tk.StringVar()
        self.source = tk.StringVar(value="local" if self.songs else "online")
        self.online_query = tk.StringVar()
        self.online_status = tk.StringVar()
        self.title = tk.StringVar()
        self.original = tk.StringVar()
        self.bpm_value = tk.IntVar()
        self.music_volume_value = tk.IntVar(value=DEFAULT_VOLUME)
        self.click_volume_value = tk.IntVar(value=DEFAULT_CLICK_VOLUME)
        self.bpm_text = tk.StringVar()
        self.music_volume_text = tk.StringVar()
        self.click_volume_text = tk.StringVar()
        self.output = tk.StringVar(value=list(OUTPUTS)[int(port is not None)])
        self.status = tk.StringVar(value="Listo para reproducir")
        self._build()
        self.search.trace_add("write", self._filter_library)
        self.bpm_value.trace_add("write", self._settings_changed)
        self.music_volume_value.trace_add("write", self._settings_changed)
        self.click_volume_value.trace_add("write", self._settings_changed)
        self.sound.trace_add("write", self._settings_changed)
        self._filter_library()
        self._show_source()
        self._show_mode()
        self.root.protocol("WM_DELETE_WINDOW", self._close)
        self._refresh()

    def _build(self) -> None:
        self.root.title("ANDA Audio")
        self.root.geometry("900x560")
        self.root.minsize(730, 500)
        self.root.configure(bg=BACKGROUND)
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(2, weight=1)
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("TEntry", fieldbackground=BACKGROUND, foreground=TEXT,
                        insertcolor=TEXT, padding=7)
        style.configure("TCombobox", fieldbackground=BACKGROUND, foreground=TEXT,
                        background=PANEL, arrowcolor=TEXT, padding=6)
        style.map("TCombobox", fieldbackground=[("readonly", BACKGROUND)],
                  foreground=[("readonly", TEXT)],
                  selectbackground=[("readonly", BACKGROUND)],
                  selectforeground=[("readonly", TEXT)])
        style.configure("TButton", background="#273645", foreground=TEXT, padding=(13, 8))
        style.map("TButton", background=[("active", "#384d61")])
        style.configure("Play.TButton", background=ACCENT, foreground=BACKGROUND)
        style.map("Play.TButton", background=[("active", "#c4f7d9")])
        style.configure("Mode.TRadiobutton", background=BACKGROUND, foreground=TEXT,
                        indicatorcolor=PANEL, padding=(4, 5))
        style.map("Mode.TRadiobutton", background=[("active", BACKGROUND)],
                  foreground=[("selected", ACCENT)], indicatorcolor=[("selected", ACCENT)])

        header = tk.Frame(self.root, bg=BACKGROUND)
        header.grid(row=0, column=0, sticky="ew", padx=24, pady=(19, 13))
        tk.Label(header, text="ANDA Audio", bg=BACKGROUND, fg=TEXT,
                 font=("DejaVu Sans", 23, "bold")).pack(side="left")
        output = ttk.Combobox(header, textvariable=self.output, values=list(OUTPUTS),
                              width=24, state="readonly")
        output.pack(side="right")
        output.bind("<<ComboboxSelected>>", lambda _: self._restart())

        modebar = tk.Frame(self.root, bg=BACKGROUND)
        modebar.grid(row=1, column=0, sticky="ew", padx=24, pady=(0, 8))
        for label, value in (("Música", "music"), ("Metrónomo", "click")):
            ttk.Radiobutton(modebar, text=label, value=value, variable=self.mode,
                            command=self._change_mode, style="Mode.TRadiobutton").pack(side="left", padx=(0, 10))

        body = tk.Frame(self.root, bg=BACKGROUND)
        body.grid(row=2, column=0, sticky="nsew", padx=24, pady=(0, 22))
        body.columnconfigure(0, weight=2, minsize=250)
        body.columnconfigure(1, weight=3, minsize=350)
        body.rowconfigure(0, weight=1)

        library = tk.Frame(body, bg=PANEL, padx=16, pady=14)
        library.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        self.music_panel = library
        sources = tk.Frame(library, bg=PANEL)
        sources.pack(fill="x", pady=(0, 8))
        for label, source in (("Canciones locales", "local"), ("PiKaraoke", "online")):
            ttk.Radiobutton(sources, text=label, value=source, variable=self.source,
                            command=self._show_source, style="Mode.TRadiobutton").pack(side="left", padx=(0, 4))
        self.local_panel = tk.Frame(library, bg=PANEL)
        self._label(self.local_panel, "Filtrar canciones locales", color=SECONDARY).pack(anchor="w")
        ttk.Entry(self.local_panel, textvariable=self.search).pack(fill="x")
        self.library = self._listbox(self.local_panel)
        self.library.bind("<<ListboxSelect>>", self._select_song)

        self.online_panel = tk.Frame(library, bg=PANEL)
        self._label(self.online_panel, "Buscar en YouTube", color=SECONDARY).pack(anchor="w")
        search_row = tk.Frame(self.online_panel, bg=PANEL)
        search_row.pack(fill="x")
        search_entry = ttk.Entry(search_row, textvariable=self.online_query, width=14)
        search_entry.pack(side="left", fill="x", expand=True)
        search_entry.bind("<Return>", self._search_online)
        ttk.Button(search_row, text="Buscar", command=self._search_online).pack(side="right", padx=(6, 0))
        self.results = self._listbox(self.online_panel)
        self.results.bind("<Double-Button-1>", self._play_online)
        self.results.bind("<Return>", self._play_online)
        self.results.bind("<<ListboxSelect>>", lambda _: self._update_online_button())
        self.online_button = ttk.Button(self.online_panel, text="Reproducir selección",
                                        command=self._play_online, state="disabled")
        self.online_button.pack(anchor="w", pady=(8, 2))
        self._label(self.online_panel, variable=self.online_status, color=SECONDARY,
                    wraplength=215).pack(fill="x")

        click_panel = tk.Frame(body, bg=PANEL, padx=16, pady=14)
        click_panel.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        self.click_panel = click_panel
        ttk.Button(click_panel, text="Marcar BPM", command=self._tap).pack(anchor="w", pady=(0, 6))
        self._label(click_panel, "Pulsa al ritmo de la música para estimar el BPM.",
                    color=SECONDARY, wraplength=205).pack(fill="x")
        ttk.Button(click_panel, text="Alinear pulso", command=self._align).pack(anchor="w", pady=(14, 6))
        self._label(click_panel, "Marca un golpe de la música para reiniciar el pulso.",
                    color=SECONDARY, wraplength=205).pack(fill="x")

        controls = tk.Frame(body, bg=PANEL, padx=20, pady=14)
        controls.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        self._label(controls, variable=self.title, size=19, bold=True,
                    wraplength=310).pack(anchor="w", fill="x")

        original_row = tk.Frame(controls, bg=PANEL)
        original_row.pack(fill="x", pady=(15, 3))
        self.original_row = original_row
        self._label(original_row, "BPM original", color=SECONDARY).pack(side="left")
        original = ttk.Entry(original_row, textvariable=self.original, width=6)
        original.pack(side="left", padx=9)
        original.bind("<Return>", lambda _: self._apply_original())
        ttk.Button(original_row, text="Aplicar", command=self._apply_original).pack(side="left")

        self.bpm, self.tempo_row = self._slider(controls, "Tempo", self.bpm_text, self.bpm_value, 50, 200)
        self.music_levels = tk.Frame(controls, bg=PANEL)
        self.music_levels.pack(fill="x")
        self.music_volume, _ = self._slider(
            self.music_levels, "Volumen de música", self.music_volume_text, self.music_volume_value, 0, 100
        )
        self.click_volume, self.click_volume_row = self._slider(
            controls, "Volumen del metrónomo", self.click_volume_text, self.click_volume_value, 0, 100
        )
        sound_row = tk.Frame(controls, bg=PANEL)
        sound_row.pack(fill="x", pady=(9, 0))
        self._label(sound_row, "Sonido del metrónomo", color=SECONDARY).pack(side="left")
        ttk.Combobox(sound_row, textvariable=self.sound, values=list(VOICES), state="readonly",
                     width=10).pack(side="left", padx=(8, 0))

        buttons = tk.Frame(controls, bg=PANEL)
        buttons.pack(fill="x", pady=(14, 6))
        self.play_button = ttk.Button(buttons, text="Reproducir", style="Play.TButton",
                                      command=self._toggle, width=11)
        self.play_button.pack(side="left")
        ttk.Button(buttons, text="Detener", command=self._stop).pack(side="left", padx=(8, 0))
        self.music_align = ttk.Button(buttons, text="Alinear pulso", command=self._align)
        self._label(controls, variable=self.status, color=SECONDARY, wraplength=310
                    ).pack(anchor="w", fill="x", pady=(4, 0))

    @staticmethod
    def _label(parent, text="", *, variable=None, size=10, color=TEXT, bold=False,
               wraplength=0):
        return tk.Label(parent, text=text, textvariable=variable, bg=PANEL, fg=color,
                        font=("DejaVu Sans", size, "bold" if bold else "normal"),
                        anchor="w", justify="left", wraplength=wraplength)

    @staticmethod
    def _listbox(parent):
        listing = tk.Frame(parent, bg=PANEL)
        listing.pack(fill="both", expand=True, pady=(9, 0))
        scrollbar = ttk.Scrollbar(listing)
        scrollbar.pack(side="right", fill="y")
        box = tk.Listbox(
            listing, background=BACKGROUND, foreground=TEXT, selectbackground=ACCENT,
            selectforeground=BACKGROUND, activestyle="none", exportselection=False,
            highlightthickness=0, borderwidth=0, font=("DejaVu Sans", 11),
            yscrollcommand=scrollbar.set,
        )
        box.pack(fill="both", expand=True)
        scrollbar.configure(command=box.yview)
        return box

    def _show_source(self) -> None:
        if self.source.get() == "local":
            self._cancel_download()
            self.online_panel.pack_forget()
            self.local_panel.pack(fill="both", expand=True)
        else:
            self.local_panel.pack_forget()
            self.online_panel.pack(fill="both", expand=True)

    def _update_online_button(self) -> None:
        enabled = self.results.curselection() and self.online.operation != "search"
        self.online_button.configure(state="normal" if enabled else "disabled")

    def _search_online(self, _event=None) -> None:
        query = self.online_query.get().strip()
        if not query:
            self.online_status.set("Escribe una canción o un artista.")
            return
        self._cancel_download()
        self.online_results.clear()
        self.results.delete(0, "end")
        try:
            self.online.search(query)
            self.online_status.set("Buscando en YouTube…")
        except (OSError, PlayerError) as exc:
            self.online_status.set(str(exc))
        self._update_online_button()

    def _play_online(self, _event=None) -> None:
        selected = self.results.curselection()
        if not selected or self.online.operation == "search":
            return
        song = self.online_results[selected[0]]
        if song == self.pending_song:
            return
        self._cancel_download()
        try:
            path = self.online.download(song)
        except (OSError, PlayerError) as exc:
            self.online_status.set(str(exc))
            return
        if path is None:
            self.pending_song = song
            self.online_status.set(f"Descargando audio de {song.title}…")
        else:
            self._start_online_song(song, path)

    def _start_online_song(self, song: OnlineSong, path: Path) -> None:
        self.online_titles[path] = song.title
        self.song = path
        self._load_song()
        self._filter_library()
        self.online_status.set("Audio listo para esta sesión")
        self._restart()
        self.start_requested = True

    def _cancel_download(self) -> None:
        if self.pending_song is not None:
            self.online.cancel()
            self.pending_song = None
            self.online_status.set("Descarga cancelada")

    def _poll_online(self) -> None:
        try:
            response = self.online.poll()
        except (OSError, ValueError, PlayerError) as exc:
            self.pending_song = None
            self.online_status.set(str(exc))
            self._update_online_button()
            return
        if response is None:
            return
        operation, result = response
        if operation == "search":
            self.online_results = result
            for song in result:
                self.results.insert("end", " · ".join(filter(None, (song.title, song.channel, song.duration))))
            if result:
                self.results.selection_set(0)
                self.online_status.set("")
            else:
                self.online_status.set("No se encontraron canciones.")
            self._update_online_button()
        else:
            song, self.pending_song = self.pending_song, None
            self._start_online_song(song, result)

    def _slider(self, parent, label, value, control, minimum, maximum):
        row = tk.Frame(parent, bg=PANEL)
        row.pack(fill="x", pady=(12, 0))
        self._label(row, label, size=12, bold=True).pack(side="left")
        self._label(row, variable=value, size=12, color=ACCENT).pack(side="right")
        slider = tk.Scale(
            parent, from_=minimum, to=maximum, orient="horizontal", showvalue=False,
            variable=control,
            bg=PANEL, fg=TEXT, troughcolor=BACKGROUND, activebackground=ACCENT,
            highlightthickness=0, borderwidth=0, sliderlength=22,
        )
        slider.pack(fill="x")
        return slider, row

    def _filter_library(self, *_args) -> None:
        query = self.search.get().strip().casefold()
        self.visible_songs = [song for song in self.songs if query in song.stem.casefold()]
        self.library.delete(0, "end")
        for index, song in enumerate(self.visible_songs):
            self.library.insert("end", song.stem)
            if song == self.song:
                self.library.selection_set(index)
                self.library.see(index)

    def _select_song(self, _event) -> None:
        if self.current_mode != "music":
            return
        selected = self.library.curselection()
        if selected and self.visible_songs[selected[0]] != self.song:
            self._cancel_download()
            player = self.playback
            switching = player is not None and not player.stopping.is_set()
            previous = self.song
            tempo = self.bpm.get() if switching else None
            self.song = self.visible_songs[selected[0]]
            self._load_song(tempo)
            if switching and previous in self.online_titles and not all(
                self.originals.get(path) for path in (previous, self.song)
            ):
                self._restart()
            elif switching:
                player.selection = self._song_choice()

    def _load_song(self, tempo: int | None = None) -> None:
        self.title.set(self.online_titles.get(self.song, self.song.stem) if self.song else "Música")
        self.play_button.configure(state="normal" if self.song else "disabled")
        bpm = self.originals.get(self.song)
        self.original.set(f"{bpm:.2f}".rstrip("0").rstrip(".") if bpm else "")
        self._reset_tempo(tempo)
        if self.song in self.online_titles:
            self.music_align.pack(side="left", padx=(8, 0))
        else:
            self.music_align.pack_forget()
        if self.playback is None:
            self.status.set("Listo para reproducir" if self.song else "Elige una canción local o de PiKaraoke")

    def _change_mode(self) -> None:
        mode = self.mode.get()
        if self.current_mode == mode:
            return
        tempo = self.bpm_value.get()
        self.current_mode = mode
        self._show_mode(tempo)

    def _show_mode(self, tempo: int | None = None) -> None:
        if self.current_mode == "click":
            self._cancel_download()
            self.music_align.pack_forget()
            self.music_panel.grid_remove()
            self.click_panel.grid()
            self.original_row.pack_forget()
            self.music_levels.pack_forget()
            self.title.set("Metrónomo")
            value = tempo or DEFAULT_BPM
            self.bpm.configure(state="normal", from_=min(MIN_BPM, value), to=max(MAX_BPM, value))
            self.bpm.set(value)
            self.taps.clear()
            if self.playback is None:
                self.status.set("Listo para reproducir")
        else:
            self.click_panel.grid_remove()
            self.music_panel.grid()
            self.original_row.pack(before=self.tempo_row, fill="x", pady=(15, 3))
            self.music_levels.pack(before=self.click_volume_row, fill="x")
            self._load_song(tempo)
        allowed = self.current_mode == "click" or self.song is not None
        self.play_button.configure(state="normal" if allowed else "disabled")
        self._settings_changed()

    def _tap(self) -> None:
        now = time.monotonic()
        if self.taps and not 60 / MAX_BPM <= now - self.taps[-1] <= 60 / MIN_BPM:
            self.taps.clear()
        self.taps.append(now)
        if len(self.taps) >= 3:
            intervals = [later - earlier for earlier, later in pairwise(self.taps)]
            self.bpm.set(round(60 / median(intervals)))
        self.alignment += 1
        self._settings_changed()

    def _align(self) -> None:
        self.alignment += 1
        self._settings_changed()
        if self.playback is not None and not self.playback.stopping.is_set():
            self.playback.paused.clear()
        else:
            self.start_requested = True

    def _apply_original(self) -> None:
        if self.song is None:
            return
        raw = self.original.get().strip().replace(",", ".")
        try:
            bpm = float(raw)
        except ValueError:
            bpm = 0
        if not 1 <= bpm <= 500:
            messagebox.showerror("BPM original", "Introduce un BPM entre 1 y 500.",
                                 parent=self.root)
            return
        previous = self.originals.get(self.song)
        player = self.playback
        playing = player is not None and not player.stopping.is_set()
        target = self.bpm.get() if playing and player.ready else None
        if self.song in self.online_titles and (previous is None or target == round(previous)):
            target = None
        self.originals[self.song] = bpm
        self._reset_tempo(target)
        if playing:
            player.selection = self._song_choice()
        self._settings_changed()

    def _reset_tempo(self, tempo: int | None = None) -> None:
        bpm = self.originals.get(self.song)
        natural = round(bpm or DEFAULT_BPM)
        value = tempo or natural
        self.bpm.configure(state="normal", from_=min(value, (natural + 1) // 2),
                           to=max(value, 2 * natural))
        self.bpm.set(value)
        if bpm is None and tempo is None:
            self.bpm.configure(state="disabled")
        hint = "Introduce el BPM original"
        if self.song in self.online_titles and self.song not in self.beat_grids:
            hint = "Detectando BPM…"
        self.bpm_text.set(f"{value} BPM" if bpm or tempo else hint)

    def _song_choice(self) -> SongChoice:
        return SongChoice(self.song, self.originals.get(self.song), self.song in self.online_titles)

    def _settings(self) -> MixSettings:
        bpm = self.bpm_value.get()
        original = self.originals.get(self.song)
        if self.current_mode == "music" and self.song in self.online_titles:
            if original is None or bpm == round(original):
                bpm = None
        return MixSettings(
            bpm, self.music_volume_value.get(), self.click_volume_value.get(),
            self.sound.get(), self.alignment, self.current_mode == "music",
        )

    def _settings_changed(self, *_args) -> None:
        if str(self.bpm.cget("state")) != "disabled":
            self.bpm_text.set(f"{self.bpm_value.get()} BPM")
        self.music_volume_text.set(f"{self.music_volume_value.get()}%")
        self.click_volume_text.set(f"{self.click_volume_value.get()}%")
        if self.playback is not None:
            self.playback.settings = self._settings()

    def _restart(self) -> None:
        if self.playback is not None and not self.playback.stopping.is_set():
            self.playback.stopping.set()
            self.start_requested = True

    def _toggle(self) -> None:
        if self.current_mode == "music" and self.song is None:
            return
        if self.playback is None or self.playback.stopping.is_set():
            self.start_requested = True
        elif self.playback.paused.is_set():
            self.playback.paused.clear()
        else:
            self.playback.paused.set()

    def _stop(self) -> None:
        self._cancel_download()
        self.start_requested = False
        if self.playback is not None:
            self.playback.stopping.set()
        else:
            self.status.set("Detenido")

    def _close(self) -> None:
        self.closing = True
        self._stop()
        self.online.cancel()
        self.root.withdraw()

    def _refresh(self) -> None:
        if self.shutdown_requested and not self.closing:
            self._close()
        if not self.closing:
            self._poll_online()
        player = self.playback
        if self.current_mode == "music" and self.song in self.beat_grids and self.song not in self.originals:
            grid = self.beat_grids[self.song]
            if grid is not None:
                self.originals[self.song] = grid.bpm
                self.original.set(f"{grid.bpm:.2f}".rstrip("0").rstrip("."))
                self._reset_tempo()
            elif self.bpm_text.get() == "Detectando BPM…":
                self.bpm_text.set("Introduce el BPM original")
        if player is not None and not player.is_alive():
            if player.error or not player.stopping.is_set():
                self.status.set(player.error or "Reproducción finalizada")
            else:
                self.status.set("Detenido")
            self.playback = player = None
        use_usb = OUTPUTS[self.output.get()] == "esp32"
        if player is None and (self.closing or not use_usb):
            self.usb.close()
        if self.closing and player is None:
            self.online.close()
            self.root.destroy()
            return
        if self.start_requested and player is None and not self.closing:
            self.start_requested = False
            usb = self.usb if use_usb else None
            player = Playback(self._song_choice(), usb, self._settings(), self.beat_grids)
            self.playback = player
            player.start()
        if player is not None and not player.stopping.is_set():
            if player.paused.is_set():
                self.status.set("En pausa")
            elif player.ready:
                metronome_only = self.current_mode == "click" or self.song is None
                fallback = "Metrónomo activo" if metronome_only else "Reproduciendo en bucle"
                if not metronome_only and player.following_song:
                    fallback = "Reproduciendo · Metrónomo sincronizado"
                elif not metronome_only and self.song in self.beat_grids and self.song not in self.originals:
                    fallback = "Reproduciendo · Indica el BPM original para activar el metrónomo"
                self.status.set(player.notice or fallback)
            else:
                self.status.set(player.notice or "Preparando audio…")
        button_text = "Reproducir"
        if player is not None and not player.stopping.is_set():
            button_text = "Reanudar" if player.paused.is_set() else "Pausar"
        self.play_button.configure(text=button_text)
        self.root.after(70, self._refresh)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--songs-dir", help="Carpeta de MP3")
    parser.add_argument("--port", help="Puerto de audio de la ESP32, por ejemplo /dev/ttyUSB0")
    args = parser.parse_args()
    root = tk.Tk()
    try:
        playlist = Playlist(find_songs_directory(Path(__file__).resolve().parent, args.songs_dir))
    except (OSError, PlayerError) as exc:
        print(exc)
        playlist = None
    app = AudioApp(root, playlist, args.port)
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: setattr(app, "shutdown_requested", True))
    try:
        root.mainloop()
    finally:
        app.online.close()


if __name__ == "__main__":
    main()
