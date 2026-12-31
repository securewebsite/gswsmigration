"""
Google Drive Migrator Engine.
Migrates full folder hierarchies, regular files (with resumable chunked streaming),
and Google Docs/Sheets/Slides formats (with bidirectional conversion).
"""

import io
import tempfile
from typing import Any, Dict, List, Optional, Tuple
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload
from core.auth import GoogleAuthManager
from core.config import AppConfig
from core.db import MigrationDB
from core.logger import get_logger
from core.rate_limiter import execute_with_backoff
from core.pause_manager import is_migration_paused

GOOGLE_DOCS_EXPORT_MAP = {
    "application/vnd.google-apps.document": {
        "export_mime": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "target_mime": "application/vnd.google-apps.document",
        "ext": ".docx",
    },
    "application/vnd.google-apps.spreadsheet": {
        "export_mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "target_mime": "application/vnd.google-apps.spreadsheet",
        "ext": ".xlsx",
    },
    "application/vnd.google-apps.presentation": {
        "export_mime": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "target_mime": "application/vnd.google-apps.presentation",
        "ext": ".pptx",
    },
    "application/vnd.google-apps.drawing": {
        "export_mime": "image/png",
        "target_mime": "image/png",
        "ext": ".png",
    },
}

FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"


EXCLUDED_FOLDER_NAMES = {
    "shared with me",
    "shared with me (google drive)",
    "shared by me",
    "shared drives",
    "shared drive",
    "computers",
}


