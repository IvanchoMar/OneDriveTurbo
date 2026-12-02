"""Cross-platform Qt6 (PySide6 / PyQt6) desktop UI for OneDrive Turbo Downloader."""

from pathlib import Path
import sys
from typing import List, Optional

try:
    from PySide6 import QtCore, QtGui, QtWidgets
    Signal = QtCore.Signal
except ImportError:
    from PyQt6 import QtCore, QtGui, QtWidgets  # type: ignore
    Signal = QtCore.pyqtSignal  # type: ignore

from .config import AppConfig, load_config, save_config
from .engine import (
    DownloadProgress,
    DownloadTaskController,
    download_file,
    find_aria2c,
)
from .resolver import ResolvedFile, resolve_url


def format_bytes(num: float) -> str:
    """Format byte counts into readable IEC units."""
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    val = float(max(0.0, num))
    for u in units:
        if val < 1024.0 or u == units[-1]:
            return f"{val:.2f} {u}" if u in ("GiB", "TiB") else f"{val:.1f} {u}"
        val /= 1024.0
    return f"{val:.2f} TiB"


def format_eta(seconds: Optional[float]) -> str:
    """Format ETA seconds into h m s."""
    if seconds is None or seconds < 0:
        return "--"
    s = int(seconds)
    if s == 0:
        return "0s"
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m:02d}m {sec:02d}s"
    if m > 0:
        return f"{m}m {sec:02d}s"
    return f"{sec}s"


class ResolveWorker(QtCore.QObject):
    """Resolve one or more pasted URLs in a background thread."""

    resolved = Signal(str, list)
    failed = Signal(str, str)
    finished = Signal()

    def __init__(self, urls: List[str]) -> None:
        super().__init__()
        self._urls = urls

    @QtCore.Slot()
    def run(self) -> None:
        for url in self._urls:
            try:
                files = resolve_url(url)
                self.resolved.emit(url, files)
            except Exception as exc:
                self.failed.emit(url, str(exc))
        self.finished.emit()


class DownloadWorker(QtCore.QObject):
    """Execute a file download in a background thread and emit Qt progress signals."""

    progress_changed = Signal(object)
    completed = Signal(str)
    stopped = Signal(str, str)  # status ('paused'|'cancelled'|'error'), message

    def __init__(
        self,
        item: ResolvedFile,
        dest_dir: str,
        connections: int,
        engine_pref: str,
        controller: DownloadTaskController,
    ) -> None:
        super().__init__()
        self._item = item
        self._dest_dir = dest_dir
        self._connections = connections
        self._engine_pref = engine_pref
        self._controller = controller

    @QtCore.Slot()
    def run(self) -> None:
        try:
            final_path = download_file(
                self._item,
                self._dest_dir,
                self._connections,
                self._engine_pref,
                self._controller,
                lambda p: self.progress_changed.emit(p),
            )
            self.completed.emit(str(final_path))
        except InterruptedError as exc:
            status = "cancelled" if self._controller.is_cancelled else "paused"
            self.stopped.emit(status, str(exc))
        except Exception as exc:
            self.stopped.emit("error", str(exc))


