"""
Gmail Migrator Engine.
Migrates full email histories, labels, and threads using the Gmail API (RFC822 import).
Preserves original sent/received dates, read/unread states, and custom labels.
"""

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED
from pathlib import Path
import threading
from email import message_from_bytes
import email.policy
from typing import Any, Dict, List, Optional, Set, Tuple
from googleapiclient.errors import HttpError
from core.auth import GoogleAuthManager
from core.config import AppConfig
from core.db import MigrationDB
from core.logger import get_logger
from core.rate_limiter import execute_with_backoff
from core.pause_manager import is_migration_paused

# Standard Gmail system labels that can be assigned directly
SYSTEM_LABELS = {
    "INBOX",
    "SENT",
    "UNREAD",
    "STARRED",
    "TRASH",
    "SPAM",
    "DRAFT",
    "IMPORTANT",
}

# File extensions explicitly blocked by Google Workspace Gmail security policy
# Reference: https://support.google.com/mail/answer/6590
BLOCKED_ATTACHMENT_EXTENSIONS = {
    ".ade", ".adp", ".apk", ".appx", ".appxbundle", ".bat", ".cab", ".chm",
    ".cmd", ".com", ".cpl", ".diagcab", ".diagcfg", ".dll", ".dmg", ".ex",
    ".exe", ".hta", ".img", ".ins", ".iso", ".isp", ".jar", ".jse", ".js",
    ".lib", ".lnk", ".mde", ".msc", ".msi", ".msix", ".msixbundle", ".msp",
    ".mst", ".nsh", ".pif", ".ps1", ".scr", ".sct", ".shb", ".sys", ".vb",
    ".vbe", ".vbs", ".vxd", ".wsc", ".wsf", ".wsh", ".xnk", ".svg",
}


