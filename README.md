# OneDrive Turbo Downloader

Descargador de archivos y carpetas compartidas de OneDrive con interfaz gráfica para Linux y Windows. Permite usar varias conexiones paralelas y muestra el progreso y el tiempo estimado.

## Características

- Descarga enlaces de archivos y carpetas compartidas de OneDrive (`1drv.ms` y `onedrive.live.com`).
- Conserva la estructura de carpetas, incluidas las subcarpetas.
- Permite seleccionar la carpeta de destino.
- Descarga multihilo configurable entre 4 y 32 conexiones (16 por defecto).
- Muestra tamaño descargado y total, porcentaje, velocidad en MiB/s y Mbps, y tiempo estimado restante.
- Pausa, reanuda y cancela descargas.
- Reanuda descargas interrumpidas usando archivos de estado `.otd.json`.
- Usa `aria2c` si está instalado; también incluye un motor multihilo en Python.

## Requisitos

- Python 3
- PySide6 o PyQt6 para la interfaz gráfica
- `aria2c` es opcional; si no está instalado, se usa el motor incluido

## Instalación

### Bazzite

```bash
chmod +x install_bazzite.sh
./install_bazzite.sh
```

Después, abre **OneDrive Turbo Downloader** desde el menú de aplicaciones o ejecuta:

```bash
onedrive-turbo
```

### CachyOS

```bash
chmod +x install_cachyos.sh
./install_cachyos.sh
```

### Windows

Ejecuta `run_windows.bat`. Para generar un ejecutable portable, ejecuta `build_windows_exe.bat`.

## Uso desde la terminal

```bash
python3 main.py --cli --dir "/ruta/destino" --connections 16 "https://1drv.ms/..."
```

También puedes abrir la aplicación gráfica y pegar uno o varios enlaces en el campo de URL.

## Estado del proyecto

El código fuente está disponible en este repositorio. Los binarios y paquetes de instalación, si se publican, estarán en la sección **Releases**.

## Licencia

Este proyecto todavía no incluye un archivo de licencia.


## Generar una versión para descargar

El flujo **Build and publish release** compila un AppImage x86_64 para Bazzite/CachyOS y un ejecutable `.exe` x86_64 para Windows, y los publica juntos en GitHub Releases.

Para iniciarlo: abre la pestaña **Actions**, elige **Build and publish release**, pulsa **Run workflow**, deja o escribe la etiqueta de versión (por ejemplo, `v1.0.0`) y vuelve a pulsar **Run workflow**. El Release aparecerá cuando terminen ambas compilaciones.