class DownloadCard(QtWidgets.QFrame):
    """Visual card representing one active, paused, or completed file download."""

    remove_requested = Signal(object)

    def __init__(
        self,
        item: ResolvedFile,
        dest_dir: str,
        connections: int,
        engine_pref: str,
        parent: Optional[QtWidgets.QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.item = item
        self.dest_dir = dest_dir
        self.connections = connections
        self.engine_pref = engine_pref
        self.controller = DownloadTaskController()
        self.state = "queued"  # downloading | paused | completed | cancelled | error
        self._thread: Optional[QtCore.QThread] = None
        self._worker: Optional[DownloadWorker] = None

        self.setObjectName("DownloadCard")
        self.setFrameShape(QtWidgets.QFrame.Shape.StyledPanel)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(6)

        top_row = QtWidgets.QHBoxLayout()
        self.title_lbl = QtWidgets.QLabel(item.relative_path)
        self.title_lbl.setObjectName("CardTitle")
        self.title_lbl.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        self.status_badge = QtWidgets.QLabel("Iniciando...")
        self.status_badge.setObjectName("BadgeInfo")
        top_row.addWidget(self.title_lbl, 1)
        top_row.addWidget(self.status_badge)
        layout.addLayout(top_row)

        self.dest_lbl = QtWidgets.QLabel(f"Guardando en: {Path(dest_dir) / item.relative_path}")
        self.dest_lbl.setObjectName("MutedText")
        layout.addWidget(self.dest_lbl)

        self.progress_bar = QtWidgets.QProgressBar()
        self.progress_bar.setRange(0, 1000)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(10)
        layout.addWidget(self.progress_bar)

        metrics_row = QtWidgets.QHBoxLayout()
        metrics_row.setSpacing(10)
        size_txt = format_bytes(item.size) if item.size > 0 else "Desconocido"

        self.size_metric = self._make_metric_box("Peso descargado", f"0 B / {size_txt} (0.0%)")
        self.speed_metric = self._make_metric_box("Velocidad", "0.0 MiB/s (0 Mbps)")
        self.eta_metric = self._make_metric_box("Tiempo estimado", "--")
        metrics_row.addWidget(self.size_metric[0], 2)
        metrics_row.addWidget(self.speed_metric[0], 1)
        metrics_row.addWidget(self.eta_metric[0], 1)
        layout.addLayout(metrics_row)

        bottom_row = QtWidgets.QHBoxLayout()
        self.stats_lbl = QtWidgets.QLabel("Preparando descarga...")
        self.stats_lbl.setObjectName("MutedText")

        self.pause_btn = QtWidgets.QPushButton("Pausar")
        self.pause_btn.clicked.connect(self.toggle_pause)
        self.cancel_btn = QtWidgets.QPushButton("Cancelar")
        self.cancel_btn.clicked.connect(self.cancel_or_remove)

        bottom_row.addWidget(self.stats_lbl, 1)
        bottom_row.addWidget(self.pause_btn)
        bottom_row.addWidget(self.cancel_btn)
        layout.addLayout(bottom_row)

        self.last_downloaded = 0
        self.last_total = item.size
        self.last_speed_bps = 0.0
        self.last_eta_seconds: Optional[float] = None
        self.start()

    @staticmethod
    def _make_metric_box(title: str, initial_val: str) -> tuple:
        box = QtWidgets.QFrame()
        box.setObjectName("MetricBox")
        v = QtWidgets.QVBoxLayout(box)
        v.setContentsMargins(10, 6, 10, 6)
        v.setSpacing(2)
        t_lbl = QtWidgets.QLabel(title)
        t_lbl.setObjectName("MetricTitle")
        val_lbl = QtWidgets.QLabel(initial_val)
        val_lbl.setObjectName("MetricValue")
        v.addWidget(t_lbl)
        v.addWidget(val_lbl)
        return box, val_lbl

    def start(self) -> None:
        if self._thread is not None and self._thread.isRunning():
            return
        self.controller = DownloadTaskController()
        self.state = "downloading"
        self.pause_btn.setEnabled(True)
        self.pause_btn.setText("Pausar")
        self.cancel_btn.setText("Cancelar")
        self._set_badge("Descargando", "BadgeInfo")

        thread = QtCore.QThread(self)
        worker = DownloadWorker(
            self.item,
            self.dest_dir,
            self.connections,
            self.engine_pref,
            self.controller,
        )
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress_changed.connect(self._on_progress)
        worker.completed.connect(self._on_completed)
        worker.stopped.connect(self._on_stopped)
        worker.completed.connect(thread.quit)
        worker.stopped.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        self._thread = thread
        self._worker = worker
        thread.start()

    def toggle_pause(self) -> None:
        if self.state == "downloading":
            self.pause_btn.setEnabled(False)
            self.pause_btn.setText("Pausando...")
            self.controller.pause()
        elif self.state in ("paused", "error"):
            self.start()

    def cancel_or_remove(self) -> None:
        if self.state == "downloading":
            self.cancel_btn.setEnabled(False)
            self.pause_btn.setEnabled(False)
            self.controller.cancel()
        else:
            self.remove_requested.emit(self)

    def stop_for_exit(self) -> None:
        if self.state == "downloading":
            self.controller.pause()
        if self._thread is not None and self._thread.isRunning():
            self._thread.quit()
            self._thread.wait(3000)

    def _set_badge(self, text: str, obj_name: str) -> None:
        self.status_badge.setText(text)
        self.status_badge.setObjectName(obj_name)
        self.status_badge.style().unpolish(self.status_badge)
        self.status_badge.style().polish(self.status_badge)

    progress_updated = Signal()

    @QtCore.Slot(object)
    def _on_progress(self, prog: DownloadProgress) -> None:
        total = prog.total or self.item.size
        pct = int((prog.downloaded / total) * 1000) if total > 0 else 0
        self.progress_bar.setValue(max(0, min(1000, pct)))
        pct_str = f"{(prog.downloaded / total) * 100:.1f}%" if total > 0 else "--%"
        mbps = (prog.speed_bps * 8) / 1_000_000
        mib_s = prog.speed_bps / (1024 * 1024)

        self.last_downloaded = prog.downloaded
        self.last_total = total
        self.last_speed_bps = prog.speed_bps
        self.last_eta_seconds = prog.eta_seconds

        self.size_metric[1].setText(f"{format_bytes(prog.downloaded)} / {format_bytes(total)} ({pct_str})")
        self.speed_metric[1].setText(f"{mib_s:.1f} MiB/s ({mbps:.0f} Mbps)")
        self.eta_metric[1].setText(format_eta(prog.eta_seconds))
        self.stats_lbl.setText(f"Motor: {prog.engine}  ·  Conexiones activas: {prog.connections}")

        if prog.status == "refreshing":
            self._set_badge(prog.message or "Renovando token...", "BadgeWarn")
        elif prog.status == "downloading":
            self._set_badge("Descargando", "BadgeInfo")
        self.progress_updated.emit()

    @QtCore.Slot(str)
    def _on_completed(self, final_path: str) -> None:
        self.state = "completed"
        self.progress_bar.setValue(1000)
        self._set_badge("Completado", "BadgeOk")
        self.pause_btn.setVisible(False)
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.setText("Quitar")
        size = self.item.size or (Path(final_path).stat().st_size if Path(final_path).exists() else 0)
        self.last_downloaded = size
        self.last_total = size
        self.last_speed_bps = 0.0
        self.last_eta_seconds = 0.0
        self.size_metric[1].setText(f"{format_bytes(size)} / {format_bytes(size)} (100.0%)")
        self.speed_metric[1].setText("0.0 MiB/s (Finalizado)")
        self.eta_metric[1].setText("0s")
        self.stats_lbl.setText("Descarga finalizada correctamente")
        self.progress_updated.emit()

    @QtCore.Slot(str, str)
    def _on_stopped(self, status: str, message: str) -> None:
        self.state = status
        self.last_speed_bps = 0.0
        self.speed_metric[1].setText("0.0 MiB/s")
        self.eta_metric[1].setText("--")
        if status == "paused":
            self._set_badge("Pausado", "BadgeWarn")
            self.pause_btn.setEnabled(True)
            self.pause_btn.setText("Reanudar")
            self.cancel_btn.setEnabled(True)
            self.cancel_btn.setText("Quitar")
            self.stats_lbl.setText("Descarga pausada (se reanudará desde el último punto guardado)")
        elif status == "cancelled":
            self._set_badge("Cancelado", "BadgeErr")
            self.pause_btn.setVisible(False)
            self.cancel_btn.setEnabled(True)
            self.cancel_btn.setText("Quitar")
            self.stats_lbl.setText("Descarga cancelada")
        else:
            self._set_badge("Error", "BadgeErr")
            self.pause_btn.setEnabled(True)
            self.pause_btn.setText("Reintentar")
            self.cancel_btn.setEnabled(True)
            self.cancel_btn.setText("Quitar")
            self.stats_lbl.setText(f"Error: {message}")
        self.progress_updated.emit()


STYLESHEET = """
QMainWindow, QWidget#Central {
    background-color: #11161f;
    color: #e6edf3;
    font-family: "Segoe UI", "Noto Sans", "Inter", sans-serif;
    font-size: 13px;
}
QFrame#Panel, QFrame#DownloadCard {
    background-color: #18202c;
    border: 1px solid #283345;
    border-radius: 10px;
}
QFrame#MetricBox {
    background-color: #111722;
    border: 1px solid #232e40;
    border-radius: 7px;
}
QLabel#MetricTitle {
    color: #7f91ab;
    font-size: 11px;
    font-weight: 600;
}
QLabel#MetricValue {
    color: #f0f6fc;
    font-size: 13px;
    font-weight: 700;
}
QLabel#HeaderTitle {
    font-size: 20px;
    font-weight: 700;
    color: #ffffff;
}
QLabel#CardTitle {
    font-size: 14px;
    font-weight: 600;
    color: #f0f6fc;
}
QLabel#MutedText {
    color: #8b9bb4;
    font-size: 12px;
}
QLabel#StatsText {
    color: #b7c5d9;
    font-size: 12px;
}
QLabel#BadgeInfo, QLabel#BadgeOk, QLabel#BadgeWarn, QLabel#BadgeErr {
    padding: 3px 9px;
    border-radius: 10px;
    font-size: 11px;
    font-weight: 600;
}
QLabel#BadgeInfo { background-color: #1d3b5c; color: #7cc4ff; }
QLabel#BadgeOk   { background-color: #16442c; color: #6ee7a8; }
QLabel#BadgeWarn { background-color: #4b3915; color: #f6c453; }
QLabel#BadgeErr  { background-color: #4f1d24; color: #ff8a96; }
QPlainTextEdit, QLineEdit, QComboBox {
    background-color: #0e131b;
    color: #e6edf3;
    border: 1px solid #2d3a4f;
    border-radius: 7px;
    padding: 7px 10px;
}
QPlainTextEdit:focus, QLineEdit:focus, QComboBox:focus {
    border-color: #3b82f6;
}
QPushButton {
    background-color: #232f42;
    color: #e6edf3;
    border: 1px solid #33425c;
    border-radius: 7px;
    padding: 7px 14px;
    font-weight: 600;
}
QPushButton:hover { background-color: #2c3b52; }
QPushButton:disabled { color: #6a788e; background-color: #1a2230; }
QPushButton#PrimaryBtn {
    background-color: #2563eb;
    border-color: #3b82f6;
    color: #ffffff;
    padding: 9px 18px;
}
QPushButton#PrimaryBtn:hover { background-color: #1d4ed8; }
QProgressBar {
    background-color: #0e131b;
    border: none;
    border-radius: 5px;
}
QProgressBar::chunk {
    background-color: #3b82f6;
    border-radius: 5px;
}
QScrollArea {
    border: none;
    background-color: transparent;
}
"""


class MainWindow(QtWidgets.QMainWindow):
    """Main application window."""

    def __init__(self) -> None:
        super().__init__()
        self.config: AppConfig = load_config()
        self.cards: List[DownloadCard] = []
        self._resolve_thread: Optional[QtCore.QThread] = None

        self.setWindowTitle("OneDrive Turbo Downloader")
        self.resize(900, 680)
        self.setStyleSheet(STYLESHEET)

        central = QtWidgets.QWidget()
        central.setObjectName("Central")
        self.setCentralWidget(central)
        root = QtWidgets.QVBoxLayout(central)
        root.setContentsMargins(18, 18, 18, 18)
        root.setSpacing(14)

        # Header
        header = QtWidgets.QHBoxLayout()
        title_box = QtWidgets.QVBoxLayout()
        title_lbl = QtWidgets.QLabel("OneDrive Turbo Downloader")
        title_lbl.setObjectName("HeaderTitle")
        sub_lbl = QtWidgets.QLabel(
            "Descarga archivos y carpetas de OneDrive a máxima velocidad con renovación automática de enlaces."
        )
        sub_lbl.setObjectName("MutedText")
        title_box.addWidget(title_lbl)
        title_box.addWidget(sub_lbl)

        aria_path = find_aria2c()
        engine_badge = QtWidgets.QLabel(
            "Motor: aria2c + Nativo" if aria_path else "Motor: Turbo Nativo (16 hilos)"
        )
        engine_badge.setObjectName("BadgeOk" if aria_path else "BadgeInfo")
        header.addLayout(title_box, 1)
        header.addWidget(engine_badge, 0, QtCore.Qt.AlignmentFlag.AlignTop)
        root.addLayout(header)

        # Input & Settings Panel
        panel = QtWidgets.QFrame()
        panel.setObjectName("Panel")
        p_layout = QtWidgets.QVBoxLayout(panel)
        p_layout.setContentsMargins(14, 14, 14, 14)
        p_layout.setSpacing(10)

        url_lbl = QtWidgets.QLabel("Pega una o varias URLs de OneDrive (una por línea):")
        url_lbl.setObjectName("CardTitle")
        p_layout.addWidget(url_lbl)

        self.url_input = QtWidgets.QPlainTextEdit()
        self.url_input.setPlaceholderText(
            "https://1drv.ms/...\nhttps://onedrive.live.com/..."
        )
        self.url_input.setFixedHeight(84)
        p_layout.addWidget(self.url_input)

        # Save path row
        path_row = QtWidgets.QHBoxLayout()
        path_lbl = QtWidgets.QLabel("Guardar en:")
        self.path_edit = QtWidgets.QLineEdit(self.config.download_dir)
        self.path_edit.editingFinished.connect(self._on_path_edited)
        browse_btn = QtWidgets.QPushButton("Cambiar carpeta...")
        browse_btn.clicked.connect(self._choose_directory)
        open_btn = QtWidgets.QPushButton("Abrir")
        open_btn.clicked.connect(self._open_directory)
        path_row.addWidget(path_lbl)
        path_row.addWidget(self.path_edit, 1)
        path_row.addWidget(browse_btn)
        path_row.addWidget(open_btn)
        p_layout.addLayout(path_row)

        # Controls row
        ctrl_row = QtWidgets.QHBoxLayout()
        paste_btn = QtWidgets.QPushButton("Pegar URL")
        paste_btn.clicked.connect(self._paste_clipboard)
        clear_btn = QtWidgets.QPushButton("Limpiar")
        clear_btn.clicked.connect(self.url_input.clear)

        conn_lbl = QtWidgets.QLabel("Conexiones:")
        self.conn_combo = QtWidgets.QComboBox()
        for c in (4, 8, 16, 24, 32):
            self.conn_combo.addItem(f"{c} hilos", c)
        idx = self.conn_combo.findData(self.config.connections)
        self.conn_combo.setCurrentIndex(idx if idx >= 0 else 2)
        self.conn_combo.currentIndexChanged.connect(self._save_prefs)

        eng_lbl = QtWidgets.QLabel("Motor:")
        self.eng_combo = QtWidgets.QComboBox()
        self.eng_combo.addItem("Auto (Recomendado)", "auto")
        self.eng_combo.addItem("Nativo Python", "native")
        if aria_path:
            self.eng_combo.addItem("aria2c", "aria2c")
        eidx = self.eng_combo.findData(self.config.engine)
        self.eng_combo.setCurrentIndex(eidx if eidx >= 0 else 0)
        self.eng_combo.currentIndexChanged.connect(self._save_prefs)

        self.download_btn = QtWidgets.QPushButton("Descargar ahora")
        self.download_btn.setObjectName("PrimaryBtn")
        self.download_btn.clicked.connect(self._start_from_input)

        ctrl_row.addWidget(paste_btn)
        ctrl_row.addWidget(clear_btn)
        ctrl_row.addStretch(1)
        ctrl_row.addWidget(conn_lbl)
        ctrl_row.addWidget(self.conn_combo)
        ctrl_row.addWidget(eng_lbl)
        ctrl_row.addWidget(self.eng_combo)
        ctrl_row.addWidget(self.download_btn)
        p_layout.addLayout(ctrl_row)
        root.addWidget(panel)

        # Downloads queue area
        queue_hdr = QtWidgets.QHBoxLayout()
        queue_lbl = QtWidgets.QLabel("Descargas")
        queue_lbl.setObjectName("CardTitle")
        self.global_summary_lbl = QtWidgets.QLabel("Sin descargas activas")
        self.global_summary_lbl.setObjectName("MutedText")
        queue_hdr.addWidget(queue_lbl)
        queue_hdr.addStretch(1)
        queue_hdr.addWidget(self.global_summary_lbl)
        root.addLayout(queue_hdr)

        self.scroll = QtWidgets.QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.cards_container = QtWidgets.QWidget()
        self.cards_layout = QtWidgets.QVBoxLayout(self.cards_container)
        self.cards_layout.setContentsMargins(0, 0, 0, 0)
        self.cards_layout.setSpacing(10)
        self.cards_layout.addStretch(1)
        self.scroll.setWidget(self.cards_container)
        root.addWidget(self.scroll, 1)

        self.status_lbl = QtWidgets.QLabel("Listo. Pega un enlace de OneDrive y elige la carpeta de destino.")
        self.status_lbl.setObjectName("MutedText")
        root.addWidget(self.status_lbl)

    def _paste_clipboard(self) -> None:
        text = QtWidgets.QApplication.clipboard().text().strip()
        if not text:
            return
        cur = self.url_input.toPlainText().strip()
        self.url_input.setPlainText(f"{cur}\n{text}" if cur else text)

    def _choose_directory(self) -> None:
        selected = QtWidgets.QFileDialog.getExistingDirectory(
            self,
            "Seleccionar carpeta de guardado",
            self.path_edit.text().strip() or self.config.download_dir,
        )
        if selected:
            self.path_edit.setText(selected)
            self._save_prefs()

    def _on_path_edited(self) -> None:
        self._save_prefs()

    def _open_directory(self) -> None:
        path = Path(self.path_edit.text().strip() or self.config.download_dir)
        path.mkdir(parents=True, exist_ok=True)
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(path)))

    def _save_prefs(self) -> None:
        dest = self.path_edit.text().strip()
        if dest:
            self.config.download_dir = dest
        self.config.connections = int(self.conn_combo.currentData() or 16)
        self.config.engine = str(self.eng_combo.currentData() or "auto")
        save_config(self.config)

    def _start_from_input(self) -> None:
        raw_lines = [line.strip() for line in self.url_input.toPlainText().splitlines()]
        urls = [u for u in raw_lines if u]
        if not urls:
            self.status_lbl.setText("Pega al menos una URL válida antes de descargar.")
            return

        dest = self.path_edit.text().strip()
        if not dest:
            self.status_lbl.setText("Elige una carpeta de guardado válida.")
            return

        Path(dest).mkdir(parents=True, exist_ok=True)
        self._save_prefs()
        self.download_btn.setEnabled(False)
        self.status_lbl.setText(f"Resolviendo {len(urls)} enlace(s)...")

        thread = QtCore.QThread(self)
        worker = ResolveWorker(urls)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.resolved.connect(self._on_url_resolved)
        worker.failed.connect(self._on_url_failed)
        worker.finished.connect(self._on_resolve_finished)
        worker.finished.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        self._resolve_thread = thread
        self._resolve_worker = worker
        thread.start()

    @QtCore.Slot(str, list)
    def _on_url_resolved(self, url: str, files: list) -> None:
        dest = self.path_edit.text().strip()
        conns = int(self.conn_combo.currentData() or 16)
        eng = str(self.eng_combo.currentData() or "auto")
        for f in files:
            card = DownloadCard(f, dest, conns, eng)
            card.remove_requested.connect(self._remove_card)
            card.progress_updated.connect(self._update_global_summary)
            self.cards.append(card)
            self.cards_layout.insertWidget(self.cards_layout.count() - 1, card)
        self._update_global_summary()
        self.status_lbl.setText(f"Iniciados {len(files)} archivo(s) desde {url}")

    @QtCore.Slot(str, str)
    def _on_url_failed(self, url: str, err: str) -> None:
        self.status_lbl.setText(f"Error al resolver {url}: {err}")
        QtWidgets.QMessageBox.warning(self, "Error de enlace", f"No se pudo resolver:\n{url}\n\n{err}")

    @QtCore.Slot()
    def _on_resolve_finished(self) -> None:
        self.download_btn.setEnabled(True)
        self.url_input.clear()

    def _remove_card(self, card: DownloadCard) -> None:
        if card in self.cards:
            self.cards.remove(card)
        self.cards_layout.removeWidget(card)
        card.deleteLater()
        self._update_global_summary()

    def _update_global_summary(self) -> None:
        if not self.cards:
            self.global_summary_lbl.setText("Sin descargas activas")
            return
        total_dl = sum(c.last_downloaded for c in self.cards)
        total_sz = sum(c.last_total for c in self.cards)
        total_spd = sum(c.last_speed_bps for c in self.cards if c.state == "downloading")
        etas = [
            c.last_eta_seconds
            for c in self.cards
            if c.state == "downloading" and c.last_eta_seconds is not None
        ]
        max_eta = max(etas) if etas else None
        mib_s = total_spd / (1024 * 1024)
        mbps = (total_spd * 8) / 1_000_000
        pct = f"{(total_dl / total_sz) * 100:.1f}%" if total_sz > 0 else "--%"
        self.global_summary_lbl.setText(
            f"Total: {format_bytes(total_dl)} / {format_bytes(total_sz)} ({pct})  ·  "
            f"Velocidad: {mib_s:.1f} MiB/s ({mbps:.0f} Mbps)  ·  "
            f"ETA: {format_eta(max_eta)}"
        )

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        for card in self.cards:
            card.stop_for_exit()
        super().closeEvent(event)


def run_gui() -> int:
    """Launch the Qt6 application."""
    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName("OneDrive Turbo Downloader")
    win = MainWindow()
    win.show()
    return app.exec()