class MailMigrator:
    """Handles end-to-end email migration for a specific user pair."""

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

        self.source_gmail = self.auth_manager.get_source_service("gmail", "v1", self.source_user)
        self.target_gmail = self.auth_manager.get_dest_service("gmail", "v1", self.target_user)
        self._thread_local = threading.local()

        self.label_id_map: Dict[str, str] = {}  # source_label_id -> target_label_id

    def _get_services_for_current_thread(self) -> Tuple[Any, Any]:
        """Returns thread-isolated Google API Resource clients to prevent socket buffer corruption in multi-threaded runs."""
        src = getattr(self._thread_local, "source_gmail", None)
        tgt = getattr(self._thread_local, "target_gmail", None)
        if src is None:
            src = self.auth_manager.get_source_service("gmail", "v1", self.source_user)
            self._thread_local.source_gmail = src
        if tgt is None:
            tgt = self.auth_manager.get_dest_service("gmail", "v1", self.target_user)
            self._thread_local.target_gmail = tgt
        return src, tgt

    def sync_labels(self) -> None:
        """Reads source labels and creates corresponding labels on target user."""
        self.logger.info(f"[{self.source_user}] Synchronizing Gmail labels...")

        # Get source labels
        src_labels_req = self.source_gmail.users().labels().list(userId="me")
        src_labels_resp = execute_with_backoff(src_labels_req, max_retries=self.config.max_retries)
        src_labels = src_labels_resp.get("labels", [])

        # Get target labels
        tgt_labels_req = self.target_gmail.users().labels().list(userId="me")
        tgt_labels_resp = execute_with_backoff(tgt_labels_req, max_retries=self.config.max_retries)
        tgt_labels = tgt_labels_resp.get("labels", [])
        tgt_label_name_to_id = {lbl["name"]: lbl["id"] for lbl in tgt_labels}

        for src_lbl in src_labels:
            lbl_id = src_lbl["id"]
            lbl_name = src_lbl["name"]
            lbl_type = src_lbl.get("type", "user")

            if lbl_type == "system" and lbl_name in SYSTEM_LABELS:
                # System labels have identical IDs in target mailbox
                self.label_id_map[lbl_id] = lbl_id
                continue

            # User custom label
            if lbl_name in tgt_label_name_to_id:
                self.label_id_map[lbl_id] = tgt_label_name_to_id[lbl_name]
            else:
                try:
                    create_body = {
                        "name": lbl_name,
                        "labelListVisibility": src_lbl.get("labelListVisibility", "labelShow"),
                        "messageListVisibility": src_lbl.get("messageListVisibility", "show"),
                    }
                    create_req = self.target_gmail.users().labels().create(userId="me", body=create_body)
                    created_resp = execute_with_backoff(create_req, max_retries=self.config.max_retries)
                    self.label_id_map[lbl_id] = created_resp["id"]
                    tgt_label_name_to_id[lbl_name] = created_resp["id"]
                    self.logger.debug(f"Created label '{lbl_name}' on {self.target_user}")
                except Exception as e:
                    self.logger.warning(f"Could not create label '{lbl_name}' on target: {e}")

    def list_all_source_message_ids(self, query: Optional[str] = None) -> List[str]:
        """Retrieves message IDs from source mailbox with pagination, optionally filtered by Gmail query (e.g. after:YYYY/MM/DD)."""
        message_ids: List[str] = []
        page_token = None
        src_service, _ = self._get_services_for_current_thread()

        list_kwargs: Dict[str, Any] = {
            "userId": "me",
            "maxResults": self.config.mail.list_batch_size,
            "includeSpamTrash": True,
        }
        if query:
            list_kwargs["q"] = query

        while True:
            list_kwargs["pageToken"] = page_token
            req = src_service.users().messages().list(**list_kwargs)
            resp = execute_with_backoff(req, max_retries=self.config.max_retries)
            messages = resp.get("messages", [])
            for m in messages:
                message_ids.append(m["id"])

            page_token = resp.get("nextPageToken")
            if not page_token:
                break

        return message_ids

    def migrate_single_message(self, message_id: str) -> bool:
        """Migrates one email from source to target using raw RFC822 import."""
        if self.db.is_email_migrated(self.source_user, message_id):
            return True

        source_gmail, target_gmail = self._get_services_for_current_thread()

        try:
            # 1. Fetch raw email from source
            get_req = source_gmail.users().messages().get(
                userId="me",
                id=message_id,
                format="raw",
            )
            msg_data = execute_with_backoff(get_req, max_retries=self.config.max_retries)
            raw_b64 = msg_data.get("raw")
            if not raw_b64:
                self.logger.warning(f"Message {message_id} returned empty raw content. Skipping.")
                self.db.record_email_migration(self.source_user, message_id, None, "SKIPPED", error="Empty content")
                return False

            source_label_ids = msg_data.get("labelIds", [])
            internal_date = msg_data.get("internalDate")

            # Extract subject for logging & audit
            subject = "No Subject"
            try:
                raw_bytes = base64.urlsafe_b64decode(raw_b64.encode("ASCII"))
                parsed_email = message_from_bytes(raw_bytes, policy=email.policy.default)
                subject = str(parsed_email.get("subject", "No Subject"))[:200]
            except Exception:
                pass

            # 2. Map label IDs
            target_label_ids: List[str] = []
            for sl_id in source_label_ids:
                if sl_id in self.label_id_map:
                    target_label_ids.append(self.label_id_map[sl_id])
                elif sl_id in SYSTEM_LABELS:
                    target_label_ids.append(sl_id)

            # 3. Import into destination mailbox
            import_body = {
                "raw": raw_b64,
                "labelIds": target_label_ids,
            }

            import_req = target_gmail.users().messages().import_(
                userId="me",
                body=import_body,
                internalDateSource="dateHeader" if self.config.mail.preserve_date_header else "receivedTime",
                neverMarkSpam=False,
                processForCalendar=False,
            )
            imported_msg = execute_with_backoff(import_req, max_retries=self.config.max_retries)
            target_msg_id = imported_msg.get("id")

            # 4. Record success in SQLite checkpoint
            self.db.record_email_migration(
                source_user=self.source_user,
                source_message_id=message_id,
                target_message_id=target_msg_id,
                status="SUCCESS",
                subject=subject,
                internal_date=internal_date,
            )
            return True

        except Exception as e:
            err_str = str(e)

            # Auto-sanitize blocked attachments (.svg/.exe/.js/etc.)
            if "Invalid attachment" in err_str or "answer/6590" in err_str:
                self.logger.warning(
                    f"[{self.source_user}] Message {message_id} blocked by Google attachment security policy. "
                    "Auto-sanitizing blocked attachment (.svg/.exe/.js/etc.) to preserve email body and thread history..."
                )
                sanitized_b64 = self._sanitize_blocked_attachments(raw_b64)
                if sanitized_b64:
                    try:
                        retry_body = {
                            "raw": sanitized_b64,
                            "labelIds": target_label_ids,
                        }
                        retry_req = target_gmail.users().messages().import_(
                            userId="me",
                            body=retry_body,
                            internalDateSource="dateHeader" if self.config.mail.preserve_date_header else "receivedTime",
                            neverMarkSpam=False,
                            processForCalendar=False,
                        )
                        retry_msg = execute_with_backoff(retry_req, max_retries=self.config.max_retries)
                        target_msg_id = retry_msg.get("id")
                        self.logger.info(
                            f"[{self.source_user}] ✅ Successfully imported sanitized message {message_id} "
                            f"(Subject: {subject}) -> Target ID: {target_msg_id}"
                        )
                        self.db.record_email_migration(
                            source_user=self.source_user,
                            source_message_id=message_id,
                            target_message_id=target_msg_id,
                            status="SUCCESS",
                            subject=f"{subject} [Attachment Sanitized]",
                            internal_date=internal_date,
                        )
                        return True
                    except Exception as retry_err:
                        self.logger.error(f"Failed after attachment sanitization for {message_id}: {retry_err}")

            # Auto-sanitize malformed headers (e.g. duplicate From headers)
            if "Expected a single 'From' header" in err_str or "single 'From'" in err_str:
                self.logger.warning(
                    f"[{self.source_user}] Message {message_id} has duplicate/malformed 'From' headers. Auto-sanitizing..."
                )
                try:
                    raw_bytes = base64.urlsafe_b64decode(raw_b64.encode("ASCII"))
                    parsed = message_from_bytes(raw_bytes, policy=email.policy.default)
                    from_headers = parsed.get_all("from", [])
                    if len(from_headers) > 1 or not from_headers:
                        del parsed["from"]
                        first_from = str(from_headers[0]) if from_headers else self.source_user
                        parsed["From"] = first_from
                        sanitized_b64 = base64.urlsafe_b64encode(parsed.as_bytes()).decode("ASCII")
                        retry_body = {
                            "raw": sanitized_b64,
                            "labelIds": target_label_ids,
                        }
                        retry_req = target_gmail.users().messages().import_(
                            userId="me",
                            body=retry_body,
                            internalDateSource="dateHeader" if self.config.mail.preserve_date_header else "receivedTime",
                            neverMarkSpam=False,
                            processForCalendar=False,
                        )
                        retry_msg = execute_with_backoff(retry_req, max_retries=self.config.max_retries)
                        target_msg_id = retry_msg.get("id")
                        self.logger.info(
                            f"[{self.source_user}] ✅ Successfully imported message {message_id} with sanitized From header -> Target ID: {target_msg_id}"
                        )
                        self.db.record_email_migration(
                            source_user=self.source_user,
                            source_message_id=message_id,
                            target_message_id=target_msg_id,
                            status="SUCCESS",
                            subject=f"{subject} [From Header Sanitized]",
                            internal_date=internal_date,
                        )
                        return True
                except Exception as hdr_err:
                    self.logger.warning(f"Could not sanitize From header for {message_id}: {hdr_err}")

            # If message is permanently unparseable/rejected by Google API (400 invalidArgument),
            # record as SKIPPED so it does not block the entire user account from completing.
            if "400" in err_str and ("invalidArgument" in err_str or "Invalid" in err_str):
                self.logger.warning(
                    f"[{self.source_user}] Message {message_id} permanently rejected by Google API (HTTP 400). Recording as SKIPPED: {err_str[:120]}"
                )
                self.db.record_email_migration(
                    source_user=self.source_user,
                    source_message_id=message_id,
                    target_message_id=None,
                    status="SKIPPED",
                    error=f"Google API rejection (HTTP 400): {err_str[:150]}",
                )
                return True

            self.logger.error(f"Failed to migrate message {message_id} for {self.source_user}: {e}")
            self.db.record_email_migration(
                source_user=self.source_user,
                source_message_id=message_id,
                target_message_id=None,
                status="FAILED",
                error=str(e),
            )
            return False

    def _sanitize_blocked_attachments(self, raw_b64: str) -> Optional[str]:
        """
        Replaces attachments blocked by Google security policy (https://support.google.com/mail/answer/6590)
        with an informational text placeholder, preserving the email body, headers, dates, and thread context.
        """
        try:
            raw_bytes = base64.urlsafe_b64decode(raw_b64.encode("ASCII"))
            parsed = message_from_bytes(raw_bytes, policy=email.policy.default)
            modified = False

            for part in parsed.walk():
                fn = part.get_filename()
                if not fn:
                    continue
                ext = Path(fn).suffix.lower()
                content_type = part.get_content_type().lower()
                is_blocked = (
                    ext in BLOCKED_ATTACHMENT_EXTENSIONS
                    or "svg" in content_type
                    or "javascript" in content_type
                    or "x-msdownload" in content_type
                )
                if is_blocked:
                    orig_payload = part.get_payload(decode=True) or b""
                    orig_size = len(orig_payload)
                    notice = (
                        f"[Notice: Attachment '{fn}' ({orig_size} bytes) was blocked by Google Workspace "
                        f"security policy (https://support.google.com/mail/answer/6590) because Gmail blocks {ext or content_type} files. "
                        f"The email body, headers, dates, and thread context have been fully preserved.]\n"
                    )
                    part.set_payload(notice.encode("utf-8"))
                    part.set_param("filename", f"{fn}.txt")
                    if "Content-Type" in part:
                        part.replace_header("Content-Type", "text/plain; charset=utf-8")
                    modified = True

            # If no extension was matched but Google rejected the attachment, sanitize all attached parts
            if not modified:
                for part in parsed.walk():
                    fn = part.get_filename()
                    if fn:
                        orig_payload = part.get_payload(decode=True) or b""
                        notice = (
                            f"[Notice: Attachment '{fn}' ({len(orig_payload)} bytes) was blocked by Google "
                            f"security filters (https://support.google.com/mail/answer/6590). "
                            f"Email text and thread history preserved.]\n"
                        )
                        part.set_payload(notice.encode("utf-8"))
                        part.set_param("filename", f"{fn}.txt")
                        if "Content-Type" in part:
                            part.replace_header("Content-Type", "text/plain; charset=utf-8")
                        modified = True

            if modified:
                return base64.urlsafe_b64encode(parsed.as_bytes()).decode("ASCII")
        except Exception as e:
            self.logger.warning(f"Could not sanitize blocked attachment: {e}")
        return None

    def run(self, query: Optional[str] = None) -> Dict[str, int]:
        """Executes email migration for this user using a multi-threaded concurrent worker pool."""
        active_query = query or getattr(self.config.mail, "query_filter", None)
        filter_str = f" [Query Filter: '{active_query}']" if active_query else ""
        self.logger.info(f"Starting Gmail migration: [cyan]{self.source_user}[/cyan] -> [green]{self.target_user}[/green]{filter_str}")
        self.db.update_user_status(self.source_user, mail_status="IN_PROGRESS")

        if self.config.mail.sync_labels:
            self.sync_labels()

        all_msg_ids = self.list_all_source_message_ids(query=active_query)
        total_messages = len(all_msg_ids)
        already_migrated = self.db.get_migrated_email_ids(self.source_user)

        pending_ids = [m_id for m_id in all_msg_ids if m_id not in already_migrated]
        self.logger.info(
            f"[{self.source_user}] Total messages found: {total_messages} | "
            f"Already migrated: {len(already_migrated)} | Pending: {len(pending_ids)}"
        )

        success_count = len(already_migrated)
        failed_count = 0

        if is_migration_paused(self.source_user):
            self.logger.info(f"[{self.source_user}] ⏸️ Gmail migration paused by operator.")
            self.db.update_user_status(self.source_user, overall_status="PAUSED", mail_status="PAUSED")
            return {"total": total_messages, "migrated": success_count, "failed": failed_count, "paused": True}

        if pending_ids:
            # Safe concurrency: 5 workers delivers ~7-8 msgs/sec, within Google's 250 units/sec quota
            max_threads = min(max(1, getattr(self.config, "max_threads_per_user", 5)), 6)
            self.logger.info(
                f"[{self.source_user}] ⚡ Spawning {max_threads} concurrent worker threads for message transfer pipeline."
            )

            progress_lock = threading.Lock()
            completed_count = 0
            total_pending = len(pending_ids)

            def _worker_task(m_id: str) -> bool:
                nonlocal completed_count
                if is_migration_paused(self.source_user):
                    return False
                ok = self.migrate_single_message(m_id)
                with progress_lock:
                    completed_count += 1
                    if completed_count % 100 == 0 or completed_count == total_pending:
                        pct = (completed_count / total_pending) * 100
                        self.logger.info(
                            f"[{self.source_user}] Progress: {completed_count}/{total_pending} messages processed "
                            f"({pct:.1f}%) [Active Threads: {max_threads}]"
                        )
                return ok

            worker_prefix = f"MailWorker-{self.source_user.split('@')[0][:8]}"
            with ThreadPoolExecutor(max_workers=max_threads, thread_name_prefix=worker_prefix) as executor:
                # Bounded sliding window: keep max_threads * 4 active futures in RAM at any moment.
                # This prevents allocating hundreds of thousands of Future objects when an account has large volume.
                window_size = max_threads * 4
                pending_iter = iter(pending_ids)
                active_futures = set()

                for _ in range(window_size):
                    if is_migration_paused(self.source_user):
                        break
                    try:
                        m_id = next(pending_iter)
                        active_futures.add(executor.submit(_worker_task, m_id))
                    except StopIteration:
                        break

                while active_futures:
                    if is_migration_paused(self.source_user):
                        self.logger.info(f"[{self.source_user}] ⏸️ Gmail migration paused by operator.")
                        for f in active_futures:
                            f.cancel()
                        self.db.update_user_status(self.source_user, overall_status="PAUSED", mail_status="PAUSED")
                        return {"total": total_messages, "migrated": success_count, "failed": failed_count, "paused": True}

                    done, active_futures = wait(active_futures, return_when=FIRST_COMPLETED)
                    for fut in done:
                        try:
                            ok = fut.result()
                            if ok:
                                success_count += 1
                            else:
                                failed_count += 1
                        except Exception as exc:
                            failed_count += 1
                            self.logger.error(f"[{self.source_user}] Thread worker exception: {exc}")

                        if not is_migration_paused(self.source_user):
                            try:
                                next_m_id = next(pending_iter)
                                active_futures.add(executor.submit(_worker_task, next_m_id))
                            except StopIteration:
                                pass

        if is_migration_paused(self.source_user):
            final_status = "PAUSED"
        else:
            final_status = "SUCCESS" if failed_count == 0 else "PARTIAL"
        self.db.update_user_status(self.source_user, mail_status=final_status)
        self.logger.info(
            f"Finished Gmail migration for {self.source_user}: {success_count} succeeded, {failed_count} failed."
        )

        return {"total": total_messages, "migrated": success_count, "failed": failed_count}
