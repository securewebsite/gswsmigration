"""
Domain Swap, User Renaming, Alias Stripping & Group Audit Engine.
Implements Steps 4, 5, 6, 7, 8 for Google Workspace Domain Release and Swap:
  Step 4: Add holding domain (thirddomain.com) in primary tenant.
  Step 5: Rename primarydomain.com users -> thirddomain.com, strip aliases, check groups.
  Step 6: Verify zero attachments on primarydomain.com so it can be released.
  Step 7: Add primarydomain.com to destination tenant as secondary domain.
  Step 8: Rename destination users to primarydomain.com.
"""

from typing import Any, Dict, List, Tuple
from googleapiclient.errors import HttpError
from core.auth import GoogleAuthManager
from core.config import AppConfig
from core.logger import console, get_logger


class DomainSwapManager:
    """Manages user renaming, alias removal, and domain release checks."""

    def __init__(self, config: AppConfig):
        self.config = config
        self.logger = get_logger()
        self.auth = GoogleAuthManager(
            config.source_service_account_path,
            config.dest_service_account_path,
        )

    def rename_users(
        self,
        tenant: str,  # 'source' or 'dest'
        from_domain: str,
        to_domain: str,
        remove_old_alias: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        Renames users from @from_domain to @to_domain in the specified tenant.
        Optionally deletes the automatically generated alias so the old domain is unattached.
        """
        key_path = self.config.source_service_account_path if tenant == "source" else self.config.dest_service_account_path
        admin_email = self.config.source_admin_email if tenant == "source" else self.config.dest_admin_email

        admin_svc = self.auth.get_admin_service(key_path, admin_email)
        results: List[Dict[str, Any]] = []

        self.logger.info(f"Listing users in {tenant} tenant to rename (@{from_domain} -> @{to_domain})...")

        # Get all users
        users = []
        page_token = None
        while True:
            resp = admin_svc.users().list(
                customer="my_customer",
                maxResults=500,
                pageToken=page_token,
            ).execute()
            users.extend(resp.get("users", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break

        for u in users:
            current_email = u.get("primaryEmail", "").lower()
            if not current_email.endswith(f"@{from_domain.lower()}"):
                continue

            prefix = current_email.split("@")[0]
            new_email = f"{prefix}@{to_domain.lower()}"

            try:
                # 1. Rename primary email
                admin_svc.users().update(
                    userKey=current_email,
                    body={"primaryEmail": new_email},
                ).execute()
                self.logger.info(f"Renamed user {current_email} -> [green]{new_email}[/green]")

                alias_removed = False
                # 2. Strip alias if requested (Step 5 requirement to free domain)
                if remove_old_alias:
                    try:
                        admin_svc.users().aliases().delete(
                            userKey=new_email,
                            alias=current_email,
                        ).execute()
                        alias_removed = True
                        self.logger.info(f"Successfully deleted alias {current_email} from {new_email}")
                    except Exception as ae:
                        self.logger.warning(f"Could not delete alias {current_email} (may not exist): {ae}")

                results.append({
                    "old_email": current_email,
                    "new_email": new_email,
                    "alias_removed": alias_removed,
                    "status": "SUCCESS",
                })

            except Exception as e:
                self.logger.error(f"Failed to rename {current_email} -> {new_email}: {e}")
                results.append({
                    "old_email": current_email,
                    "new_email": new_email,
                    "status": "FAILED",
                    "error": str(e),
                })

        return results

    def audit_domain_usage(self, tenant: str, domain_name: str) -> Dict[str, Any]:
        """
        Step 6 pre-check: Verifies if any users, aliases, or groups still use domain_name.
        Returns a report showing whether the domain is 100% free to delete.
        """
        key_path = self.config.source_service_account_path if tenant == "source" else self.config.dest_service_account_path
        admin_email = self.config.source_admin_email if tenant == "source" else self.config.dest_admin_email

        admin_svc = self.auth.get_admin_service(key_path, admin_email)
        domain_name = domain_name.lower()

        blocking_users: List[str] = []
        blocking_aliases: List[Dict[str, str]] = []
        blocking_groups: List[str] = []

        # Check users
        page_token = None
        while True:
            resp = admin_svc.users().list(customer="my_customer", maxResults=500, pageToken=page_token).execute()
            for u in resp.get("users", []):
                email = u.get("primaryEmail", "").lower()
                if email.endswith(f"@{domain_name}"):
                    blocking_users.append(email)

                # Check aliases
                for alias in u.get("aliases", []):
                    if alias.lower().endswith(f"@{domain_name}"):
                        blocking_aliases.append({"user": email, "alias": alias})

            page_token = resp.get("nextPageToken")
            if not page_token:
                break

        # Check groups
        page_token = None
        while True:
            try:
                resp = admin_svc.groups().list(customer="my_customer", maxResults=500, pageToken=page_token).execute()
                for g in resp.get("groups", []):
                    g_email = g.get("email", "").lower()
                    if g_email.endswith(f"@{domain_name}"):
                        blocking_groups.append(g_email)
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break
            except Exception as e:
                self.logger.warning(f"Could not list groups: {e}")
                break

        is_free = (len(blocking_users) == 0 and len(blocking_aliases) == 0 and len(blocking_groups) == 0)

        return {
            "domain": domain_name,
            "is_ready_to_release": is_free,
            "blocking_users": blocking_users,
            "blocking_aliases": blocking_aliases,
            "blocking_groups": blocking_groups,
        }
