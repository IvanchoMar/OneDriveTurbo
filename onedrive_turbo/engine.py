"""High-speed multi-connection download engines (aria2c + native Python fallback)."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import signal
import ssl
import subprocess
import sys
import threading
import time
from typing import Callable, Optional, Set
import urllib.parse
import urllib.request

from .resolver import ResolvedFile, USER_AGENT

ProgressCallback = Callable[["DownloadProgress"], None]

_SIZE_UNITS = {
    "B": 1,
    "KiB": 1024,
    "KB": 1000,
    "MiB": 1024**2,
    "MB": 1000**2,
    "GiB": 1024**3,
    "GB": 1000**3,
    "TiB": 1024**4,
    "TB": 1000**4,
}
_ARIA_PROGRESS_RE = re.compile(
    r"\[#[0-9a-fA-F]+\s+([0-9.]+)([KMGTP]?i?B)/([0-9.]+)([KMGTP]?i?B)\((\d+)%\)\s+CN:(\d+)\s+DL:([0-9.]+)([KMGTP]?i?B)(?:\s+ETA:([^\]]+))?\]"
)


@dataclass
class DownloadProgress:
    """Snapshot of an active or finished download."""

    downloaded: int
    total: int
    speed_bps: float
    eta_seconds: Optional[float]
    connections: int
    status: str  # downloading | refreshing | paused | completed | cancelled | error
    engine: str
    message: str = ""


def find_aria2c() -> Optional[str]:
    """Locate aria2c executable in PATH or bundled beside the app."""
    exe_name = "aria2c.exe" if sys.platform == "win32" else "aria2c"
    candidates = []
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / exe_name)
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / exe_name)
    candidates.append(Path(__file__).resolve().parent.parent / exe_name)
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return shutil.which("aria2c")


def _parse_human_bytes(num_str: str, unit: str) -> int:
    return int(float(num_str) * _SIZE_UNITS.get(unit, 1))


def _parse_eta(eta_str: Optional[str]) -> Optional[float]:
    if not eta_str:
        return None
    total = 0.0
    for val, unit in re.findall(r"(\d+)([dhms])", eta_str):
        v = int(val)
        if unit == "d":
            total += v * 86400
        elif unit == "h":
            total += v * 3600
        elif unit == "m":
            total += v * 60
        elif unit == "s":
            total += v
    return total if total > 0 else None


class DownloadTaskController:
    """Thread-safe pause/cancel controller for a single file download."""

    def __init__(self) -> None:
        self._pause_ev = threading.Event()
        self._cancel_ev = threading.Event()

    def pause(self) -> None:
        self._pause_ev.set()

    def cancel(self) -> None:
        self._cancel_ev.set()

    @property
    def is_paused(self) -> bool:
        return self._pause_ev.is_set()

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_ev.is_set()

    @property
    def is_stopping(self) -> bool:
        return self._pause_ev.is_set() or self._cancel_ev.is_set()


def download_file(
    item: ResolvedFile,
    dest_root: str,
    connections: int,
    engine_pref: str,
    controller: DownloadTaskController,
    on_progress: ProgressCallback,
) -> Path:
    """Download a resolved file into dest_root/item.relative_path using the chosen engine."""
    rel_parts = [p for p in item.relative_path.split("/") if p and p not in (".", "..")]
    target_path = Path(dest_root).joinpath(*rel_parts)
    target_path.parent.mkdir(parents=True, exist_ok=True)

    aria_bin = find_aria2c()
    use_aria = False
    if engine_pref == "aria2c":
        if not aria_bin:
            raise RuntimeError("No se encontró aria2c en el sistema.")
        use_aria = True
    elif engine_pref == "auto":
        use_aria = bool(aria_bin) and item.supports_ranges

    if use_aria and aria_bin:
        return _download_with_aria2(aria_bin, item, target_path, connections, controller, on_progress)
    return _download_native(item, target_path, connections, controller, on_progress)


def _stop_aria_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if sys.platform == "win32":
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            proc.send_signal(signal.SIGINT)
        proc.wait(timeout=15)
    except Exception:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


def _download_with_aria2(
    aria_bin: str,
    item: ResolvedFile,
    target_path: Path,
    connections: int,
    controller: DownloadTaskController,
    on_progress: ProgressCallback,
) -> Path:
    ctrl_file = Path(str(target_path) + ".aria2")
    alloc_mode = "none" if sys.platform == "win32" else "falloc"
    last_downloaded = target_path.stat().st_size if target_path.exists() and not ctrl_file.exists() else 0

    if target_path.exists() and not ctrl_file.exists() and item.size > 0 and last_downloaded == item.size:
        on_progress(
            DownloadProgress(
                downloaded=item.size,
                total=item.size,
                speed_bps=0.0,
                eta_seconds=0.0,
                connections=0,
                status="completed",
                engine="aria2c",
                message="Archivo ya descargado",
            )
        )
        return target_path

    current_item = item
    while True:
        if controller.is_cancelled:
            raise InterruptedError("Descarga cancelada")
        if controller.is_paused:
            raise InterruptedError("Descarga pausada")

        refresh_at = (current_item.tempauth_exp - 180) if current_item.tempauth_exp else None
        cmd = [
            aria_bin,
            f"--dir={target_path.parent}",
            f"--out={target_path.name}",
            "--continue=true",
            f"--max-connection-per-server={min(16, max(1, connections))}",
            f"--split={max(1, connections)}",
            "--min-split-size=8M",
            f"--file-allocation={alloc_mode}",
            "--max-tries=5",
            "--retry-wait=3",
            "--connect-timeout=15",
            "--timeout=30",
            "--summary-interval=0",
            "--console-log-level=warn",
            f"--user-agent={USER_AGENT}",
            current_item.download_url,
        ]
        popen_kwargs: dict = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW

        proc = subprocess.Popen(cmd, **popen_kwargs)
        latest_progress = DownloadProgress(
            downloaded=last_downloaded,
            total=current_item.size,
            speed_bps=0.0,
            eta_seconds=None,
            connections=connections,
            status="downloading",
            engine="aria2c",
        )
        on_progress(latest_progress)

        stop_reason = {"reason": None}

        def _reader() -> None:
            nonlocal last_downloaded
            assert proc.stdout is not None
            buf = ""
            while True:
                ch = proc.stdout.read(1)
                if not ch:
                    break
                if ch in ("\r", "\n"):
                    line = buf.strip()
                    buf = ""
                    if not line:
                        continue
                    m = _ARIA_PROGRESS_RE.search(line)
                    if m:
                        dl_b = _parse_human_bytes(m.group(1), m.group(2))
                        tot_b = _parse_human_bytes(m.group(3), m.group(4)) or current_item.size
                        cn = int(m.group(6))
                        spd = float(_parse_human_bytes(m.group(7), m.group(8)))
                        eta = _parse_eta(m.group(9))
                        last_downloaded = dl_b
                        on_progress(
                            DownloadProgress(
                                downloaded=dl_b,
                                total=tot_b,
                                speed_bps=spd,
                                eta_seconds=eta,
                                connections=cn,
                                status="downloading",
                                engine="aria2c",
                            )
                        )
                else:
                    buf += ch

        reader_t = threading.Thread(target=_reader, daemon=True)
        reader_t.start()

        while proc.poll() is None:
            if controller.is_cancelled:
                stop_reason["reason"] = "cancelled"
                _stop_aria_proc(proc)
                break
            if controller.is_paused:
                stop_reason["reason"] = "paused"
                _stop_aria_proc(proc)
                break
            if refresh_at and time.time() >= refresh_at:
                stop_reason["reason"] = "refresh"
                on_progress(
                    DownloadProgress(
                        downloaded=last_downloaded,
                        total=current_item.size,
                        speed_bps=0.0,
                        eta_seconds=None,
                        connections=0,
                        status="refreshing",
                        engine="aria2c",
                        message="Renovando enlace temporal de OneDrive...",
                    )
                )
                _stop_aria_proc(proc)
                break
            time.sleep(0.25)

        reader_t.join(timeout=2)
        rc = proc.returncode

        if stop_reason["reason"] == "cancelled":
            raise InterruptedError("Descarga cancelada")
        if stop_reason["reason"] == "paused":
            raise InterruptedError("Descarga pausada")
        if stop_reason["reason"] == "refresh":
            current_item = current_item.refresh()
            continue

        if rc == 0 and target_path.exists() and not ctrl_file.exists():
            final_size = target_path.stat().st_size
            if current_item.size == 0 or final_size == current_item.size:
                on_progress(
                    DownloadProgress(
                        downloaded=final_size,
                        total=final_size,
                        speed_bps=0.0,
                        eta_seconds=0.0,
                        connections=0,
                        status="completed",
                        engine="aria2c",
                        message="Completado",
                    )
                )
                return target_path

        # Possible token expiration or transient network glitch
        if controller.is_stopping:
            raise InterruptedError("Descarga detenida")
        on_progress(
            DownloadProgress(
                downloaded=last_downloaded,
                total=current_item.size,
                speed_bps=0.0,
                eta_seconds=None,
                connections=0,
                status="refreshing",
                engine="aria2c",
                message=f"Reintentando conexión (código {rc})...",
            )
        )
        time.sleep(2)
        current_item = current_item.refresh()


def _fetch_range(url: str, start: int, end: int, timeout: int = 30) -> bytes:
    """Download a byte range following redirects manually with HTTP/1.1 keep-alive."""
    cur_url = url
    for _ in range(5):
        parsed = urllib.parse.urlparse(cur_url)
        path_q = parsed.path or "/"
        if parsed.query:
            path_q += "?" + parsed.query
        conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        kwargs = {"timeout": timeout}
        if parsed.scheme == "https":
            kwargs["context"] = ssl.create_default_context()
        conn = conn_cls(parsed.hostname, parsed.port, **kwargs)
        try:
            conn.request(
                "GET",
                path_q,
                headers={
                    "User-Agent": USER_AGENT,
                    "Range": f"bytes={start}-{end}",
                    "Connection": "close",
                },
            )
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.getheader("Location")
                resp.read()
                if not loc:
                    raise RuntimeError(f"Redirección sin Location ({resp.status})")
                cur_url = urllib.parse.urljoin(cur_url, loc)
                continue
            if resp.status not in (200, 206):
                body = resp.read(256)
                raise http.client.HTTPException(f"HTTP {resp.status}: {body!r}")
            data = resp.read()
            expected = end - start + 1
            if resp.status == 206 and len(data) != expected:
                raise IOError(f"Chunk incompleto: {len(data)} != {expected}")
            return data
        finally:
            conn.close()
    raise RuntimeError("Demasiadas redirecciones al descargar rango")


def _download_native(
    item: ResolvedFile,
    target_path: Path,
    connections: int,
    controller: DownloadTaskController,
    on_progress: ProgressCallback,
) -> Path:
    """Pure-Python multi-threaded HTTP Range downloader with chunk resume and token refresh."""
    if item.size <= 0 or not item.supports_ranges:
        return _download_native_single(item, target_path, controller, on_progress)

    chunk_size = 8 * 1024 * 1024 if item.size >= 64 * 1024 * 1024 else 2 * 1024 * 1024
    num_chunks = (item.size + chunk_size - 1) // chunk_size
    state_path = Path(str(target_path) + ".otd.json")
    part_path = Path(str(target_path) + ".part")

    if target_path.exists() and not state_path.exists() and target_path.stat().st_size == item.size:
        on_progress(
            DownloadProgress(
                downloaded=item.size,
                total=item.size,
                speed_bps=0.0,
                eta_seconds=0.0,
                connections=0,
                status="completed",
                engine="native",
                message="Archivo ya descargado",
            )
        )
        return target_path

    completed_chunks: Set[int] = set()
    if state_path.is_file() and part_path.is_file():
        try:
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            if saved.get("size") == item.size and saved.get("chunk_size") == chunk_size:
                completed_chunks = set(int(i) for i in saved.get("done", []))
        except Exception:
            completed_chunks = set()

    fd = os.open(str(part_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        if os.fstat(fd).st_size != item.size:
            os.ftruncate(fd, item.size)

        write_lock = threading.Lock()
        state_lock = threading.Lock()
        bytes_done = sum(
            min(chunk_size, item.size - idx * chunk_size) for idx in completed_chunks
        )
        active_url = [item.download_url]
        current_item = [item]
        refresh_lock = threading.Lock()
        last_refresh_ts = [0.0]

        speed_window = [(time.monotonic(), bytes_done)]

        def _persist_state() -> None:
            tmp_state = Path(str(state_path) + ".tmp")
            tmp_state.write_text(
                json.dumps(
                    {
                        "size": item.size,
                        "chunk_size": chunk_size,
                        "done": sorted(completed_chunks),
                    }
                ),
                encoding="utf-8",
            )
            os.replace(tmp_state, state_path)

        def _maybe_refresh_url(force: bool = False) -> None:
            with refresh_lock:
                now = time.time()
                exp = current_item[0].tempauth_exp
                needs = force or (exp is not None and now >= exp - 180)
                if needs and (time.monotonic() - last_refresh_ts[0]) > 10:
                    on_progress(
                        DownloadProgress(
                            downloaded=bytes_done,
                            total=item.size,
                            speed_bps=0.0,
                            eta_seconds=None,
                            connections=connections,
                            status="refreshing",
                            engine="native",
                            message="Renovando enlace temporal de OneDrive...",
                        )
                    )
                    refreshed = current_item[0].refresh()
                    current_item[0] = refreshed
                    active_url[0] = refreshed.download_url
                    last_refresh_ts[0] = time.monotonic()

        pending = [i for i in range(num_chunks) if i not in completed_chunks]
        pending_iter = iter(pending)
        iter_lock = threading.Lock()
        errors: list = []

        def _write_at(offset: int, payload: bytes) -> None:
            if hasattr(os, "pwrite"):
                view = memoryview(payload)
                written = 0
                while written < len(payload):
                    written += os.pwrite(fd, view[written:], offset + written)
            else:
                with write_lock:
                    os.lseek(fd, offset, os.SEEK_SET)
                    os.write(fd, payload)

        def _worker() -> None:
            nonlocal bytes_done
            while not controller.is_stopping:
                with iter_lock:
                    idx = next(pending_iter, None)
                if idx is None:
                    return
                start = idx * chunk_size
                end = min(item.size - 1, start + chunk_size - 1)

                for retry in range(5):
                    if controller.is_stopping:
                        return
                    try:
                        _maybe_refresh_url(force=False)
                        data = _fetch_range(active_url[0], start, end)
                        _write_at(start, data)
                        with state_lock:
                            completed_chunks.add(idx)
                            bytes_done += len(data)
                            if len(completed_chunks) % 4 == 0 or len(completed_chunks) == num_chunks:
                                _persist_state()
                        break
                    except Exception as exc:
                        if "401" in str(exc) or "403" in str(exc):
                            try:
                                _maybe_refresh_url(force=True)
                            except Exception:
                                pass
                        if retry == 4:
                            errors.append(exc)
                            return
                        time.sleep(1.5 * (retry + 1))

        stop_monitor = threading.Event()

        def _monitor() -> None:
            while not stop_monitor.is_set() and not controller.is_stopping:
                now_m = time.monotonic()
                with state_lock:
                    cur_b = bytes_done
                speed_window.append((now_m, cur_b))
                while len(speed_window) > 2 and now_m - speed_window[0][0] > 5.0:
                    speed_window.pop(0)
                dt = max(0.2, speed_window[-1][0] - speed_window[0][0])
                spd = max(0.0, (speed_window[-1][1] - speed_window[0][1]) / dt)
                eta = ((item.size - cur_b) / spd) if spd > 0 else None
                on_progress(
                    DownloadProgress(
                        downloaded=cur_b,
                        total=item.size,
                        speed_bps=spd,
                        eta_seconds=eta,
                        connections=min(connections, max(1, num_chunks - len(completed_chunks))),
                        status="downloading",
                        engine="native",
                    )
                )
                stop_monitor.wait(0.5)

        mon_t = threading.Thread(target=_monitor, daemon=True)
        mon_t.start()
        try:
            with ThreadPoolExecutor(max_workers=min(connections, max(1, len(pending)))) as pool:
                futures = [pool.submit(_worker) for _ in range(min(connections, max(1, len(pending))))]
                for f in futures:
                    f.result()
        finally:
            stop_monitor.set()
            mon_t.join(timeout=2)
            with state_lock:
                _persist_state()

        if controller.is_cancelled:
            raise InterruptedError("Descarga cancelada")
        if controller.is_paused:
            raise InterruptedError("Descarga pausada")
        if errors:
            raise RuntimeError(f"Error en descarga paralela: {errors[0]}")
        if len(completed_chunks) != num_chunks:
            raise RuntimeError("La descarga terminó incompleta")
    finally:
        os.close(fd)

    os.replace(part_path, target_path)
    if state_path.exists():
        state_path.unlink()
    on_progress(
        DownloadProgress(
            downloaded=item.size,
            total=item.size,
            speed_bps=0.0,
            eta_seconds=0.0,
            connections=0,
            status="completed",
            engine="native",
            message="Completado",
        )
    )
    return target_path


def _download_native_single(
    item: ResolvedFile,
    target_path: Path,
    controller: DownloadTaskController,
    on_progress: ProgressCallback,
) -> Path:
    """Fallback single-connection streaming download when total size/ranges are unavailable."""
    part_path = Path(str(target_path) + ".part")
    req = urllib.request.Request(item.download_url, headers={"User-Agent": USER_AGENT})
    downloaded = 0
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=30) as resp, open(part_path, "wb") as out:
        total = item.size or int(resp.headers.get("Content-Length") or 0)
        while not controller.is_stopping:
            buf = resp.read(256 * 1024)
            if not buf:
                break
            out.write(buf)
            downloaded += len(buf)
            elapsed = max(0.1, time.monotonic() - t0)
            spd = downloaded / elapsed
            eta = ((total - downloaded) / spd) if total > downloaded and spd > 0 else None
            on_progress(
                DownloadProgress(
                    downloaded=downloaded,
                    total=total or downloaded,
                    speed_bps=spd,
                    eta_seconds=eta,
                    connections=1,
                    status="downloading",
                    engine="native",
                )
            )
    if controller.is_cancelled:
        raise InterruptedError("Descarga cancelada")
    if controller.is_paused:
        raise InterruptedError("Descarga pausada")
    os.replace(part_path, target_path)
    on_progress(
        DownloadProgress(
            downloaded=downloaded,
            total=downloaded,
            speed_bps=0.0,
            eta_seconds=0.0,
            connections=0,
            status="completed",
            engine="native",
            message="Completado",
        )
    )
    return target_path