class DriveMigrator:
    """Migrates Google Drive folders and files for a user pair."""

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

        self.source_drive = self.auth_manager.get_source_service("drive", "v3", self.source_user)
        self.target_drive = self.auth_manager.get_dest_service("drive", "v3", self.target_user)

        self.target_root_folder_id: Optional[str] = None

    def _ensure_target_root_folder(self) -> str:
        """Finds or creates the designated top-level migration folder in target user's Drive."""
        folder_name = self.config.drive.target_root_folder_name.strip()
        if not folder_name:
            return "root"

        # Check if already created and saved in DB
        existing = self.db.get_folder_mapping(self.source_user, "__ROOT__")
        if existing:
            return existing

        # Search in target Drive
        query = f"name = '{folder_name}' and mimeType = '{FOLDER_MIME_TYPE}' and 'root' in parents and trashed = false"
        req = self.target_drive.files().list(q=query, spaces="drive", fields="files(id, name)")
        resp = execute_with_backoff(req, max_retries=self.config.max_retries)
        files = resp.get("files", [])

        if files:
            target_id = files[0]["id"]
        else:
            meta = {
                "name": folder_name,
                "mimeType": FOLDER_MIME_TYPE,
                "parents": ["root"],
            }
            create_req = self.target_drive.files().create(body=meta, fields="id")
            res = execute_with_backoff(create_req, max_retries=self.config.max_retries)
            target_id = res["id"]
            self.logger.info(f"Created root migration folder '{folder_name}' for {self.target_user}")

        self.db.record_folder_mapping(self.source_user, "__ROOT__", target_id, folder_name)
        return target_id

    def sync_folder_hierarchy(self) -> None:
        """Recursively lists all folders owned by source user and recreates tree on destination."""
        self.logger.info(f"[{self.source_user}] Discovering Drive folder hierarchy...")
        self.target_root_folder_id = self._ensure_target_root_folder()

        folders: List[Dict[str, Any]] = []
        page_token = None
        # Strictly query only folders owned by 'me'
        query = f"mimeType = '{FOLDER_MIME_TYPE}' and trashed = false and 'me' in owners"

        while True:
            req = self.source_drive.files().list(
                q=query,
                spaces="drive",
                fields="nextPageToken, files(id, name, parents, owners)",
                pageSize=500,
                pageToken=page_token,
            )
            resp = execute_with_backoff(req, max_retries=self.config.max_retries)
            folders.extend(resp.get("files", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break

        # Filter out virtual/shared container folder names (e.g. 'Shared with me', 'Shared by me')
        valid_folders = []
        for f in folders:
            fname = f.get("name", "").strip().lower()
            if fname in EXCLUDED_FOLDER_NAMES:
                self.logger.info(f"[{self.source_user}] Skipping excluded virtual/shared folder '{f.get('name')}'")
                continue
            valid_folders.append(f)

        self.logger.info(f"[{self.source_user}] Found {len(valid_folders)} folders to recreate.")

        # Recreate folders
        folder_dict = {f["id"]: f for f in valid_folders}
        for f in valid_folders:
            self._recreate_folder(f["id"], folder_dict)

        self.logger.info(f"[{self.source_user}] Folder hierarchy synchronized successfully.")

    def _recreate_folder(self, folder_id: str, folder_dict: Dict[str, Dict[str, Any]]) -> str:
        """Recursively ensures a folder exists on destination, returning target folder ID."""
        existing_target_id = self.db.get_folder_mapping(self.source_user, folder_id)
        if existing_target_id:
            return existing_target_id

        folder_info = folder_dict.get(folder_id)
        if not folder_info:
            return self.target_root_folder_id or "root"

        name = folder_info.get("name", "Untitled Folder")
        parents = folder_info.get("parents", [])
        parent_source_id = parents[0] if parents else None

        target_parent_id = self.target_root_folder_id or "root"
        if parent_source_id and parent_source_id in folder_dict:
            target_parent_id = self._recreate_folder(parent_source_id, folder_dict)

        # Create folder on destination with fallback if parent not found
        meta = {
            "name": name,
            "mimeType": FOLDER_MIME_TYPE,
            "parents": [target_parent_id],
        }
        try:
            create_req = self.target_drive.files().create(body=meta, fields="id")
            created = execute_with_backoff(create_req, max_retries=self.config.max_retries)
        except HttpError as err:
            if "notFound" in str(err) or "File not found" in str(err):
                meta["parents"] = [self.target_root_folder_id or "root"]
                create_req = self.target_drive.files().create(body=meta, fields="id")
                created = execute_with_backoff(create_req, max_retries=self.config.max_retries)
            else:
                raise
        target_id = created["id"]

        self.db.record_folder_mapping(self.source_user, folder_id, target_id, name, parent_source_id)
        return target_id

    def list_all_source_files(self) -> List[Dict[str, Any]]:
        """Lists all non-folder, non-shortcut files strictly owned by source user."""
        files: List[Dict[str, Any]] = []
        page_token = None
        # Exclude folders and shortcuts, strictly require 'me' in owners
        query = (
            f"mimeType != '{FOLDER_MIME_TYPE}' and "
            f"mimeType != 'application/vnd.google-apps.shortcut' and "
            f"trashed = false and 'me' in owners"
        )

        while True:
            req = self.source_drive.files().list(
                q=query,
                spaces="drive",
                fields="nextPageToken, files(id, name, mimeType, size, parents, description, createdTime, modifiedTime, owners)",
                pageSize=500,
                pageToken=page_token,
            )
            resp = execute_with_backoff(req, max_retries=self.config.max_retries)
            files.extend(resp.get("files", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break

        return files

    def _create_target_file_with_fallback(self, body: Dict[str, Any], media_body=None) -> Dict[str, Any]:
        """Creates file on target Drive, falling back to root folder if parent folder is missing or invalid."""
        try:
            req = self.target_drive.files().create(
                body=body,
                media_body=media_body,
                fields="id",
                supportsAllDrives=True,
            )
            return execute_with_backoff(req, max_retries=self.config.max_retries)
        except HttpError as err:
            if "notFound" in str(err) or "File not found" in str(err):
                self.logger.warning(
                    f"[{self.source_user}] Target parent folder invalid ({body.get('parents')}). Retrying upload to root."
                )
                body_copy = dict(body)
                body_copy["parents"] = [self.target_root_folder_id or "root"]
                req = self.target_drive.files().create(
                    body=body_copy,
                    media_body=media_body,
                    fields="id",
                    supportsAllDrives=True,
                )
                return execute_with_backoff(req, max_retries=self.config.max_retries)
            raise

    def _share_and_copy_native_file(
        self,
        file_id: str,
        file_name: str,
        file_meta: Dict[str, Any],
        target_parents: List[str],
    ) -> Optional[str]:
        """
        Migrates native Google Docs editor files (like Forms, Sites, Scripts, etc.)
        that cannot be downloaded as binary media. Shares with destination user as writer,
        then performs a server-side copy into the destination folder, or creates a shortcut.
        """
        # 1. Share source file with target user
        share_perm_id = None
        try:
            perm_body = {
                "type": "user",
                "role": "writer",
                "emailAddress": self.target_user,
            }
            perm = execute_with_backoff(
                self.source_drive.permissions().create(
                    fileId=file_id,
                    body=perm_body,
                    supportsAllDrives=True,
                    sendNotificationEmail=False,
                ),
                max_retries=self.config.max_retries,
            )
            share_perm_id = perm.get("id")
        except Exception as share_err:
            self.logger.warning(
                f"[{self.source_user}] Could not share native file '{file_name}' with {self.target_user}: {share_err}"
            )

        # 2. Attempt native copy from target user side into destination parents
        target_id = None
        try:
            dest_meta = {
                "name": file_name,
                "parents": target_parents,
                "description": file_meta.get("description", ""),
            }
            copy_req = self.target_drive.files().copy(
                fileId=file_id,
                body=dest_meta,
                fields="id",
                supportsAllDrives=True,
            )
            created = execute_with_backoff(copy_req, max_retries=self.config.max_retries)
            target_id = created.get("id")
            self.logger.info(
                f"[{self.source_user}] Successfully cloned native file '{file_name}' (Google Form/Doc) to {self.target_user}"
            )
        except Exception as copy_err:
            self.logger.warning(
                f"[{self.source_user}] Direct copy failed for '{file_name}': {copy_err}. Creating shortcut..."
            )
            # 3. Fallback: Create shortcut in destination folder pointing to shared file
            try:
                shortcut_meta = {
                    "name": file_name,
                    "mimeType": "application/vnd.google-apps.shortcut",
                    "shortcutDetails": {"targetId": file_id},
                    "parents": target_parents,
                    "description": file_meta.get("description", ""),
                }
                shortcut_req = self.target_drive.files().create(
                    body=shortcut_meta,
                    fields="id",
                    supportsAllDrives=True,
                )
                created_shortcut = execute_with_backoff(shortcut_req, max_retries=self.config.max_retries)
                target_id = created_shortcut.get("id")
                self.logger.info(
                    f"[{self.source_user}] Created shortcut for '{file_name}' in target folder."
                )
            except Exception as shortcut_err:
                self.logger.error(
                    f"[{self.source_user}] Shortcut creation also failed for '{file_name}': {shortcut_err}"
                )
                raise copy_err

        return target_id

    def _migrate_shortcut(
        self,
        file_id: str,
        file_name: str,
        file_meta: Dict[str, Any],
        target_parents: List[str],
    ) -> str:
        """Migrates a Google Drive shortcut, pointing to destination target if available."""
        shortcut_details = file_meta.get("shortcutDetails", {})
        orig_target_id = shortcut_details.get("targetId")
        mapped_target_id = (
            self.db.get_migrated_file_target_id(self.source_user, orig_target_id)
            if orig_target_id
            else None
        )
        final_target_id = mapped_target_id or orig_target_id

        shortcut_meta = {
            "name": file_name,
            "mimeType": "application/vnd.google-apps.shortcut",
            "parents": target_parents,
            "description": file_meta.get("description", ""),
        }
        if final_target_id:
            shortcut_meta["shortcutDetails"] = {"targetId": final_target_id}

        req = self.target_drive.files().create(
            body=shortcut_meta,
            fields="id",
            supportsAllDrives=True,
        )
        created = execute_with_backoff(req, max_retries=self.config.max_retries)
        return created.get("id")

    def migrate_single_file(self, file_meta: Dict[str, Any]) -> bool:
        """Migrates a single file, supporting Google Docs conversion, Forms cloning, shortcuts, and binary streaming."""
        file_id = file_meta["id"]
        file_name = file_meta.get("name", "unnamed_file")
        mime_type = file_meta.get("mimeType", "application/octet-stream")
        size_bytes = int(file_meta.get("size", 0) or 0)

        if self.db.is_file_migrated(self.source_user, file_id):
            return True

        if self.config.drive.max_file_size_bytes > 0 and size_bytes > self.config.drive.max_file_size_bytes:
            self.logger.warning(f"File '{file_name}' ({size_bytes} bytes) exceeds max size limit. Skipping.")
            self.db.record_file_migration(
                self.source_user, file_id, None, file_name, mime_type, size_bytes, "SKIPPED", "Exceeds max file size"
            )
            return False

        try:
            # Determine target parent folder
            parents = file_meta.get("parents", [])
            target_parents: List[str] = []
            if parents:
                target_parent = self.db.get_folder_mapping(self.source_user, parents[0])
                if target_parent:
                    target_parents.append(target_parent)
            if not target_parents:
                target_parents.append(self.target_root_folder_id or "root")

            # Case 1: Standard Google Doc/Sheet/Slide/Drawing (exportable to docx/xlsx/pptx/png)
            if mime_type in GOOGLE_DOCS_EXPORT_MAP and self.config.drive.convert_google_docs:
                conv_info = GOOGLE_DOCS_EXPORT_MAP[mime_type]
                export_mime = conv_info["export_mime"]
                target_mime = conv_info["target_mime"]

                try:
                    # Export from source (stream to disk to prevent RAM spikes)
                    export_req = self.source_drive.files().export_media(fileId=file_id, mimeType=export_mime)
                    with tempfile.NamedTemporaryFile(prefix="gws_docs_exp_", dir="/tmp") as fh:
                        downloader = MediaIoBaseDownload(fh, export_req)
                        done = False
                        while not done:
                            _, done = downloader.next_chunk()

                        fh.seek(0)
                        media = MediaIoBaseUpload(
                            fh,
                            mimetype=export_mime,
                            resumable=True,
                            chunksize=self.config.drive.upload_chunk_size_bytes,
                        )

                        dest_meta = {
                            "name": file_name,
                            "parents": target_parents,
                            "mimeType": target_mime,  # Converts back to Google Doc/Sheet/Slide
                            "description": file_meta.get("description", ""),
                        }

                        created_file = self._create_target_file_with_fallback(dest_meta, media_body=media)
                        target_id = created_file.get("id")
                except HttpError as export_err:
                    if "exportSizeLimitExceeded" in str(export_err) or "too large to be exported" in str(export_err):
                        self.logger.warning(
                            f"[{self.source_user}] File '{file_name}' exceeded export size limit; cloning natively via server-side copy..."
                        )
                        target_id = self._share_and_copy_native_file(file_id, file_name, file_meta, target_parents)
                    else:
                        raise

            # Case 2: Google Drive Shortcut
            elif mime_type == "application/vnd.google-apps.shortcut":
                target_id = self._migrate_shortcut(file_id, file_name, file_meta, target_parents)

            # Case 3: Other Google Workspace native apps (Forms, Sites, Scripts, Maps, etc.)
            elif mime_type.startswith("application/vnd.google-apps."):
                target_id = self._share_and_copy_native_file(file_id, file_name, file_meta, target_parents)

            # Case 4: Standard binary file download and upload (stream directly to disk to prevent OOM)
            else:
                try:
                    download_req = self.source_drive.files().get_media(fileId=file_id)
                    with tempfile.NamedTemporaryFile(prefix="gws_drive_dl_", dir="/tmp") as fh:
                        downloader = MediaIoBaseDownload(fh, download_req)
                        done = False
                        while not done:
                            _, done = downloader.next_chunk()

                        fh.seek(0)
                        media = MediaIoBaseUpload(
                            fh,
                            mimetype=mime_type,
                            resumable=True,
                            chunksize=self.config.drive.upload_chunk_size_bytes,
                        )

                        dest_meta = {
                            "name": file_name,
                            "parents": target_parents,
                            "description": file_meta.get("description", ""),
                        }

                        created_file = self._create_target_file_with_fallback(dest_meta, media_body=media)
                        target_id = created_file.get("id")

                except HttpError as http_err:
                    # Defensive fallback: If Google returns fileNotDownloadable on any file
                    if "Only files with binary content can be downloaded" in str(http_err) or "fileNotDownloadable" in str(http_err):
                        self.logger.info(
                            f"File '{file_name}' ({mime_type}) is a Docs editor file; falling back to native share and copy."
                        )
                        target_id = self._share_and_copy_native_file(file_id, file_name, file_meta, target_parents)
                    else:
                        raise

            self.db.record_file_migration(
                source_user=self.source_user,
                source_file_id=file_id,
                target_file_id=target_id,
                file_name=file_name,
                mime_type=mime_type,
                size_bytes=size_bytes,
                status="SUCCESS",
            )
            return True

        except Exception as e:
            self.logger.error(f"Failed to migrate file '{file_name}' ({file_id}) for {self.source_user}: {e}")
            self.db.record_file_migration(
                source_user=self.source_user,
                source_file_id=file_id,
                target_file_id=None,
                file_name=file_name,
                mime_type=mime_type,
                size_bytes=size_bytes,
                status="FAILED",
                error=str(e),
            )
            return False

    def run(self) -> Dict[str, Any]:
        """Executes full Drive migration for this user."""
        self.logger.info(f"Starting Google Drive migration: [cyan]{self.source_user}[/cyan] -> [green]{self.target_user}[/green]")
        self.db.update_user_status(self.source_user, drive_status="IN_PROGRESS")

        if is_migration_paused(self.source_user):
            self.logger.info(f"[{self.source_user}] ⏸️ Drive migration paused by operator.")
            self.db.update_user_status(self.source_user, overall_status="PAUSED", drive_status="PAUSED")
            return {"total": 0, "migrated": 0, "failed": 0, "paused": True}

        # 1. Recreate folders
        self.sync_folder_hierarchy()

        if is_migration_paused(self.source_user):
            self.logger.info(f"[{self.source_user}] ⏸️ Drive migration paused by operator.")
            self.db.update_user_status(self.source_user, overall_status="PAUSED", drive_status="PAUSED")
            return {"total": 0, "migrated": 0, "failed": 0, "paused": True}

        # 2. List and migrate files
        all_files = self.list_all_source_files()
        total_files = len(all_files)
        total_bytes = sum(int(f.get("size", 0) or 0) for f in all_files)
        self.logger.info(f"[{self.source_user}] Found {total_files} files ({total_bytes} bytes) to migrate.")
        self.db.set_user_discovered_totals(self.source_user, drive_files=total_files, drive_bytes=total_bytes)

        success_count = 0
        failed_count = 0

        for idx, f in enumerate(all_files, 1):
            if is_migration_paused(self.source_user):
                self.logger.info(f"[{self.source_user}] ⏸️ Drive migration paused by operator.")
                self.db.update_user_status(self.source_user, overall_status="PAUSED", drive_status="PAUSED")
                return {"total": total_files, "migrated": success_count, "failed": failed_count, "paused": True}

            if idx % 50 == 0 or idx == total_files:
                self.logger.info(
                    f"[{self.source_user}] Drive files: {idx}/{total_files} processed "
                    f"({(idx/total_files*100):.1f}%)"
                )

            ok = self.migrate_single_file(f)
            if ok:
                success_count += 1
            else:
                failed_count += 1

        if is_migration_paused(self.source_user):
            final_status = "PAUSED"
        else:
            final_status = "SUCCESS" if failed_count == 0 else "PARTIAL"
        self.db.update_user_status(self.source_user, drive_status=final_status)
        self.logger.info(
            f"Finished Drive migration for {self.source_user}: {success_count} succeeded, {failed_count} failed."
        )

        return {"total": total_files, "migrated": success_count, "failed": failed_count}
