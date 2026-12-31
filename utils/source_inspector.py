"""
Source Data Inspector: Scans Google Workspace source accounts to calculate
total data volume (bytes) and object counts (Drive files, Contacts, Calendar events, Emails)
to know exactly what is at the source and what is left to be transferred.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
import time
from typing import Any, Dict, List, Optional

from core.auth import GoogleAuthManager
from core.config import AppConfig
from core.db import MigrationDB
from core.logger import get_logger

logger = get_logger()


def inspect_single_user_source(
    user_email: str,
    auth: GoogleAuthManager,
    db: Optional[MigrationDB] = None,
    inspect_drive: bool = True,
    inspect_contacts: bool = True,
    inspect_calendar: bool = True,
    inspect_mail: bool = False,
    inspect_chat: bool = False,
) -> Dict[str, Any]:
    """Inspects a single user's source data volume and item counts across enabled services."""
    email_clean = user_email.strip().lower()
    res = {
        "source_user": email_clean,
        "drive_files": 0,
        "drive_bytes": 0,
        "contacts": 0,
        "calendar_events": 0,
        "emails": 0,
        "email_bytes": 0,
        "chat_spaces": 0,
        "total_items": 0,
        "total_bytes": 0,
        "errors": {},
    }

    # 1. Google Drive
    if inspect_drive:
        try:
            drive_svc = auth.get_source_service("drive", "v3", email_clean)
            # Usage in drive
            try:
                about = drive_svc.about().get(fields="storageQuota").execute()
                sq = about.get("storageQuota", {})
                res["drive_bytes"] = int(sq.get("usageInDrive", 0) or 0)
            except Exception as e:
                logger.debug(f"[{email_clean}] storageQuota lookup warning: {e}")

            # Owned files count and fallback byte sum
            query = "trashed = false and 'me' in owners and mimeType != 'application/vnd.google-apps.folder' and mimeType != 'application/vnd.google-apps.shortcut'"
            page_token = None
            files_count = 0
            computed_bytes = 0
            while True:
                resp = drive_svc.files().list(
                    q=query,
                    spaces="drive",
                    fields="nextPageToken, files(id, size)",
                    pageSize=1000,
                    pageToken=page_token,
                ).execute()
                files = resp.get("files", [])
                files_count += len(files)
                for f in files:
                    computed_bytes += int(f.get("size", 0) or 0)
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break

            res["drive_files"] = files_count
            if res["drive_bytes"] == 0 and computed_bytes > 0:
                res["drive_bytes"] = computed_bytes

        except Exception as e:
            res["errors"]["drive"] = str(e)
            logger.warning(f"[{email_clean}] Failed to inspect Drive source: {e}")

    # 2. Contacts (People API)
    if inspect_contacts:
        try:
            people_svc = auth.get_source_service("people", "v1", email_clean)
            c_res = people_svc.people().connections().list(
                resourceName="people/me",
                pageSize=1,
                personFields="names",
            ).execute()
            contacts_count = int(c_res.get("totalItems", 0) or c_res.get("totalPeople", 0) or 0)

            # Also check Other contacts if authorized
            try:
                if hasattr(auth, "get_source_other_contacts_service"):
                    o_svc = auth.get_source_other_contacts_service(email_clean)
                else:
                    o_creds = auth.get_source_credentials(
                        email_clean,
                        scopes=["https://www.googleapis.com/auth/contacts.other.readonly"]
                    )
                    from googleapiclient.discovery import build
                    o_svc = build("people", "v1", credentials=o_creds, cache_discovery=False)
                if o_svc:
                    o_res = o_svc.otherContacts().list(pageSize=1, readMask="metadata").execute()
                    other_count = int(o_res.get("totalSize", 0) or 0)
                    contacts_count += other_count
            except Exception:
                pass

            res["contacts"] = contacts_count
        except Exception as e:
            res["errors"]["contacts"] = str(e)
            logger.warning(f"[{email_clean}] Failed to inspect Contacts source: {e}")

    # 3. Calendar API
    if inspect_calendar:
        try:
            cal_svc = auth.get_source_service("calendar", "v3", email_clean)
            events_count = 0
            page_token = None
            while True:
                cal_res = cal_svc.events().list(
                    calendarId="primary",
                    maxResults=2500,
                    singleEvents=False,
                    pageToken=page_token,
                    fields="nextPageToken, items(id)",
                ).execute()
                items = cal_res.get("items", [])
                events_count += len(items)
                page_token = cal_res.get("nextPageToken")
                if not page_token:
                    break
            res["calendar_events"] = events_count
        except Exception as e:
            res["errors"]["calendar"] = str(e)
            logger.warning(f"[{email_clean}] Failed to inspect Calendar source: {e}")

    # 4. Gmail (Optional if enabled)
    if inspect_mail:
        try:
            mail_svc = auth.get_source_service("gmail", "v1", email_clean)
            profile = mail_svc.users().getProfile(userId="me").execute()
            res["emails"] = int(profile.get("messagesTotal", 0) or 0)
        except Exception as e:
            res["errors"]["mail"] = str(e)

    # 5. Google Chat Spaces (Best-effort when enabled)
    if inspect_chat:
        try:
            chat_svc = auth.get_source_chat_service(email_clean, include_memberships=False)
            sp_count = 0
            page_token = None
            while True:
                sp_res = chat_svc.spaces().list(pageSize=100, pageToken=page_token).execute()
                sp_count += len(sp_res.get("spaces", []))
                page_token = sp_res.get("nextPageToken")
                if not page_token:
                    break
            res["chat_spaces"] = sp_count
        except Exception as e:
            res["errors"]["chat"] = str(e)

    res["total_items"] = res["drive_files"] + res["contacts"] + res["calendar_events"] + res["emails"]
    res["total_bytes"] = res["drive_bytes"] + res["email_bytes"]

    # Persist in DB if provided
    if db:
        db.set_user_discovered_totals(
            source_user=email_clean,
            drive_files=res["drive_files"],
            drive_bytes=res["drive_bytes"],
            contacts_count=res["contacts"],
            calendar_count=res["calendar_events"],
            email_count=res["emails"],
            email_bytes=res["email_bytes"],
            chat_spaces_count=res["chat_spaces"] if inspect_chat else None,
        )

    return res


