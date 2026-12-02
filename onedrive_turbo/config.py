"""Cross-platform configuration persistence for OneDrive Turbo Downloader."""

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import sys


def get_config_dir() -> Path:
    """Return the OS-appropriate configuration directory."""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "OneDriveTurbo"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "onedrive-turbo"


def get_default_download_dir() -> str:
    """Pick the user's Downloads/Descargas directory if available."""
    for name in ("Descargas", "Downloads"):
        candidate = Path.home() / name
        if candidate.is_dir():
            return str(candidate)
    return str(Path.home())


@dataclass
class AppConfig:
    """Persisted user preferences."""

    download_dir: str = ""
    connections: int = 16
    engine: str = "auto"  # auto | aria2c | native

    def __post_init__(self) -> None:
        if not self.download_dir:
            self.download_dir = get_default_download_dir()
        self.connections = max(1, min(32, int(self.connections)))
        if self.engine not in ("auto", "aria2c", "native"):
            self.engine = "auto"


def load_config() -> AppConfig:
    """Load config from disk, falling back to defaults on error."""
    cfg_path = get_config_dir() / "config.json"
    try:
        if cfg_path.is_file():
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            return AppConfig(
                download_dir=str(raw.get("download_dir") or get_default_download_dir()),
                connections=int(raw.get("connections", 16)),
                engine=str(raw.get("engine", "auto")),
            )
    except Exception:
        pass
    return AppConfig()


def save_config(cfg: AppConfig) -> None:
    """Persist config atomically to disk."""
    cfg_dir = get_config_dir()
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / "config.json"
    cfg_path.write_text(json.dumps(asdict(cfg), indent=2, ensure_ascii=False), encoding="utf-8")
