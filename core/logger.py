"""
Unified Logging and Rich Console UI for Google Workspace Migration Suite.
"""

from datetime import datetime
import logging
from pathlib import Path
import sys
from typing import Optional

from rich.console import Console
from rich.logging import RichHandler

from collections import deque

console = Console()
_logger_initialized = False
_recent_logs: deque = deque(maxlen=200)


class InMemoryLogHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = self.format(record)
            _recent_logs.append({
                "timestamp": datetime.fromtimestamp(record.created).strftime("%H:%M:%S"),
                "level": record.levelname,
                "name": record.name,
                "message": record.getMessage(),
                "formatted": msg
            })
        except Exception:
            pass


def get_recent_logs(limit: int = 50):
    """Returns the most recent in-memory log entries."""
    logs = list(_recent_logs)
    return logs[-limit:] if limit > 0 else logs


def setup_logger(log_dir: str = "logs", log_level: str = "INFO") -> logging.Logger:
    """Configures file, console, and in-memory loggers."""
    global _logger_initialized
    logger = logging.getLogger("gws_migrator")

    if _logger_initialized:
        return logger

    numeric_level = getattr(logging, log_level.upper(), logging.INFO) if isinstance(log_level, str) else log_level
    logger.setLevel(numeric_level)

    # Ensure log directory exists
    log_path = Path(log_dir)
    log_path.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_filename = log_path / f"migration_{timestamp}.log"

    # File Handler - detailed
    file_handler = logging.FileHandler(log_filename, encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_format = logging.Formatter(
        "[%(asctime)s] [%(levelname)s] [%(name)s:%(funcName)s:%(lineno)d] %(message)s"
    )
    file_handler.setFormatter(file_format)
    logger.addHandler(file_handler)

    # In-Memory Handler for live Web UI terminal
    mem_handler = InMemoryLogHandler()
    mem_handler.setLevel(logging.INFO)
    mem_handler.setFormatter(logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s", datefmt="%H:%M:%S"))
    logger.addHandler(mem_handler)

    # Rich Console Handler - clean formatting
    rich_handler = RichHandler(
        console=console,
        show_time=True,
        show_path=False,
        rich_tracebacks=True,
        markup=True,
    )
    rich_handler.setLevel(numeric_level)
    logger.addHandler(rich_handler)

    _logger_initialized = True
    logger.info(f"Logging initialized. Audit log file: [bold cyan]{log_filename}[/bold cyan]")
    return logger


def get_logger() -> logging.Logger:
    """Returns the application logger."""
    return logging.getLogger("gws_migrator")
