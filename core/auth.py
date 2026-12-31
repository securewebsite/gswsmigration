"""
Authentication and Domain-Wide Delegation (DWD) Management for Google Workspace.
"""

from pathlib import Path
from typing import Any, Dict, List, Optional
from google.oauth2 import service_account
from googleapiclient.discovery import Resource, build
from core.logger import get_logger

# Comprehensive OAuth scopes required for full cross-domain migration
SOURCE_SCOPES = [
    "https://mail.google.com/",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/contacts",
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/chat.spaces.readonly",
    "https://www.googleapis.com/auth/chat.messages.readonly",
    "https://www.googleapis.com/auth/chat.memberships.readonly",
    "https://www.googleapis.com/auth/admin.directory.user",
    "https://www.googleapis.com/auth/admin.directory.group",
]

DEST_SCOPES = [
    "https://mail.google.com/",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/contacts",
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/chat.import",
    "https://www.googleapis.com/auth/chat.memberships",
    "https://www.googleapis.com/auth/admin.directory.user",
    "https://www.googleapis.com/auth/admin.directory.group",
]

SERVICE_SCOPES_MAP = {
    "gmail": ["https://mail.google.com/"],
    "drive": ["https://www.googleapis.com/auth/drive", "https://www.googleapis.com/auth/drive.readonly"],
    "people": ["https://www.googleapis.com/auth/contacts", "https://www.googleapis.com/auth/contacts.readonly"],
    "contacts": ["https://www.googleapis.com/auth/contacts", "https://www.googleapis.com/auth/contacts.readonly"],
    "other_contacts": ["https://www.googleapis.com/auth/contacts.other.readonly"],
    "calendar": ["https://www.googleapis.com/auth/calendar", "https://www.googleapis.com/auth/calendar.readonly"],
    "chat_import": ["https://www.googleapis.com/auth/chat.import"],
    "chat_read": [
        "https://www.googleapis.com/auth/chat.spaces.readonly",
        "https://www.googleapis.com/auth/chat.messages.readonly",
        "https://www.googleapis.com/auth/chat.memberships.readonly",
    ],
    "admin": ["https://www.googleapis.com/auth/admin.directory.user", "https://www.googleapis.com/auth/admin.directory.group"],
}



