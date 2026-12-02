# Audio de ANDA en Raspberry Pi

- `mezclador/` contiene el reproductor por USB-Serie y su interfaz gráfica, con metrónomo y controles de tempo. Instala las dependencias de `mezclador/requirements.txt`; el acceso serie usa pySerial. El modo de cambio de tempo usa `librubberband.so.2`. FFmpeg y FFprobe deben estar disponibles.
- `esp32/` conserva las variantes de consola, Tkinter y Flask para Bluetooth, y dos pruebas de audio por USB-Serie. Las variantes Tkinter y Flask leen la dirección Bluetooth del ESP32 de `ANDA_BT_ADDRESS`. La de consola busca el dispositivo `ESP32_ANDA_AUDIO`. Usa `ANDA_MUSIC_DIR` si la colección está fuera de `Canciones/Canciones`. La variante web requiere Flask y escucha en el puerto 5000.
- `reproductor.py`, `probar_audio.sh` y `Audios/` contienen las pruebas de salida de sonido locales.

Desde la raíz del repositorio, comprueba la colección sin abrir el puerto serie.

```bash
python3 audio/mezclador/anda_player.py --songs-dir Canciones/Canciones --list
```

Para iniciar la interfaz del mezclador, usa el puerto que corresponda a tu equipo.

```bash
python3 audio/mezclador/anda_audio_app.py --songs-dir Canciones/Canciones --port /dev/ttyUSB0
```
