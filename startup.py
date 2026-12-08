"""Frozen entry point and startup logging, loaded before app dependencies."""
import logging
import sys
import tempfile
from logging.handlers import RotatingFileHandler
from pathlib import Path

logger = logging.getLogger("biosis.startup")
_log_path = None


def _configure_logging():
    global _log_path
    if logger.handlers:
        return _log_path
    base = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
    wanted = base / "biosis-startup.log"
    logger.setLevel(logging.INFO)
    logger.propagate = False
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    handlers = []
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    for path in (wanted, Path(tempfile.gettempdir()) / "biosis-startup.log"):
        try:
            handlers.append(RotatingFileHandler(path, maxBytes=512 * 1024, backupCount=1, encoding="utf-8"))
        except OSError:
            continue
        _log_path = path
        break
    for handler in handlers:
        handler.setFormatter(formatter)
        logger.addHandler(handler)
        logging.getLogger("uvicorn").addHandler(handler)
    if _log_path != wanted:
        logger.warning("Cannot write startup log beside the application at %s; fallback: %s", wanted, _log_path)
    return _log_path


def _run(entrypoint=None):
    path = _configure_logging()
    try:
        if entrypoint is None:
            from app import main
            entrypoint = main
        entrypoint()
    except Exception as exc:
        logger.exception("Biosis ERP failed")
        location = f"\nStartup log: {path}" if path else "\nStartup log could not be written."
        raise RuntimeError(f"{exc}{location}") from exc


if __name__ == "__main__":
    # Use one module instance for the runner and the logger imported by app.py.
    sys.modules["startup"] = sys.modules[__name__]
    _run()