class GoogleAuthManager:
    """Manages Service Account credentials and impersonation via Domain-Wide Delegation."""

    def __init__(
        self,
        source_key_path: str,
        dest_key_path: str,
    ):
        self.source_key_path = source_key_path
        self.dest_key_path = dest_key_path
        self.logger = get_logger()

        self._validate_key_paths()

    def _validate_key_paths(self) -> None:
        source_p = Path(self.source_key_path)
        dest_p = Path(self.dest_key_path)

        if not source_p.exists():
            self.logger.debug(f"Source credentials file not found at: {self.source_key_path}")
        if not dest_p.exists():
            self.logger.debug(f"Destination credentials file not found at: {self.dest_key_path}")

    def get_source_credentials(
        self,
        impersonate_email: Optional[str] = None,
        scopes: Optional[List[str]] = None,
    ) -> service_account.Credentials:
        """Loads and delegates credentials for source domain."""
        if not Path(self.source_key_path).exists():
            raise FileNotFoundError(f"Source service account key missing: {self.source_key_path}")

        req_scopes = scopes or SOURCE_SCOPES
        creds = service_account.Credentials.from_service_account_file(
            self.source_key_path,
            scopes=req_scopes,
        )
        if impersonate_email:
            creds = creds.with_subject(impersonate_email)
        return creds

    def get_dest_credentials(
        self,
        impersonate_email: Optional[str] = None,
        scopes: Optional[List[str]] = None,
    ) -> service_account.Credentials:
        """Loads and delegates credentials for destination domain."""
        if not Path(self.dest_key_path).exists():
            raise FileNotFoundError(f"Destination service account key missing: {self.dest_key_path}")

        req_scopes = scopes or DEST_SCOPES
        creds = service_account.Credentials.from_service_account_file(
            self.dest_key_path,
            scopes=req_scopes,
        )
        if impersonate_email:
            creds = creds.with_subject(impersonate_email)
        return creds

    def get_source_service(self, service_name: str, version: str, impersonate_email: str) -> Resource:
        """Builds an API client impersonating a source user with service-isolated scopes."""
        svc_scopes = SERVICE_SCOPES_MAP.get(service_name.lower())
        if svc_scopes:
            # Try primary scope first, then fallback
            for sc in svc_scopes:
                try:
                    creds = self.get_source_credentials(impersonate_email, scopes=[sc])
                    svc = build(service_name, version, credentials=creds, cache_discovery=False)
                    return svc
                except Exception:
                    continue
        creds = self.get_source_credentials(impersonate_email)
        return build(service_name, version, credentials=creds, cache_discovery=False)

    def get_dest_service(self, service_name: str, version: str, impersonate_email: str) -> Resource:
        """Builds an API client impersonating a destination user with service-isolated scopes."""
        svc_scopes = SERVICE_SCOPES_MAP.get(service_name.lower())
        if svc_scopes:
            for sc in svc_scopes:
                try:
                    creds = self.get_dest_credentials(impersonate_email, scopes=[sc])
                    svc = build(service_name, version, credentials=creds, cache_discovery=False)
                    return svc
                except Exception:
                    continue
        creds = self.get_dest_credentials(impersonate_email)
        return build(service_name, version, credentials=creds, cache_discovery=False)

    def get_admin_service(self, key_path: str, admin_email: str) -> Resource:
        """Builds Directory API client impersonating an administrator."""
        creds = service_account.Credentials.from_service_account_file(
            key_path,
            scopes=["https://www.googleapis.com/auth/admin.directory.user"],
        ).with_subject(admin_email)
        return build("admin", "directory_v1", credentials=creds, cache_discovery=False)

    def get_source_other_contacts_service(self, impersonate_email: str) -> Optional[Resource]:
        """Builds an API client impersonating a source user specifically for People API otherContacts."""
        try:
            creds = self.get_source_credentials(
                impersonate_email,
                scopes=["https://www.googleapis.com/auth/contacts.other.readonly"]
            )
            return build("people", "v1", credentials=creds, cache_discovery=False)
        except Exception as e:
            self.logger.warning(f"Could not build otherContacts service for {impersonate_email}: {e}")
            return None

    def get_source_chat_service(
        self,
        impersonate_email: str,
        include_memberships: bool = True,
    ) -> Resource:
        """Builds Google Chat v1 client impersonating a source user to read Spaces/Messages."""
        scopes = [
            "https://www.googleapis.com/auth/chat.spaces.readonly",
            "https://www.googleapis.com/auth/chat.messages.readonly",
        ]
        if include_memberships:
            scopes.append("https://www.googleapis.com/auth/chat.memberships.readonly")
        creds = self.get_source_credentials(impersonate_email, scopes=scopes)
        return build("chat", "v1", credentials=creds, cache_discovery=False)

    def get_dest_chat_import_service(self, impersonate_email: str) -> Resource:
        """
        Builds Google Chat v1 client impersonating a destination user with the
        https://www.googleapis.com/auth/chat.import scope for Import Mode Spaces & Messages.
        """
        creds = self.get_dest_credentials(
            impersonate_email,
            scopes=["https://www.googleapis.com/auth/chat.import"],
        )
        return build("chat", "v1", credentials=creds, cache_discovery=False)

    def get_dest_chat_membership_service(
        self,
        impersonate_email: str,
        use_import_scope: bool = False,
    ) -> Resource:
        """
        Builds Google Chat v1 client for creating active memberships after completeImport
        (or historical memberships during importMode).
        """
        scope = (
            "https://www.googleapis.com/auth/chat.import"
            if use_import_scope
            else "https://www.googleapis.com/auth/chat.memberships"
        )
        creds = self.get_dest_credentials(impersonate_email, scopes=[scope])
        return build("chat", "v1", credentials=creds, cache_discovery=False)


