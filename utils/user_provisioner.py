import os
import json
from pathlib import Path
import secrets
import string
from typing import Any, Dict, List, Optional
from googleapiclient.errors import HttpError
from core.auth import GoogleAuthManager
from core.config import AppConfig
from core.logger import console, get_logger


def generate_temp_password(length: int = 16) -> str:
    """Generates a secure temporary password satisfying Google Workspace requirements."""
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*"
    while True:
        pwd = "".join(secrets.choice(alphabet) for _ in range(length))
        if (any(c.islower() for c in pwd)
                and any(c.isupper() for c in pwd)
                and any(c.isdigit() for c in pwd)
                and any(c in "!@#$%^&*" for c in pwd)):
            return pwd


class UserProvisioner:
    """Provisions users on destination tenant matching source user identities."""

    def __init__(self, config: AppConfig):
        self.config = config
        self.logger = get_logger()
        self.auth = GoogleAuthManager(
            config.source_service_account_path,
            config.dest_service_account_path,
        )

    def provision_all(
        self,
        target_domain: Optional[str] = None,
        dest_admin_email: Optional[str] = None,
        source_admin_email: Optional[str] = None,
        source_users: Optional[List[Dict[str, Any]]] = None,
        default_password: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Reads source users and provisions them on target domain with identical display names.
        """
        dest_admin = (dest_admin_email or self.config.dest_admin_email or "").strip().lower()
        if not dest_admin or "@" not in dest_admin:
            raise ValueError("Destination Super Admin email must be provided.")

        if not target_domain:
            target_domain = dest_admin.split("@")[1]
        target_domain = target_domain.strip().lower()

        src_admin = (source_admin_email or self.config.source_admin_email or "").strip().lower()

        # Load Client ID from service account JSON for clear error reporting
        client_id = ""
        try:
            key_p = Path(self.config.dest_service_account_path)
            if key_p.exists():
                with open(key_p, "r", encoding="utf-8") as f:
                    client_id = json.load(f).get("client_id", "")
        except Exception:
            pass

        # 1. Obtain Source Users
        src_users: List[Dict[str, Any]] = []
        if source_users:
            src_users = list(source_users)
        else:
            if src_admin and not src_admin.endswith("source-domain.com"):
                try:
                    src_admin_svc = self.auth.get_admin_service(
                        self.config.source_service_account_path,
                        src_admin,
                    )
                    src_dom = src_admin.split("@")[1]
                    page_token = None
                    while True:
                        resp = src_admin_svc.users().list(
                            domain=src_dom,
                            maxResults=500,
                            pageToken=page_token,
                            projection="full",
                        ).execute()
                        src_users.extend(resp.get("users", []))
                        page_token = resp.get("nextPageToken")
                        if not page_token:
                            break
                except Exception as ex:
                    self.logger.warning(f"Could not fetch source users from Directory API: {ex}")

            if not src_users and os.path.exists(self.config.mapping_file):
                try:
                    from cli import parse_mapping_csv
                    for j in parse_mapping_csv(self.config.mapping_file):
                        src_users.append({
                            "primaryEmail": j["source_user"],
                            "name": {"fullName": j["source_user"].split("@")[0].capitalize()}
                        })
                except Exception:
                    pass

        if not src_users:
            raise ValueError(f"No source users provided or found to provision on @{target_domain}.")

        # 2. Connect to Destination Google Workspace Directory API
        try:
            dst_admin_svc = self.auth.get_admin_service(
                self.config.dest_service_account_path,
                dest_admin,
            )
        except Exception as e:
            err = str(e)
            if "unauthorized_client" in err or "access_denied" in err:
                raise ValueError(
                    f"Google Workspace rejected authorization (unauthorized_client) for '{dest_admin}'. "
                    f"Make sure Client ID '{client_id}' is added in destination Google Admin (admin.google.com -> "
                    f"Security -> API Controls -> Manage Domain-wide Delegation) for tenant '{target_domain}' with scope: "
                    f"https://www.googleapis.com/auth/admin.directory.user"
                )
            elif "invalid_grant" in err or "Invalid email or User ID" in err:
                raise ValueError(
                    f"Super Admin account '{dest_admin}' does not exist on Google Workspace for '{target_domain}'. "
                    f"Please enter an existing Google Workspace Super Admin email address."
                )
            raise ValueError(f"Destination Google Admin connection failed: {err}")

        # 3. Fetch existing users on destination domain to avoid duplicate creation
        dst_existing_emails = set()
        page_token = None
        try:
            while True:
                resp = dst_admin_svc.users().list(
                    domain=target_domain,
                    maxResults=500,
                    pageToken=page_token,
                ).execute()
                for u in resp.get("users", []):
                    dst_existing_emails.add(u.get("primaryEmail", "").strip().lower())
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break
        except Exception as e:
            err = str(e)
            if "unauthorized_client" in err or "access_denied" in err:
                raise ValueError(
                    f"Google Workspace rejected authorization (unauthorized_client) for '{dest_admin}'. "
                    f"Make sure Client ID '{client_id}' is added in destination Google Admin (admin.google.com -> "
                    f"Security -> API Controls -> Manage Domain-wide Delegation) for tenant '{target_domain}' with scope: "
                    f"https://www.googleapis.com/auth/admin.directory.user"
                )
            elif "invalid_grant" in err or "Invalid email or User ID" in err:
                raise ValueError(
                    f"Super Admin account '{dest_admin}' does not exist on Google Workspace for '{target_domain}'. "
                    f"Please enter an existing Google Workspace Super Admin email address."
                )
            self.logger.warning(f"Could not list target users (proceeding with insert): {e}")

        # Pre-fetch exact source directory profiles if source admin is available
        source_name_map: Dict[str, Dict[str, str]] = {}
        if src_admin and "@" in src_admin and not src_admin.endswith("source-domain.com"):
            try:
                src_admin_svc = self.auth.get_admin_service(
                    self.config.source_service_account_path,
                    src_admin,
                )
                src_dom = src_admin.split("@")[1]
                page_token = None
                while True:
                    resp = src_admin_svc.users().list(
                        domain=src_dom,
                        maxResults=500,
                        pageToken=page_token,
                        projection="full",
                    ).execute()
                    for su in resp.get("users", []):
                        em = su.get("primaryEmail", "").strip().lower()
                        n_obj = su.get("name", {})
                        if em:
                            source_name_map[em] = {
                                "givenName": n_obj.get("givenName", ""),
                                "familyName": n_obj.get("familyName", ""),
                                "fullName": n_obj.get("fullName", ""),
                            }
                    page_token = resp.get("nextPageToken")
                    if not page_token:
                        break
            except Exception as ex:
                self.logger.warning(f"Could not pre-fetch source names from Directory API: {ex}")

        # 4. Provision matching user identities on destination
        results: List[Dict[str, Any]] = []

        for u in src_users:
            src_email = (u.get("primaryEmail") or u.get("email") or "").strip().lower()
            if not src_email or "@" not in src_email:
                continue
            src_prefix = src_email.split("@")[0]
            dst_email = f"{src_prefix}@{target_domain}"

            # 1. Resolve exact givenName, familyName, and fullName
            given_name = ""
            family_name = ""
            full_name = ""

            if src_email in source_name_map:
                given_name = source_name_map[src_email].get("givenName", "")
                family_name = source_name_map[src_email].get("familyName", "")
                full_name = source_name_map[src_email].get("fullName", "")

            if not given_name:
                given_name = u.get("given_name") or ""
                family_name = u.get("family_name") or ""
                name_val = u.get("name")
                if isinstance(name_val, dict):
                    given_name = given_name or name_val.get("givenName") or ""
                    family_name = family_name or name_val.get("familyName") or ""
                    full_name = full_name or name_val.get("fullName") or ""
                elif isinstance(name_val, str) and name_val.strip():
                    full_name = full_name or name_val.strip()

            if not given_name and full_name:
                parts = full_name.split(None, 1)
                given_name = parts[0]
                family_name = parts[1] if len(parts) > 1 else ""

            if not given_name:
                given_name = src_prefix.capitalize()
            if not family_name:
                family_name = src_prefix.capitalize()
            if not full_name:
                full_name = f"{given_name} {family_name}".strip()

            if dst_email in dst_existing_emails:
                try:
                    dst_admin_svc.users().update(
                        userKey=dst_email,
                        body={
                            "primaryEmail": dst_email,
                            "name": {
                                "givenName": given_name,
                                "familyName": family_name,
                            }
                        }
                    ).execute()
                    self.logger.info(f"Updated display name for existing user {dst_email} to '{full_name}'.")
                    results.append({
                        "source_email": src_email,
                        "target_email": dst_email,
                        "display_name": full_name,
                        "status": "UPDATED_NAME",
                    })
                except Exception as ex:
                    self.logger.info(f"User {dst_email} already exists on destination (name sync note: {ex}).")
                    results.append({
                        "source_email": src_email,
                        "target_email": dst_email,
                        "display_name": full_name,
                        "status": "EXISTING",
                    })
                continue

            pwd = default_password if default_password else generate_temp_password()
            new_user_body = {
                "primaryEmail": dst_email,
                "name": {
                    "givenName": given_name,
                    "familyName": family_name,
                },
                "password": pwd,
                "changePasswordAtNextLogin": True,
            }

            try:
                created = dst_admin_svc.users().insert(body=new_user_body).execute()
                self.logger.info(f"Created user {dst_email} ('{full_name}') on destination.")
                dst_existing_emails.add(dst_email)
                results.append({
                    "source_email": src_email,
                    "target_email": dst_email,
                    "display_name": full_name,
                    "temp_password": pwd,
                    "status": "CREATED",
                })
            except HttpError as he:
                if he.resp.status == 409 or "Entity already exists" in str(he) or "duplicate" in str(he).lower():
                    # Update display name on existing account
                    try:
                        dst_admin_svc.users().update(
                            userKey=dst_email,
                            body={
                                "primaryEmail": dst_email,
                                "name": {
                                    "givenName": given_name,
                                    "familyName": family_name,
                                }
                            }
                        ).execute()
                    except Exception:
                        pass
                    results.append({
                        "source_email": src_email,
                        "target_email": dst_email,
                        "display_name": full_name,
                        "status": "UPDATED_NAME",
                    })
                else:
                    self.logger.error(f"Failed to create user {dst_email}: {he}")
                    results.append({
                        "source_email": src_email,
                        "target_email": dst_email,
                        "display_name": full_name,
                        "status": "FAILED",
                        "error": str(he),
                    })
            except Exception as e:
                self.logger.error(f"Failed to create user {dst_email}: {e}")
                results.append({
                    "source_email": src_email,
                    "target_email": dst_email,
                    "display_name": full_name,
                    "status": "FAILED",
                    "error": str(e),
                })

        return results

    def sync_display_names(
        self,
        pairs: List[Dict[str, str]],
        dest_admin_email: Optional[str] = None,
        source_admin_email: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Directly syncs display names from source Google Workspace to destination for given pairs."""
        results: List[Dict[str, Any]] = []
        if not pairs:
            return results

        first_src = pairs[0].get("source_user") or pairs[0].get("source_email") or ""
        first_dst = pairs[0].get("target_user") or pairs[0].get("target_email") or ""

        src_dom = first_src.split("@")[1] if "@" in first_src else self.config.domains.source_domain
        dst_dom = first_dst.split("@")[1] if "@" in first_dst else self.config.domains.dest_domain

        src_admin = (source_admin_email or self.config.source_admin_email or f"admin@{src_dom}").strip().lower()
        dest_admin = (dest_admin_email or self.config.dest_admin_email or f"admin@{dst_dom}").strip().lower()

        src_admin_svc = self.auth.get_admin_service(self.config.source_service_account_path, src_admin)
        dst_admin_svc = self.auth.get_admin_service(self.config.dest_service_account_path, dest_admin)

        for p in pairs:
            src_user = (p.get("source_user") or p.get("source_email") or "").strip().lower()
            dst_user = (p.get("target_user") or p.get("target_email") or "").strip().lower()
            if not src_user or not dst_user:
                continue

            try:
                u_src = src_admin_svc.users().get(userKey=src_user).execute()
                n_src = u_src.get("name", {})
                given_name = n_src.get("givenName")
                family_name = n_src.get("familyName")
                full_name = n_src.get("fullName") or f"{given_name} {family_name}".strip()

                if not given_name:
                    given_name = src_user.split("@")[0].capitalize()
                if not family_name:
                    family_name = src_user.split("@")[0].capitalize()

                dst_admin_svc.users().update(
                    userKey=dst_user,
                    body={
                        "primaryEmail": dst_user,
                        "name": {
                            "givenName": given_name,
                            "familyName": family_name,
                        }
                    }
                ).execute()

                self.logger.info(f"Successfully synced display name '{full_name}' from {src_user} to {dst_user}.")
                results.append({
                    "source_email": src_user,
                    "target_email": dst_user,
                    "display_name": full_name,
                    "status": "SUCCESS",
                })
            except Exception as e:
                self.logger.error(f"Failed to sync display name for {src_user} -> {dst_user}: {e}")
                results.append({
                    "source_email": src_user,
                    "target_email": dst_user,
                    "status": "FAILED",
                    "error": str(e),
                })

        return results