def inspect_all_source_users(
    config: AppConfig,
    auth: GoogleAuthManager,
    db: MigrationDB,
    user_list: Optional[List[str]] = None,
    max_workers: int = 6,
) -> Dict[str, Any]:
    """Inspects all configured users in parallel and persists source sizes & item totals."""
    t0 = time.time()
    if not user_list:
        db_users = db.get_all_users_list()
        user_list = [u["source_user"] for u in db_users]

    if not user_list:
        return {"users": [], "totals": {}, "duration_seconds": 0}

    logger.info(f"Inspecting source data size and objects across {len(user_list)} accounts with {max_workers} threads...")

    inspect_drive = bool(config.drive.enabled)
    inspect_contacts = bool(config.contacts.enabled)
    inspect_calendar = bool(config.calendar.enabled)
    inspect_mail = bool(config.mail.enabled)

    results = []
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(
                inspect_single_user_source,
                u,
                auth,
                db,
                inspect_drive,
                inspect_contacts,
                inspect_calendar,
                inspect_mail,
            ): u
            for u in user_list
        }
        for fut in as_completed(futures):
            try:
                res = fut.result()
                results.append(res)
            except Exception as e:
                u_err = futures[fut]
                logger.error(f"Error inspecting source for {u_err}: {e}")

    total_drive_files = sum(r["drive_files"] for r in results)
    total_drive_bytes = sum(r["drive_bytes"] for r in results)
    total_contacts = sum(r["contacts"] for r in results)
    total_calendar = sum(r["calendar_events"] for r in results)
    total_emails = sum(r["emails"] for r in results)
    total_items = sum(r["total_items"] for r in results)
    total_bytes = sum(r["total_bytes"] for r in results)

    elapsed = round(time.time() - t0, 2)
    logger.info(
        f"Source data inspection complete in {elapsed}s: "
        f"{len(results)} accounts | {total_items} items | {total_bytes / (1024**3):.2f} GB"
    )

    return {
        "users": results,
        "totals": {
            "source_drive_files": total_drive_files,
            "source_drive_bytes": total_drive_bytes,
            "source_contacts": total_contacts,
            "source_calendar_events": total_calendar,
            "source_emails": total_emails,
            "source_total_items": total_items,
            "source_total_bytes": total_bytes,
        },
        "duration_seconds": elapsed,
    }
