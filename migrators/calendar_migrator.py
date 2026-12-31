"""
Google Calendar Migrator Engine.
Migrates events, recurrences, reminders, and meeting metadata
via the Google Calendar API v3 without triggering notification spam.
"""

from typing import Any, Dict, List, Optional
from googleapiclient.errors import HttpError
from core.auth import GoogleAuthManager
from core.config import AppConfig
from core.db import MigrationDB
from core.logger import get_logger
from core.rate_limiter import execute_with_backoff
from core.pause_manager import is_migration_paused


class CalendarMigrator:
    """Migrates Calendar events for a user pair."""

    def __init__(
        self,
        source_user: str,
        target_user: str,
        auth_manager: GoogleAuthManager,
        db: MigrationDB,
        config: AppConfig,
    ):
        self.source_user = source_user
        self.target_user = target_user
        self.auth_manager = auth_manager
        self.db = db
        self.config = config
        self.logger = get_logger()

        self.source_cal = self.auth_manager.get_source_service("calendar", "v3", self.source_user)
        self.target_cal = self.auth_manager.get_dest_service("calendar", "v3", self.target_user)

    def list_all_source_events(self) -> List[Dict[str, Any]]:
        """Paginates through all events on source primary calendar."""
        events: List[Dict[str, Any]] = []
        page_token = None

        while True:
            req = self.source_cal.events().list(
                calendarId="primary",
                maxResults=2500,
                pageToken=page_token,
                singleEvents=False,  # Keep recurrence rules intact
                showDeleted=False,
            )
            resp = execute_with_backoff(req, max_retries=self.config.max_retries)
            items = resp.get("items", [])
            for ev in items:
                # Skip cancelled / declined events if needed
                if ev.get("status") != "cancelled":
                    events.append(ev)

            page_token = resp.get("nextPageToken")
            if not page_token:
                break

        return events

    def _sanitize_event(self, event: Dict[str, Any]) -> Dict[str, Any]:
        """Cleans read-only metadata fields from event before importing."""
        clean = dict(event)
        read_only_keys = [
            "kind",
            "etag",
            "htmlLink",
            "created",
            "updated",
            "creator",
            "organizer",
        ]
        for k in read_only_keys:
            clean.pop(k, None)

        return clean

    def migrate_single_event(self, event: Dict[str, Any]) -> bool:
        """Imports an event into target primary calendar."""
        event_id = event.get("id", "")
        if not event_id:
            return True

        if self.db.is_calendar_event_migrated(self.source_user, event_id):
            return True

        summary = event.get("summary", "No Title")
        start_time = (
            event.get("start", {}).get("dateTime")
            or event.get("start", {}).get("date")
            or "Unknown"
        )

        try:
            body = self._sanitize_event(event)

            # Use official calendar import_ API which preserves original UID and ID
            try:
                req = self.target_cal.events().import_(
                    calendarId="primary",
                    body=body,
                )
                created = execute_with_backoff(req, max_retries=self.config.max_retries)
                target_id = created.get("id", event_id)
            except HttpError as he:
                # If import fails (e.g. ID conflict), fallback to regular insert without spamming
                body.pop("id", None)
                insert_req = self.target_cal.events().insert(
                    calendarId="primary",
                    body=body,
                    sendUpdates=self.config.calendar.send_updates,
                )
                created = execute_with_backoff(insert_req, max_retries=self.config.max_retries)
                target_id = created.get("id")

            self.db.record_calendar_migration(
                source_user=self.source_user,
                source_event_id=event_id,
                target_event_id=target_id,
                summary=summary[:200],
                start_time=str(start_time),
                status="SUCCESS",
            )
            return True

        except Exception as e:
            self.logger.error(f"Failed to migrate calendar event '{summary}' ({event_id}): {e}")
            self.db.record_calendar_migration(
                source_user=self.source_user,
                source_event_id=event_id,
                target_event_id=None,
                summary=summary[:200],
                start_time=str(start_time),
                status="FAILED",
                error=str(e),
            )
            return False

    def run(self) -> Dict[str, Any]:
        """Executes full Calendar migration for this user."""
        self.logger.info(f"Starting Calendar migration: [cyan]{self.source_user}[/cyan] -> [green]{self.target_user}[/green]")
        self.db.update_user_status(self.source_user, calendar_status="IN_PROGRESS")

        if is_migration_paused(self.source_user):
            self.logger.info(f"[{self.source_user}] ⏸️ Calendar migration paused by operator.")
            self.db.update_user_status(self.source_user, overall_status="PAUSED", calendar_status="PAUSED")
            return {"total": 0, "migrated": 0, "failed": 0, "paused": True}

        all_events = self.list_all_source_events()
        total_events = len(all_events)
        self.logger.info(f"[{self.source_user}] Found {total_events} calendar events to migrate.")
        self.db.set_user_discovered_totals(self.source_user, calendar_count=total_events)

        success_count = 0
        failed_count = 0

        for idx, ev in enumerate(all_events, 1):
            if is_migration_paused(self.source_user):
                self.logger.info(f"[{self.source_user}] ⏸️ Calendar migration paused by operator.")
                self.db.update_user_status(self.source_user, overall_status="PAUSED", calendar_status="PAUSED")
                return {"total": total_events, "migrated": success_count, "failed": failed_count, "paused": True}
            ok = self.migrate_single_event(ev)
            if ok:
                success_count += 1
            else:
                failed_count += 1

        if is_migration_paused(self.source_user):
            final_status = "PAUSED"
        else:
            final_status = "SUCCESS" if failed_count == 0 else "PARTIAL"
        self.db.update_user_status(self.source_user, calendar_status=final_status)
        self.logger.info(
            f"Finished Calendar migration for {self.source_user}: {success_count} succeeded, {failed_count} failed."
        )

        return {"total": total_events, "migrated": success_count, "failed": failed_count}
