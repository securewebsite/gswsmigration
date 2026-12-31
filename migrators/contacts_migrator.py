"""
Google Contacts Migrator Engine.
Migrates personal address books, phone numbers, addresses, notes, and contact groups
via the Google People API v1.
"""

from typing import Any, Dict, List, Optional, Set
from googleapiclient.errors import HttpError
from core.auth import GoogleAuthManager
from core.config import AppConfig
from core.db import MigrationDB
from core.logger import get_logger
from core.rate_limiter import execute_with_backoff
from core.pause_manager import is_migration_paused

PERSON_FIELDS = (
    "names,emailAddresses,phoneNumbers,organizations,addresses,biographies,"
    "birthdays,events,userDefined,memberships,urls"
)


class ContactsMigrator:
    """Migrates Google Contacts and Contact Groups for a user pair."""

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

        self.source_people = self.auth_manager.get_source_service("people", "v1", self.source_user)
        self.target_people = self.auth_manager.get_dest_service("people", "v1", self.target_user)

        self.target_existing_emails: Set[str] = set()

    def _cache_existing_target_contacts(self) -> None:
        """Loads existing contact emails on destination to prevent duplicates."""
        if not self.config.contacts.deduplicate:
            return

        try:
            page_token = None
            while True:
                req = self.target_people.people().connections().list(
                    resourceName="people/me",
                    personFields="emailAddresses",
                    pageSize=1000,
                    pageToken=page_token,
                )
                resp = execute_with_backoff(req, max_retries=self.config.max_retries)
                connections = resp.get("connections", [])
                for conn in connections:
                    for email_obj in conn.get("emailAddresses", []):
                        val = email_obj.get("value", "").strip().lower()
                        if val:
                            self.target_existing_emails.add(val)

                page_token = resp.get("nextPageToken")
                if not page_token:
                    break
        except Exception as e:
            self.logger.warning(f"Could not cache existing target contacts: {e}")

    def list_all_source_contacts(self) -> List[Dict[str, Any]]:
        """Paginates through all contacts on source account."""
        contacts: List[Dict[str, Any]] = []
        page_token = None

        while True:
            req = self.source_people.people().connections().list(
                resourceName="people/me",
                personFields=PERSON_FIELDS,
                pageSize=500,
                pageToken=page_token,
            )
            resp = execute_with_backoff(req, max_retries=self.config.max_retries)
            contacts.extend(resp.get("connections", []))

            page_token = resp.get("nextPageToken")
            if not page_token:
                break

        return contacts

    def _sanitize_contact_for_create(self, person: Dict[str, Any]) -> Dict[str, Any]:
        """Strips read-only system metadata fields before calling createContact."""
        clean_body: Dict[str, Any] = {}

        allowed_fields = [
            "names",
            "emailAddresses",
            "phoneNumbers",
            "organizations",
            "addresses",
            "biographies",
            "birthdays",
            "events",
            "userDefined",
            "urls",
        ]

        for f in allowed_fields:
            if f in person and person[f]:
                field_list = []
                for item in person[f]:
                    # Remove read-only metadata inside each field item
                    sanitized_item = {k: v for k, v in item.items() if k not in ("metadata", "formattedType")}
                    if sanitized_item:
                        field_list.append(sanitized_item)
                if field_list:
                    clean_body[f] = field_list

        return clean_body

    def migrate_single_contact(self, person: Dict[str, Any]) -> bool:
        """Migrates a single contact record."""
        resource_name = person.get("resourceName", "")
        if not resource_name:
            return True

        if self.db.is_contact_migrated(self.source_user, resource_name):
            return True

        # Extract display name & primary email
        display_name = ""
        names = person.get("names", [])
        if names:
            display_name = names[0].get("displayName", "")

        primary_email = ""
        email_addresses = person.get("emailAddresses", [])
        if email_addresses:
            primary_email = email_addresses[0].get("value", "").strip().lower()

        if not display_name and primary_email:
            display_name = primary_email

        # Deduplication check
        if self.config.contacts.deduplicate and primary_email and primary_email in self.target_existing_emails:
            self.logger.debug(f"Contact '{display_name}' ({primary_email}) already exists on destination. Skipping.")
            self.db.record_contact_migration(
                self.source_user, resource_name, None, display_name, primary_email, "SKIPPED", "Duplicate email"
            )
            return True

        try:
            body = self._sanitize_contact_for_create(person)
            if not body:
                self.db.record_contact_migration(
                    self.source_user, resource_name, None, display_name, primary_email, "SKIPPED", "Empty body"
                )
                return True

            req = self.target_people.people().createContact(body=body)
            created = execute_with_backoff(req, max_retries=self.config.max_retries)
            target_res_name = created.get("resourceName")

            if primary_email:
                self.target_existing_emails.add(primary_email)

            self.db.record_contact_migration(
                source_user=self.source_user,
                source_resource_name=resource_name,
                target_resource_name=target_res_name,
                display_name=display_name,
                email_address=primary_email,
                status="SUCCESS",
            )
            return True

        except Exception as e:
            self.logger.error(f"Failed to migrate contact '{display_name}' for {self.source_user}: {e}")
            self.db.record_contact_migration(
                source_user=self.source_user,
                source_resource_name=resource_name,
                target_resource_name=None,
                display_name=display_name,
                email_address=primary_email,
                status="FAILED",
                error=str(e),
            )
            return False

    def list_all_source_other_contacts(self) -> List[Dict[str, Any]]:
        """Paginates through all 'Other contacts' on source account."""
        other_contacts: List[Dict[str, Any]] = []
        page_token = None

        other_svc = None
        if hasattr(self.auth_manager, "get_source_other_contacts_service"):
            other_svc = self.auth_manager.get_source_other_contacts_service(self.source_user)
        if not other_svc:
            try:
                creds = self.auth_manager.get_source_credentials(
                    self.source_user,
                    scopes=["https://www.googleapis.com/auth/contacts.other.readonly"]
                )
                from googleapiclient.discovery import build
                other_svc = build("people", "v1", credentials=creds, cache_discovery=False)
            except Exception as e:
                self.logger.debug(f"[{self.source_user}] Could not initialize source otherContacts service: {e}")
                return []

        try:
            while True:
                req = other_svc.otherContacts().list(
                    readMask="names,emailAddresses,phoneNumbers",
                    pageSize=1000,
                    pageToken=page_token,
                )
                resp = execute_with_backoff(req, max_retries=self.config.max_retries)
                items = resp.get("otherContacts", [])
                other_contacts.extend(items)

                page_token = resp.get("nextPageToken")
                if not page_token:
                    break
        except Exception as e:
            err_str = str(e)
            if "unauthorized_client" in err_str or "ACCESS_TOKEN_SCOPE_INSUFFICIENT" in err_str:
                self.logger.warning(
                    f"[{self.source_user}] ℹ️ 'Other contacts' skipped: To migrate Other Contacts, add scope "
                    "'https://www.googleapis.com/auth/contacts.other.readonly' to your service account "
                    "in Google Admin -> Security -> Access and data control -> API controls -> Manage Domain Wide Delegation."
                )
            else:
                self.logger.warning(f"[{self.source_user}] Could not fetch Other Contacts: {e}")

        return other_contacts

    def run(self) -> Dict[str, Any]:
        """Executes full Contacts and Other Contacts migration for this user."""
        self.logger.info(f"Starting Contacts migration: [cyan]{self.source_user}[/cyan] -> [green]{self.target_user}[/green]")
        self.db.update_user_status(self.source_user, contacts_status="IN_PROGRESS")

        if is_migration_paused(self.source_user):
            self.logger.info(f"[{self.source_user}] ⏸️ Contacts migration paused by operator.")
            self.db.update_user_status(self.source_user, overall_status="PAUSED", contacts_status="PAUSED")
            return {"total": 0, "migrated": 0, "failed": 0, "paused": True}

        self._cache_existing_target_contacts()
        all_contacts = self.list_all_source_contacts()
        standard_count = len(all_contacts)
        self.logger.info(f"[{self.source_user}] Found {standard_count} personal contacts to migrate.")

        other_contacts: List[Dict[str, Any]] = []
        if getattr(self.config.contacts, "include_other_contacts", True):
            other_contacts = self.list_all_source_other_contacts()
            self.logger.info(f"[{self.source_user}] Found {len(other_contacts)} 'Other contacts' to migrate.")

        total_contacts = standard_count + len(other_contacts)
        self.db.set_user_discovered_totals(self.source_user, contacts_count=total_contacts)

        success_count = 0
        failed_count = 0

        # 1. Migrate standard contacts
        for idx, contact in enumerate(all_contacts, 1):
            if is_migration_paused(self.source_user):
                self.logger.info(f"[{self.source_user}] ⏸️ Contacts migration paused by operator.")
                self.db.update_user_status(self.source_user, overall_status="PAUSED", contacts_status="PAUSED")
                return {"total": total_contacts, "migrated": success_count, "failed": failed_count, "paused": True}
            ok = self.migrate_single_contact(contact)
            if ok:
                success_count += 1
            else:
                failed_count += 1

        # 2. Migrate Other contacts
        for idx, contact in enumerate(other_contacts, 1):
            if is_migration_paused(self.source_user):
                self.logger.info(f"[{self.source_user}] ⏸️ Contacts migration paused by operator.")
                self.db.update_user_status(self.source_user, overall_status="PAUSED", contacts_status="PAUSED")
                return {"total": total_contacts, "migrated": success_count, "failed": failed_count, "paused": True}
            ok = self.migrate_single_contact(contact)
            if ok:
                success_count += 1
            else:
                failed_count += 1

        if is_migration_paused(self.source_user):
            final_status = "PAUSED"
        else:
            final_status = "SUCCESS" if failed_count == 0 else "PARTIAL"
        self.db.update_user_status(self.source_user, contacts_status=final_status)
        self.logger.info(
            f"Finished Contacts migration for {self.source_user}: {success_count} succeeded, {failed_count} failed ({len(other_contacts)} other contacts)."
        )

        return {"total": total_contacts, "migrated": success_count, "failed": failed_count, "other_contacts": len(other_contacts)}
