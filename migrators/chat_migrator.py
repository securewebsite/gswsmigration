"""
Google Chat Migration & Import Engine (Import Mode API).
Uses Google's Chat Import API (https://www.googleapis.com/auth/chat.import)
via Domain-Wide Delegation to create Import-Mode Spaces & Group Chats, inject
historical messages (preserving original sender impersonation, timestamps,
threads, attachments, reactions, and historical memberships), and finalize
spaces with completeImport.
"""

from datetime import datetime, timedelta, timezone
import hashlib
import io
import os
import re
from typing import Any, Dict, List, Optional, Set, Tuple
import uuid

from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload

from core.auth import GoogleAuthManager
from core.config import AppConfig
from core.db import MigrationDB
from core.logger import get_logger
from core.pause_manager import is_migration_paused
from core.rate_limiter import execute_with_backoff

CHAT_IMPORT_SCOPE = "https://www.googleapis.com/auth/chat.import"


class ChatMigrator:
    """Migrates and injects Google Chat Spaces & historical Messages using chat.import."""

    def __init__(
        self,
        source_user: str,
        target_user: str,
        auth_manager: GoogleAuthManager,
        db: MigrationDB,
        config: AppConfig,
    ):
        self.source_user = source_user.strip().lower()
        self.target_user = target_user.strip().lower()
        self.auth_manager = auth_manager
        self.db = db
        self.config = config
        self.logger = get_logger()

        self._source_chat_svc = None
        self._dest_chat_cache: Dict[str, Any] = {}
        self._source_id_map: Dict[str, Dict[str, str]] = {}
        self._source_dir_loaded: bool = False
        self._last_ts_by_space: Dict[str, datetime] = {}

    # ------------------------------------------------------------------
    # Service Builders (with scope fallback & client caching)
    # ------------------------------------------------------------------
    def _get_source_chat(self):
        if self._source_chat_svc is None:
            self._source_chat_svc = self.auth_manager.get_source_chat_service(
                self.source_user, include_memberships=True
            )
        return self._source_chat_svc

    def _get_dest_chat_import(self, impersonate_email: Optional[str] = None):
        subj = (impersonate_email or self.target_user).strip().lower()
        if subj not in self._dest_chat_cache:
            self._dest_chat_cache[subj] = self.auth_manager.get_dest_chat_import_service(subj)
        return self._dest_chat_cache[subj]

    # ------------------------------------------------------------------
    # Source Directory Identity Resolution & Target Mapping
    # ------------------------------------------------------------------
    def _load_source_directory_map(self) -> None:
        if self._source_dir_loaded:
            return
        self._source_dir_loaded = True
        try:
            src_dom = self.source_user.split("@")[1] if "@" in self.source_user else ""
            src_adm = self.config.source_admin_email or (f"admin@{src_dom}" if src_dom else "")
            if not src_adm:
                return
            admin_svc = self.auth_manager.get_admin_service(
                self.config.source_service_account_path, src_adm
            )
            page_token = None
            while True:
                req = admin_svc.users().list(
                    customer="my_customer",
                    maxResults=500,
                    pageToken=page_token,
                    fields="nextPageToken,users(id,primaryEmail,name)",
                )
                resp = execute_with_backoff(req, max_retries=self.config.max_retries)
                for u in resp.get("users", []):
                    uid = str(u.get("id", "")).strip()
                    email = (u.get("primaryEmail") or "").strip().lower()
                    full_name = (u.get("name", {}) or {}).get("fullName") or email
                    if uid and email:
                        self._source_id_map[uid] = {"email": email, "name": full_name}
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break
        except Exception as e:
            self.logger.debug(f"[{self.source_user}] Could not preload Directory ID map: {e}")

    def _resolve_source_user_identity(self, user_obj: Optional[Dict[str, Any]]) -> Tuple[str, str]:
        """Resolves a Google Chat User resource (`users/{id}`) into `(email, display_name)`."""
        if not user_obj:
            return (self.source_user, self.source_user.split("@")[0])

        raw_name = str(user_obj.get("name") or "").strip()
        disp = str(user_obj.get("displayName") or "").strip()
        uid = raw_name[6:] if raw_name.startswith("users/") else raw_name

        if "@" in uid:
            email = uid.lower()
            return (email, disp or email.split("@")[0])

        if uid and uid != "app":
            self._load_source_directory_map()
            cached = self._source_id_map.get(uid)
            if cached:
                return (cached["email"], disp or cached["name"])

            # Direct Admin SDK lookup fallback for single user ID
            try:
                src_dom = self.source_user.split("@")[1] if "@" in self.source_user else ""
                src_adm = self.config.source_admin_email or (f"admin@{src_dom}" if src_dom else "")
                if src_adm:
                    admin_svc = self.auth_manager.get_admin_service(
                        self.config.source_service_account_path, src_adm
                    )
                    u = admin_svc.users().get(userKey=uid, fields="id,primaryEmail,name").execute()
                    email = (u.get("primaryEmail") or "").strip().lower()
                    full_name = (u.get("name", {}) or {}).get("fullName") or disp or email
                    if email:
                        self._source_id_map[uid] = {"email": email, "name": full_name}
                        return (email, full_name)
            except Exception:
                pass

        fallback_id = raw_name or "unknown-user"
        return (fallback_id, disp or fallback_id)

    def _map_to_target_email(
        self,
        source_email_or_id: str,
        user_map: Optional[Dict[str, str]] = None,
    ) -> Optional[str]:
        """Maps a source user email to a destination Google Workspace user email."""
        if not source_email_or_id:
            return self.target_user
        key = source_email_or_id.strip().lower()

        if user_map:
            if key in user_map and user_map[key]:
                return user_map[key].strip().lower()

        if "@" not in key:
            return None

        # Check database migration_users mapping first
        st = self.db.get_user_status(key)
        if st and st.get("target_user"):
            return st["target_user"].strip().lower()

        if key == self.source_user:
            return self.target_user

        # Domain matching / replacement heuristic
        if "@" in self.target_user:
            tgt_dom = self.target_user.split("@")[1]
            local, dom = key.split("@", 1)
            if dom == tgt_dom or (self.config.domains.dest_domain and dom == self.config.domains.dest_domain.lower()):
                return key
            if "@" in self.source_user:
                src_dom = self.source_user.split("@")[1]
                if dom == src_dom:
                    return f"{local}@{tgt_dom}"
            if self.config.domains.source_domain and dom == self.config.domains.source_domain.lower():
                dest_dom = self.config.domains.dest_domain or tgt_dom
                return f"{local}@{dest_dom.lower()}"

        return None

    # ------------------------------------------------------------------
    # Timestamp Parsing & Monotonic Ordering (Chat Import Requirements)
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_timestamp(raw_ts: Any) -> Optional[datetime]:
        """Parses RFC3339, ISO-8601, Slack epoch strings, or numeric Unix timestamps to UTC datetime."""
        if raw_ts is None or raw_ts == "":
            return None
        if isinstance(raw_ts, datetime):
            dt = raw_ts
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

        if isinstance(raw_ts, (int, float)):
            val = float(raw_ts)
            if val > 1e12:  # milliseconds
                val /= 1000.0
            return datetime.fromtimestamp(val, tz=timezone.utc)

        s = str(raw_ts).strip()
        if not s:
            return None

        # Numeric Slack / Unix epoch (e.g. "1700000000.123456")
        if re.fullmatch(r"\d+(\.\d+)?", s):
            val = float(s)
            if val > 1e12:
                val /= 1000.0
            return datetime.fromtimestamp(val, tz=timezone.utc)

        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None

    @staticmethod
    def _fmt_rfc3339(dt: datetime) -> str:
        dt_utc = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        return dt_utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    def _allocate_message_timestamp(
        self,
        source_space_id: str,
        raw_ts: Any,
        space_create_dt: datetime,
    ) -> Tuple[str, datetime]:
        """
        Ensures message createTime satisfies all Google Chat Import Mode constraints:
        1) Strictly after space_createTime
        2) Strictly in the past (< now)
        3) Strictly unique & monotonic inside the space (no two messages share exact createTime).
        """
        now_cap = datetime.now(timezone.utc) - timedelta(seconds=1)
        parsed = self._parse_timestamp(raw_ts) or (now_cap - timedelta(minutes=5))

        if parsed <= space_create_dt:
            parsed = space_create_dt + timedelta(milliseconds=10)

        # Initialize last_ts from DB on resume if needed
        if source_space_id not in self._last_ts_by_space:
            db_last = self.db.get_latest_chat_message_time(source_space_id)
            db_dt = self._parse_timestamp(db_last)
            if db_dt:
                self._last_ts_by_space[source_space_id] = db_dt

        prev_dt = self._last_ts_by_space.get(source_space_id)
        if prev_dt and parsed <= prev_dt:
            parsed = prev_dt + timedelta(milliseconds=2)

        if parsed > now_cap:
            parsed = now_cap

        self._last_ts_by_space[source_space_id] = parsed
        return (self._fmt_rfc3339(parsed), parsed)

    # ------------------------------------------------------------------
    # Source Reading Helpers
    # ------------------------------------------------------------------
    def list_source_spaces(self) -> List[Dict[str, Any]]:
        """Lists all Google Chat spaces/groups/DMs that the source user participates in."""
        svc = self._get_source_chat()
        spaces: List[Dict[str, Any]] = []
        page_token = None
        while True:
            try:
                req = svc.spaces().list(pageSize=100, pageToken=page_token)
                resp = execute_with_backoff(req, max_retries=self.config.max_retries)
            except HttpError as he:
                # Retry without memberships scope if source DWD lacks chat.memberships.readonly
                if "invalid_scope" in str(he).lower() or he.resp.status == 403:
                    self._source_chat_svc = self.auth_manager.get_source_chat_service(
                        self.source_user, include_memberships=False
                    )
                    req = self._source_chat_svc.spaces().list(pageSize=100, pageToken=page_token)
                    resp = execute_with_backoff(req, max_retries=self.config.max_retries)
                else:
                    raise

            for sp in resp.get("spaces", []):
                st = (sp.get("spaceType") or sp.get("type") or "SPACE").upper()
                if st == "DIRECT_MESSAGE" and not self.config.chat.include_direct_messages:
                    continue
                if st == "GROUP_CHAT" and not self.config.chat.include_group_chats:
                    continue
                spaces.append(sp)

            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return spaces

    def list_source_memberships(self, source_space_name: str) -> List[Dict[str, Any]]:
        """Lists members of a source Chat space."""
        svc = self._get_source_chat()
        members: List[Dict[str, Any]] = []
        page_token = None
        while True:
            try:
                req = svc.spaces().members().list(
                    parent=source_space_name, pageSize=100, pageToken=page_token
                )
                resp = execute_with_backoff(req, max_retries=self.config.max_retries)
                members.extend(resp.get("memberships", []))
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break
            except Exception as e:
                self.logger.debug(
                    f"[{self.source_user}] Skipping membership list for {source_space_name}: {e}"
                )
                break
        return members

    def list_source_messages(self, source_space_name: str) -> List[Dict[str, Any]]:
        """Lists all historical messages in a source space sorted chronologically."""
        svc = self._get_source_chat()
        messages: List[Dict[str, Any]] = []
        page_token = None
        while True:
            req = svc.spaces().messages().list(
                parent=source_space_name,
                pageSize=1000,
                orderBy="createTime ASC",
                pageToken=page_token,
            )
            resp = execute_with_backoff(req, max_retries=self.config.max_retries)
            messages.extend(resp.get("messages", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return messages

    # ------------------------------------------------------------------
    # Import-Mode Space Lifecycle (`spaces.create` -> inject -> `completeImport`)
    # ------------------------------------------------------------------
    def ensure_import_space(
        self,
        source_space_id: str,
        display_name: str,
        space_type: str = "SPACE",
        space_create_time: Any = None,
        earliest_message_time: Any = None,
        description: Optional[str] = None,
        external_user_allowed: bool = False,
        actor_email: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Ensures an Import Mode Space exists in the target domain.
        Returns dict with `target_space_name`, `create_dt`, `already_completed`, and `import_expire_time`.
        """
        actor = (actor_email or self.target_user).strip().lower()

        # Compute earliest safe createTime for the space so all historical messages fit after it
        now_utc = datetime.now(timezone.utc)
        sp_dt = self._parse_timestamp(space_create_time)
        earliest_dt = self._parse_timestamp(earliest_message_time)

        if earliest_dt and (not sp_dt or earliest_dt <= sp_dt):
            sp_dt = earliest_dt - timedelta(seconds=10)
        if not sp_dt:
            sp_dt = now_utc - timedelta(days=30)
        if sp_dt >= now_utc - timedelta(seconds=30):
            sp_dt = now_utc - timedelta(seconds=60)

        existing = self.db.get_chat_space_mapping(source_space_id)
        if existing and existing.get("target_space_name"):
            t_name = existing["target_space_name"]
            st = (existing.get("status") or "").upper()
            if st in ("IMPORTING", "COMPLETED"):
                return {
                    "target_space_name": t_name,
                    "create_dt": sp_dt,
                    "already_completed": st == "COMPLETED",
                    "import_expire_time": existing.get("import_expire_time"),
                }

        # Google Chat Import Mode supports 'SPACE' and 'GROUP_CHAT' (DMs use 2-member GROUP_CHAT)
        norm_type = "SPACE" if (space_type or "SPACE").upper() == "SPACE" else "GROUP_CHAT"
        clean_name = (display_name or "Migrated Chat").strip()[:120]

        dest_chat = self._get_dest_chat_import(actor)
        body: Dict[str, Any] = {
            "spaceType": norm_type,
            "importMode": True,
            "createTime": self._fmt_rfc3339(sp_dt),
        }
        if norm_type == "SPACE":
            body["displayName"] = clean_name
            if description:
                body["spaceDetails"] = {"description": str(description)[:150]}
            if external_user_allowed:
                body["externalUserAllowed"] = True

        req_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"gws-mig-space-{source_space_id}"))
        created = None
        try:
            req = dest_chat.spaces().create(body=body, requestId=req_id)
            created = execute_with_backoff(req, max_retries=self.config.max_retries)
        except HttpError as he:
            if he.resp.status == 409 or "ALREADY_EXISTS" in str(he):
                if norm_type == "SPACE":
                    alt_name = f"{clean_name[:102]} (Mig {source_space_id[-6:]})"
                    body["displayName"] = alt_name
                    alt_req_id = str(uuid.uuid4())
                    req = dest_chat.spaces().create(body=body, requestId=alt_req_id)
                    created = execute_with_backoff(req, max_retries=self.config.max_retries)
                else:
                    raise
            else:
                raise

        target_space_name = created["name"]
        import_expire = created.get("importModeExpireTime")

        self.db.record_chat_space(
            source_user=self.source_user,
            target_user=actor,
            source_space_id=source_space_id,
            target_space_name=target_space_name,
            display_name=body.get("displayName") or clean_name,
            space_type=norm_type,
            import_mode=True,
            status="IMPORTING",
            import_expire_time=import_expire,
        )
        self.logger.info(
            f"[{actor}] Created Import Mode {norm_type} '{body.get('displayName', clean_name)}' -> {target_space_name} (expires: {import_expire})"
        )
        return {
            "target_space_name": target_space_name,
            "create_dt": sp_dt,
            "already_completed": False,
            "import_expire_time": import_expire,
        }

    def _upload_chat_attachment(
        self,
        dest_chat,
        target_space_name: str,
        att: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Downloads an attachment from source Chat and uploads to target Import Mode space."""
        data_ref = att.get("attachmentDataRef") or {}
        res_name = data_ref.get("resourceName")
        content_name = att.get("contentName") or "attachment.bin"
        content_type = att.get("contentType") or "application/octet-stream"

        if not res_name or not self.config.chat.migrate_attachments:
            return None

        try:
            src_chat = self._get_source_chat()
            dl_req = src_chat.media().download_media(resourceName=res_name)
            buf = io.BytesIO()
            downloader = MediaIoBaseDownload(buf, dl_req)
            done = False
            while not done:
                _, done = downloader.next_chunk()
            buf.seek(0)

            media = MediaIoBaseUpload(buf, mimetype=content_type, resumable=len(buf.getvalue()) > 5 * 1024 * 1024)
            up_req = dest_chat.media().upload(
                parent=target_space_name,
                body={"filename": content_name},
                media_body=media,
            )
            up_resp = execute_with_backoff(up_req, max_retries=self.config.max_retries)
            ref = up_resp.get("attachmentDataRef")
            if ref and ref.get("attachmentUploadToken"):
                return {"attachmentDataRef": {"attachmentUploadToken": ref["attachmentUploadToken"]}}
        except Exception as e:
            self.logger.debug(f"[{self.source_user}] Could not migrate binary attachment '{content_name}': {e}")
        return None

    def import_historical_memberships(
        self,
        target_space_name: str,
        memberships: List[Dict[str, Any]],
        space_create_dt: datetime,
        actor_email: str,
    ) -> int:
        """
        Imports historical memberships (`deleteTime` set) while the space is still in Import Mode.
        Google requires historical left members to be added before calling completeImport.
        """
        dest_chat = self._get_dest_chat_import(actor_email)
        added = 0
        now_cap = datetime.now(timezone.utc) - timedelta(seconds=1)

        for m in memberships:
            email = (m.get("email") or "").strip().lower()
            del_dt = self._parse_timestamp(m.get("delete_time"))
            if not email or not del_dt:
                continue

            if del_dt <= space_create_dt:
                del_dt = space_create_dt + timedelta(seconds=2)
            if del_dt > now_cap:
                del_dt = now_cap

            crt_dt = self._parse_timestamp(m.get("create_time")) or (space_create_dt + timedelta(microseconds=100))
            if crt_dt < space_create_dt:
                crt_dt = space_create_dt + timedelta(microseconds=100)
            if crt_dt >= del_dt:
                crt_dt = del_dt - timedelta(microseconds=10)

            body = {
                "member": {"name": f"users/{email}", "type": "HUMAN"},
                "createTime": self._fmt_rfc3339(crt_dt),
                "deleteTime": self._fmt_rfc3339(del_dt),
            }
            try:
                req = dest_chat.spaces().members().create(parent=target_space_name, body=body)
                execute_with_backoff(req, max_retries=self.config.max_retries)
                added += 1
            except Exception as e:
                self.logger.debug(f"[{actor_email}] Historical membership note for {email}: {e}")
        return added

    def add_active_memberships(
        self,
        target_space_name: str,
        member_emails: List[str],
        actor_email: str,
    ) -> int:
        """
        Adds active current members to the finalized space AFTER completeImport.
        The actor who called completeImport is already added as a Space Manager.
        """
        if not member_emails:
            return 0
        actor_low = actor_email.strip().lower()
        targets = sorted({e.strip().lower() for e in member_emails if e and e.strip().lower() != actor_low})
        if not targets:
            return 0

        added = 0
        # Prefer chat.memberships scope, fallback cleanly to chat.import if memberships wasn't authorized
        svc_std = self.auth_manager.get_dest_chat_membership_service(actor_low, use_import_scope=False)
        svc_imp = self._get_dest_chat_import(actor_low)

        for email in targets:
            body = {"member": {"name": f"users/{email}", "type": "HUMAN"}}
            for idx, svc in enumerate((svc_std, svc_imp)):
                try:
                    req = svc.spaces().members().create(parent=target_space_name, body=body)
                    execute_with_backoff(req, max_retries=self.config.max_retries)
                    added += 1
                    break
                except HttpError as he:
                    if he.resp.status == 409 or "ALREADY_EXISTS" in str(he):
                        added += 1
                        break
                    if idx == 0 and ("invalid_scope" in str(he).lower() or he.resp.status in (401, 403)):
                        continue
                    self.logger.debug(f"[{actor_low}] Could not add active member {email} to {target_space_name}: {he}")
                    break
                except Exception as e:
                    if idx == 0 and "invalid_scope" in str(e).lower():
                        continue
                    self.logger.debug(f"[{actor_low}] Membership add note for {email}: {e}")
                    break
        return added

    def inject_messages_into_import_space(
        self,
        source_space_id: str,
        target_space_name: str,
        messages: List[Dict[str, Any]],
        space_create_dt: datetime,
        actor_email: str,
        user_map: Optional[Dict[str, str]] = None,
        is_google_source: bool = False,
    ) -> Tuple[int, int]:
        """
        Injects historical messages into an Import Mode space via https://www.googleapis.com/auth/chat.import.
        Impersonates each original sender when available on destination so native author attribution is retained.
        Returns `(migrated_count, failed_count)`.
        """
        already_done = self.db.get_migrated_chat_message_ids(source_space_id)
        actor_low = actor_email.strip().lower()

        # Sort messages chronologically so monotonic timestamps map naturally
        def _sort_key(m):
            dt = self._parse_timestamp(m.get("createTime") or m.get("create_time") or m.get("ts"))
            return dt.timestamp() if dt else 0.0

        sorted_msgs = sorted(messages, key=_sort_key)
        migrated = 0
        failed = 0

        for idx, msg in enumerate(sorted_msgs):
            if is_migration_paused(self.source_user):
                return (migrated, failed)

            raw_id = str(msg.get("name") or msg.get("id") or msg.get("clientAssignedMessageId") or f"idx_{idx}")
            src_msg_id = raw_id.split("/")[-1] if "/messages/" in raw_id else raw_id
            if src_msg_id in already_done:
                migrated += 1
                continue

            # Resolve sender identity
            if is_google_source:
                src_email, src_name = self._resolve_source_user_identity(msg.get("sender"))
            else:
                src_email = str(msg.get("sender_email") or msg.get("sender") or actor_low).strip().lower()
                src_name = str(msg.get("sender_name") or (src_email.split("@")[0] if "@" in src_email else src_email)).strip()

            tgt_sender = self._map_to_target_email(src_email, user_map=user_map)
            impersonated_fallback = False
            if not tgt_sender or "@" not in tgt_sender:
                tgt_sender = actor_low
                impersonated_fallback = True

            # Compute valid unique RFC3339 createTime
            raw_ct = msg.get("createTime") or msg.get("create_time") or msg.get("ts")
            ct_str, _ = self._allocate_message_timestamp(source_space_id, raw_ct, space_create_dt)

            # Message body text
            text = str(msg.get("text") or msg.get("argumentText") or msg.get("fallbackText") or "").strip()

            # Thread preservation
            thread_key = None
            thread_obj = msg.get("thread")
            if isinstance(thread_obj, dict):
                thread_key = thread_obj.get("threadKey") or (
                    thread_obj.get("name", "").split("/threads/")[-1]
                    if "/threads/" in str(thread_obj.get("name", ""))
                    else thread_obj.get("name")
                )
            elif msg.get("thread_key") or msg.get("thread_ts"):
                thread_key = str(msg.get("thread_key") or msg.get("thread_ts"))

            if thread_key:
                # Deterministic short safe threadKey (<4000 chars)
                thread_key = f"mig-{hashlib.sha1(str(thread_key).encode()).hexdigest()[:24]}"

            # Process Google Chat attachments if migrating from Workspace
            uploaded_attachments: List[Dict[str, Any]] = []
            note_lines: List[str] = []
            dest_chat = self._get_dest_chat_import(tgt_sender)

            for att in msg.get("attachment") or msg.get("attachments") or []:
                if isinstance(att, dict):
                    if att.get("attachmentDataRef"):
                        up = self._upload_chat_attachment(dest_chat, target_space_name, att)
                        if up:
                            uploaded_attachments.append(up)
                        elif att.get("contentName"):
                            note_lines.append(f"📎 Attachment: {att.get('contentName')}")
                    elif att.get("contentName"):
                        uri = att.get("downloadUri") or att.get("url") or ""
                        note_lines.append(
                            f"📎 Attachment: {att.get('contentName')}" + (f" ({uri})" if uri else "")
                        )

            if note_lines:
                text = (text + "\n" + "\n".join(note_lines)).strip() if text else "\n".join(note_lines)

            if impersonated_fallback and src_email and src_email != tgt_sender:
                label = f"{src_name} <{src_email}>" if src_name and src_name != src_email else src_email
                text = f"[Original Sender: {label}]\n{text or '(Media / Attachment)'}"

            if not text and not uploaded_attachments:
                text = "(Empty historical message)"

            payload: Dict[str, Any] = {
                "text": text,
                "createTime": ct_str,
            }
            if thread_key:
                payload["thread"] = {"threadKey": thread_key}
            if uploaded_attachments:
                payload["attachment"] = uploaded_attachments

            req_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{target_space_name}:{src_msg_id}"))
            kwargs: Dict[str, Any] = {
                "parent": target_space_name,
                "body": payload,
                "requestId": req_id,
            }
            if thread_key:
                kwargs["messageReplyOption"] = "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"

            try:
                created_msg = execute_with_backoff(
                    dest_chat.spaces().messages().create(**kwargs),
                    max_retries=self.config.max_retries,
                )
            except HttpError as he:
                # If impersonating target sender failed (deleted/nonexistent user on target), retry via actor_low
                err_txt = str(he)
                if tgt_sender != actor_low and (he.resp.status in (400, 401, 403, 404) or "invalid_grant" in err_txt.lower() or "unauthorized" in err_txt.lower()):
                    try:
                        label = f"{src_name} <{src_email}>" if src_name and src_name != src_email else src_email
                        fallback_payload = dict(payload)
                        fallback_payload["text"] = f"[Original Sender: {label}]\n{text}"
                        kwargs["body"] = fallback_payload
                        kwargs["requestId"] = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{target_space_name}:{src_msg_id}:fb"))
                        fb_chat = self._get_dest_chat_import(actor_low)
                        created_msg = execute_with_backoff(
                            fb_chat.spaces().messages().create(**kwargs),
                            max_retries=self.config.max_retries,
                        )
                        tgt_sender = actor_low
                    except Exception as fb_err:
                        failed += 1
                        self.db.record_chat_message_migration(
                            source_user=self.source_user,
                            source_space_id=source_space_id,
                            source_message_id=src_msg_id,
                            target_message_name=None,
                            sender_email=tgt_sender,
                            message_create_time=ct_str,
                            status="FAILED",
                            error=str(fb_err),
                        )
                        continue
                else:
                    failed += 1
                    self.db.record_chat_message_migration(
                        source_user=self.source_user,
                        source_space_id=source_space_id,
                        source_message_id=src_msg_id,
                        target_message_name=None,
                        sender_email=tgt_sender,
                        message_create_time=ct_str,
                        status="FAILED",
                        error=err_txt,
                    )
                    continue
            except Exception as exc:
                failed += 1
                self.db.record_chat_message_migration(
                    source_user=self.source_user,
                    source_space_id=source_space_id,
                    source_message_id=src_msg_id,
                    target_message_name=None,
                    sender_email=tgt_sender,
                    message_create_time=ct_str,
                    status="FAILED",
                    error=str(exc),
                )
                continue

            target_msg_name = created_msg.get("name")
            migrated += 1
            self.db.record_chat_message_migration(
                source_user=self.source_user,
                source_space_id=source_space_id,
                source_message_id=src_msg_id,
                target_message_name=target_msg_name,
                sender_email=tgt_sender,
                message_create_time=ct_str,
                status="SUCCESS",
            )

            # Best-effort emoji reactions migration
            if self.config.chat.migrate_reactions and target_msg_name:
                react_summaries = msg.get("emojiReactionSummaries") or []
                for rsum in react_summaries:
                    unicode_emoji = (rsum.get("emoji") or {}).get("unicode")
                    if unicode_emoji:
                        try:
                            dest_chat.spaces().messages().reactions().create(
                                parent=target_msg_name,
                                body={"emoji": {"unicode": unicode_emoji}},
                            ).execute()
                        except Exception:
                            pass

        return (migrated, failed)

    def complete_space_import(
        self,
        source_space_id: str,
        target_space_name: str,
        actor_email: str,
        active_member_emails: Optional[List[str]] = None,
        display_name: Optional[str] = None,
        space_type: str = "SPACE",
        message_count: int = 0,
    ) -> Dict[str, Any]:
        """Calls spaces.completeImport via https://www.googleapis.com/auth/chat.import to finalize a space."""
        actor_low = actor_email.strip().lower()
        dest_chat = self._get_dest_chat_import(actor_low)

        req = dest_chat.spaces().completeImport(name=target_space_name, body={})
        resp = execute_with_backoff(req, max_retries=self.config.max_retries)

        added_members = self.add_active_memberships(
            target_space_name=target_space_name,
            member_emails=active_member_emails or [],
            actor_email=actor_low,
        )

        self.db.record_chat_space(
            source_user=self.source_user,
            target_user=actor_low,
            source_space_id=source_space_id,
            target_space_name=target_space_name,
            display_name=display_name,
            space_type=space_type,
            import_mode=False,
            status="COMPLETED",
            message_count=message_count,
            member_count=added_members + 1,
            completed_at=datetime.utcnow().isoformat(),
        )
        self.db.record_audit_log(
            service="chat",
            source_user=self.source_user,
            target_user=actor_low,
            item_id=source_space_id,
            item_name=display_name or target_space_name,
            status="SUCCESS",
            details=f"Completed Import Mode Space -> {target_space_name} ({message_count} messages, {added_members + 1} members)",
        )
        return {
            "status": "COMPLETED",
            "target_space_name": target_space_name,
            "added_active_members": added_members,
            "response": resp,
        }

    # ------------------------------------------------------------------
    # Workflow 1: Google Workspace -> Google Workspace Automated Migration
    # ------------------------------------------------------------------
    def run(self) -> Dict[str, Any]:
        """Executes full Google Chat Spaces & Messages migration using chat.import."""
        self.logger.info(
            f"Starting Google Chat migration: [cyan]{self.source_user}[/cyan] -> [green]{self.target_user}[/green]"
        )
        self.db.update_user_status(self.source_user, chat_status="IN_PROGRESS")

        if is_migration_paused(self.source_user):
            self.logger.info(f"[{self.source_user}] ⏸️ Chat migration paused by operator.")
            self.db.update_user_status(self.source_user, overall_status="PAUSED", chat_status="PAUSED")
            return {"spaces": 0, "migrated": 0, "failed": 0, "paused": True}

        spaces = self.list_source_spaces()
        total_spaces = len(spaces)
        self.logger.info(f"[{self.source_user}] Found {total_spaces} Google Chat space(s)/conversation(s).")

        total_msgs_discovered = 0
        total_migrated = 0
        total_failed = 0
        spaces_processed = 0

        for sp in spaces:
            if is_migration_paused(self.source_user):
                self.logger.info(f"[{self.source_user}] ⏸️ Chat migration paused by operator.")
                self.db.update_user_status(self.source_user, overall_status="PAUSED", chat_status="PAUSED")
                return {"spaces": spaces_processed, "migrated": total_migrated, "failed": total_failed, "paused": True}

            src_sp_name = sp.get("name", "")
            src_sp_id = src_sp_name.split("/")[-1] if src_sp_name else ""
            if not src_sp_id:
                continue

            src_sp_type = (sp.get("spaceType") or sp.get("type") or "SPACE").upper()
            disp_name = sp.get("displayName") or f"DM / Chat ({self.source_user.split('@')[0]})"
            sp_desc = (sp.get("spaceDetails") or {}).get("description")

            # Check if another user already completed this shared space
            existing_sp = self.db.get_chat_space_mapping(src_sp_id)
            if existing_sp and existing_sp.get("status") == "COMPLETED":
                self.logger.info(
                    f"[{self.source_user}] Space '{disp_name}' ({src_sp_id}) already imported -> {existing_sp.get('target_space_name')}. Reusing."
                )
                spaces_processed += 1
                continue

            # Fetch source messages & memberships
            msgs = self.list_source_messages(src_sp_name)
            total_msgs_discovered += len(msgs)
            memberships = self.list_source_memberships(src_sp_name)

            active_target_emails: List[str] = [self.target_user]
            historical_members: List[Dict[str, Any]] = []
            for mem in memberships:
                m_email, _ = self._resolve_source_user_identity(mem.get("member"))
                mapped_email = self._map_to_target_email(m_email)
                if not mapped_email:
                    continue
                if mem.get("deleteTime"):
                    historical_members.append({
                        "email": mapped_email,
                        "create_time": mem.get("createTime"),
                        "delete_time": mem.get("deleteTime"),
                    })
                else:
                    active_target_emails.append(mapped_email)

            if src_sp_type == "DIRECT_MESSAGE" and not msgs and len(active_target_emails) < 2:
                # Skip empty DMs without historical messages
                continue

            # Create human-readable title for DMs/Group Chats
            if src_sp_type != "SPACE" and not sp.get("displayName"):
                peer_names = [e.split("@")[0] for e in sorted(set(active_target_emails))]
                disp_name = f"Chat ({', '.join(peer_names[:4])})"

            earliest_msg_ts = None
            if msgs:
                earliest_msg_ts = msgs[0].get("createTime")

            sp_info = self.ensure_import_space(
                source_space_id=src_sp_id,
                display_name=disp_name,
                space_type=src_sp_type,
                space_create_time=sp.get("createTime"),
                earliest_message_time=earliest_msg_ts,
                description=sp_desc,
                external_user_allowed=bool(sp.get("externalUserAllowed", False)),
                actor_email=self.target_user,
            )
            target_sp_name = sp_info["target_space_name"]
            sp_create_dt = sp_info["create_dt"]

            if sp_info.get("already_completed"):
                spaces_processed += 1
                continue

            # Import historical left members first while space is in Import Mode
            if historical_members:
                self.import_historical_memberships(
                    target_space_name=target_sp_name,
                    memberships=historical_members,
                    space_create_dt=sp_create_dt,
                    actor_email=self.target_user,
                )

            # Inject historical messages
            ok_cnt, err_cnt = self.inject_messages_into_import_space(
                source_space_id=src_sp_id,
                target_space_name=target_sp_name,
                messages=msgs,
                space_create_dt=sp_create_dt,
                actor_email=self.target_user,
                is_google_source=True,
            )
            total_migrated += ok_cnt
            total_failed += err_cnt

            if is_migration_paused(self.source_user):
                self.db.update_user_status(self.source_user, overall_status="PAUSED", chat_status="PAUSED")
                return {"spaces": spaces_processed, "migrated": total_migrated, "failed": total_failed, "paused": True}

            # Complete Import & make Space visible to users
            if self.config.chat.complete_import:
                self.complete_space_import(
                    source_space_id=src_sp_id,
                    target_space_name=target_sp_name,
                    actor_email=self.target_user,
                    active_member_emails=active_target_emails,
                    display_name=disp_name,
                    space_type=src_sp_type,
                    message_count=ok_cnt,
                )
            spaces_processed += 1

        self.db.set_user_discovered_totals(
            self.source_user,
            chat_spaces_count=total_spaces,
            chat_messages_count=total_msgs_discovered,
        )

        final_status = "SUCCESS" if total_failed == 0 else "PARTIAL"
        self.db.update_user_status(self.source_user, chat_status=final_status)
        self.logger.info(
            f"Finished Google Chat migration for {self.source_user}: {spaces_processed} spaces, {total_migrated} messages imported, {total_failed} failed."
        )
        return {
            "spaces": spaces_processed,
            "total": total_msgs_discovered,
            "migrated": total_migrated,
            "failed": total_failed,
        }

    # ------------------------------------------------------------------
    # Workflow 2: Direct JSON / External Platform Chat Import Injector
    # ------------------------------------------------------------------
    def import_from_json_payload(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Injects Spaces and historical Messages into Google Chat using Import Mode
        (`https://www.googleapis.com/auth/chat.import`) directly from structured JSON
        (supports custom Workspace JSON, Google Takeout, or Slack channel JSON).
        """
        actor = (payload.get("actor_email") or self.target_user).strip().lower()
        complete_on_finish = bool(payload.get("complete_import", True))
        user_map = payload.get("user_map") or {}
        norm_user_map = {str(k).strip().lower(): str(v).strip().lower() for k, v in user_map.items() if k and v}

        # Normalize either multi-space {"spaces": [...]} or single-space payload
        raw_spaces = payload.get("spaces")
        if not isinstance(raw_spaces, list):
            raw_spaces = [{
                "source_space_id": payload.get("source_space_id"),
                "display_name": payload.get("display_name") or "Imported Historical Space",
                "space_type": payload.get("space_type") or "SPACE",
                "create_time": payload.get("space_create_time") or payload.get("create_time"),
                "description": payload.get("description"),
                "members": payload.get("members") or [],
                "messages": payload.get("messages") or [],
            }]

        results: List[Dict[str, Any]] = []
        total_msgs_ok = 0
        total_msgs_err = 0

        for sp_def in raw_spaces:
            disp_name = str(sp_def.get("display_name") or sp_def.get("name") or "Imported Space").strip()
            src_sp_id = str(
                sp_def.get("source_space_id")
                or f"json_{hashlib.sha1(f'{actor}:{disp_name}'.encode()).hexdigest()[:12]}"
            ).strip()
            sp_type = str(sp_def.get("space_type") or "SPACE").upper()
            msgs = sp_def.get("messages") or []
            members = sp_def.get("members") or []

            # Find earliest message timestamp if space create_time wasn't provided
            earliest_dt = None
            for m in msgs:
                dt = self._parse_timestamp(m.get("create_time") or m.get("createTime") or m.get("ts"))
                if dt and (earliest_dt is None or dt < earliest_dt):
                    earliest_dt = dt

            sp_info = self.ensure_import_space(
                source_space_id=src_sp_id,
                display_name=disp_name,
                space_type=sp_type,
                space_create_time=sp_def.get("create_time") or sp_def.get("createTime"),
                earliest_message_time=earliest_dt,
                description=sp_def.get("description") or sp_def.get("purpose"),
                external_user_allowed=bool(sp_def.get("external_user_allowed", False)),
                actor_email=actor,
            )
            target_sp_name = sp_info["target_space_name"]
            sp_create_dt = sp_info["create_dt"]

            if sp_info.get("already_completed"):
                results.append({
                    "source_space_id": src_sp_id,
                    "target_space_name": target_sp_name,
                    "display_name": disp_name,
                    "status": "ALREADY_COMPLETED",
                    "migrated_messages": 0,
                    "failed_messages": 0,
                })
                continue

            # Split members into historical (with delete_time) vs active
            hist_members = []
            active_members = [actor]
            for mem in members:
                if isinstance(mem, str):
                    mapped = self._map_to_target_email(mem, norm_user_map) or mem.strip().lower()
                    if "@" in mapped:
                        active_members.append(mapped)
                elif isinstance(mem, dict):
                    raw_em = str(mem.get("email") or "").strip().lower()
                    mapped = self._map_to_target_email(raw_em, norm_user_map) or raw_em
                    if not mapped or "@" not in mapped:
                        continue
                    if mem.get("delete_time") or mem.get("deleteTime"):
                        hist_members.append({
                            "email": mapped,
                            "create_time": mem.get("create_time") or mem.get("createTime"),
                            "delete_time": mem.get("delete_time") or mem.get("deleteTime"),
                        })
                    else:
                        active_members.append(mapped)

            if hist_members:
                self.import_historical_memberships(
                    target_space_name=target_sp_name,
                    memberships=hist_members,
                    space_create_dt=sp_create_dt,
                    actor_email=actor,
                )

            ok_cnt, err_cnt = self.inject_messages_into_import_space(
                source_space_id=src_sp_id,
                target_space_name=target_sp_name,
                messages=msgs,
                space_create_dt=sp_create_dt,
                actor_email=actor,
                user_map=norm_user_map,
                is_google_source=False,
            )
            total_msgs_ok += ok_cnt
            total_msgs_err += err_cnt

            final_state = "IMPORTING"
            added_members = 0
            if complete_on_finish:
                comp_res = self.complete_space_import(
                    source_space_id=src_sp_id,
                    target_space_name=target_sp_name,
                    actor_email=actor,
                    active_member_emails=active_members,
                    display_name=disp_name,
                    space_type=sp_type,
                    message_count=ok_cnt,
                )
                final_state = comp_res["status"]
                added_members = comp_res["added_active_members"]
            else:
                self.db.record_chat_space(
                    source_user=self.source_user,
                    target_user=actor,
                    source_space_id=src_sp_id,
                    target_space_name=target_sp_name,
                    display_name=disp_name,
                    space_type=sp_type,
                    import_mode=True,
                    status="IMPORTING",
                    message_count=ok_cnt,
                    member_count=len(active_members),
                    import_expire_time=sp_info.get("import_expire_time"),
                )

            results.append({
                "source_space_id": src_sp_id,
                "target_space_name": target_sp_name,
                "display_name": disp_name,
                "status": final_state,
                "migrated_messages": ok_cnt,
                "failed_messages": err_cnt,
                "added_active_members": added_members,
                "import_expire_time": sp_info.get("import_expire_time"),
            })

        return {
            "status": "COMPLETED" if total_msgs_err == 0 else "PARTIAL",
            "spaces_processed": len(results),
            "migrated_messages": total_msgs_ok,
            "failed_messages": total_msgs_err,
            "spaces": results,
        }
