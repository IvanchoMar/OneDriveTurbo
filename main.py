#!/usr/bin/env python3
"""Entry point for OneDrive Turbo Downloader (GUI + optional CLI mode)."""

import argparse
import sys

from onedrive_turbo.config import load_config
from onedrive_turbo.engine import DownloadProgress, DownloadTaskController, download_file
from onedrive_turbo.resolver import resolve_url


def _run_cli(args: argparse.Namespace) -> int:
    cfg = load_config()
    dest = args.dir or cfg.download_dir
    conns = args.connections or cfg.connections
    engine = args.engine or cfg.engine
    ctrl = DownloadTaskController()

    for url in args.urls:
        print(f"Resolviendo: {url}", flush=True)
        files = resolve_url(url)
        for item in files:
            print(f"Descargando {item.relative_path} ({item.size} bytes) -> {dest}", flush=True)

            def _on_prog(p: DownloadProgress) -> None:
                pct = (p.downloaded / p.total * 100) if p.total else 0.0
                mib = p.speed_bps / (1024 * 1024)
                eta = f"{int(p.eta_seconds)}s" if p.eta_seconds is not None else "--"
                print(
                    f"\r[{p.engine}] {pct:5.1f}% | {p.downloaded}/{p.total} B | {mib:.1f} MiB/s | ETA: {eta} | {p.status}",
                    end="",
                    flush=True,
                )

            download_file(item, dest, conns, engine, ctrl, _on_prog)
            print("\nCompletado:", item.relative_path, flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="OneDrive Turbo Downloader")
    parser.add_argument("--cli", action="store_true", help="Ejecutar en modo terminal sin interfaz gráfica")
    parser.add_argument("--dir", help="Carpeta de guardado")
    parser.add_argument("--connections", type=int, help="Número de conexiones paralelas (1-32)")
    parser.add_argument("--engine", choices=["auto", "aria2c", "native"], help="Motor de descarga")
    parser.add_argument("urls", nargs="*", help="URLs a descargar (en modo --cli)")
    args = parser.parse_args()

    if args.cli:
        if not args.urls:
            parser.error("En modo --cli debes indicar al menos una URL.")
        return _run_cli(args)

    from onedrive_turbo.gui import run_gui

    return run_gui()


if __name__ == "__main__":
    sys.exit(main())
