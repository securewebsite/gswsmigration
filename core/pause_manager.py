"""
Centralized thread-safe Pause/Resume Manager for Google Workspace Migration Console.
Allows instant cooperative interruption of active migration loops across all workers.
"""

import threading
from typing import Set, Optional

_pause_event = threading.Event()
_paused_users: Set[str] = set()
_lock = threading.Lock()


def is_migration_paused(user: Optional[str] = None) -> bool:
    """Returns True if the global migration pause is active or the specific user is paused."""
    if _pause_event.is_set():
        return True
    if user:
        clean_user = user.strip().lower()
        with _lock:
            return clean_user in _paused_users
    return False


def pause_all() -> None:
    """Activates the global pause flag."""
    _pause_event.set()


def resume_all() -> None:
    """Deactivates the global pause flag and clears individual user pause sets."""
    _pause_event.clear()
    with _lock:
        _paused_users.clear()


def pause_user(user: str) -> None:
    """Pauses a specific user account."""
    if user:
        clean_user = user.strip().lower()
        with _lock:
            _paused_users.add(clean_user)


def unpause_user(user: str) -> None:
    """Unpauses a specific user account."""
    if user:
        clean_user = user.strip().lower()
        with _lock:
            _paused_users.discard(clean_user)
