"""
Automated User Discovery and Mapping Generator.
Queries the Source Google Workspace tenant via Admin SDK Directory API,
retrieves active organization users, and generates a pre-populated mapping.csv.
"""

from pathlib import Path
from typing import List, Optional
from core.auth import GoogleAuthManager
from core.config import AppConfig
from core.logger import console, get_logger


def discover_users(
    config: AppConfig,
    target_domain: Optional[str] = None,
    output_csv: str = "mapping.csv",
    include_suspended: bool = False,
) -> int:
    """Discovers all users in the source domain and outputs mapping.csv."""
    logger = get_logger()
    console.rule("[bold cyan]Automated Source Tenant User Discovery[/bold cyan]")

    if not config.source_admin_email:
        console.print("[bold red]Error:[/bold red] 'credentials.source_admin_email' must be configured in config.yaml.")
        return 0

    auth = GoogleAuthManager(
        source_key_path=config.source_service_account_path,
        dest_key_path=config.dest_service_account_path,
    )

    try:
        admin_service = auth.get_admin_service(
            config.source_service_account_path,
            config.source_admin_email,
        )

        users_list = []
        page_token = None

        logger.info(f"Querying users from source domain impersonating admin: {config.source_admin_email}")

        while True:
            req = admin_service.users().list(
                customer="my_customer",
                maxResults=500,
                pageToken=page_token,
                orderBy="email",
            )
            resp = req.execute()
            items = resp.get("users", [])
            for u in items:
                primary_email = u.get("primaryEmail", "")
                is_suspended = u.get("suspended", False)
                if not include_suspended and is_suspended:
                    continue
                users_list.append(primary_email)

            page_token = resp.get("nextPageToken")
            if not page_token:
                break

        logger.info(f"Discovered {len(users_list)} users in source domain.")

        # Determine target domain from config or argument
        if not target_domain:
            if config.dest_admin_email and "@" in config.dest_admin_email:
                target_domain = config.dest_admin_email.split("@")[1]
            else:
                target_domain = "target-domain.com"

        csv_lines = ["source_email,target_email,migrate_mail,migrate_drive,migrate_contacts\n"]
        for email in users_list:
            prefix = email.split("@")[0]
            target_email = f"{prefix}@{target_domain}"
            csv_lines.append(f"{email},{target_email},true,true,true\n")

        with open(output_csv, "w", encoding="utf-8") as f:
            f.writelines(csv_lines)

        console.print(
            f"[bold green]Successfully generated {output_csv} with {len(users_list)} users![/bold green] "
            f"(Target domain: [bold cyan]@{target_domain}[/bold cyan])"
        )
        return len(users_list)

    except Exception as e:
        logger.error(f"Failed to discover users via Admin SDK Directory API: {e}")
        console.print(f"[bold red]Discovery Failed:[/bold red] {e}")
        return 0


def fetch_directory_users(
    key_path: str,
    admin_email: str,
    domain: Optional[str] = None,
    include_suspended: bool = False,
) -> List[dict]:
    """Fetches users from Google Workspace Directory API for a specific tenant."""
    logger = get_logger()
    auth = GoogleAuthManager(source_key_path=key_path, dest_key_path=key_path)
    admin_service = auth.get_admin_service(key_path, admin_email)

    users_list = []
    page_token = None

    while True:
        kwargs = {"customer": "my_customer", "maxResults": 500, "orderBy": "email"}
        if page_token:
            kwargs["pageToken"] = page_token
        if domain:
            kwargs["domain"] = domain
            kwargs.pop("customer", None)

        try:
            req = admin_service.users().list(**kwargs)
            resp = req.execute()
        except Exception:
            if "domain" in kwargs:
                kwargs.pop("domain", None)
                kwargs["customer"] = "my_customer"
                req = admin_service.users().list(**kwargs)
                resp = req.execute()
            else:
                raise

        items = resp.get("users", [])
        for u in items:
            primary_email = u.get("primaryEmail", "")
            is_suspended = u.get("suspended", False)
            if not include_suspended and is_suspended:
                continue
            name_obj = u.get("name", {})
            given_name = name_obj.get("givenName", "")
            family_name = name_obj.get("familyName", "")
            full_name = name_obj.get("fullName") or f"{given_name} {family_name}".strip()
            users_list.append({
                "email": primary_email,
                "name": full_name or primary_email.split("@")[0],
                "given_name": given_name,
                "family_name": family_name,
                "suspended": is_suspended,
            })

        page_token = resp.get("nextPageToken")
        if not page_token:
            break

    return users_list

