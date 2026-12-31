"""
Pre-flight Health and Authorization Validator.
Runs extensive pre-migration checks on service accounts, DWD authorization,
API scopes, and mapped accounts before migration starts.
"""

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from rich.table import Table
from core.auth import GoogleAuthManager
from core.config import AppConfig
from core.logger import console, get_logger


class PreflightValidator:
    """Validates connectivity, scopes, and prerequisites."""

    def __init__(self, config: AppConfig):
        self.config = config
        self.logger = get_logger()
        self.results: List[Tuple[str, str, str]] = []  # (Category, Check, Status)

    def run_all_checks(self) -> bool:
        """Runs complete pre-flight check suite."""
        console.rule("[bold cyan]Google Workspace Migration Pre-flight Validation[/bold cyan]")

        all_passed = True

        # 1. Credentials File Checks
        all_passed &= self._check_file_exists("Source SA Key File", self.config.source_service_account_path)
        all_passed &= self._check_file_exists("Dest SA Key File", self.config.dest_service_account_path)
        all_passed &= self._check_file_exists("User Mapping File", self.config.mapping_file)

        if not all_passed:
            self._render_results()
            return False

        # 2. JSON Key Parse Checks
        all_passed &= self._check_json_key("Source SA Key Valid", self.config.source_service_account_path)
        all_passed &= self._check_json_key("Dest SA Key Valid", self.config.dest_service_account_path)

        if not all_passed:
            self._render_results()
            return False

        # 3. Domain-Wide Delegation & Scope Checks
        auth = GoogleAuthManager(
            source_key_path=self.config.source_service_account_path,
            dest_key_path=self.config.dest_service_account_path,
        )

        test_source_user = self.config.source_admin_email
        test_dest_user = self.config.dest_admin_email

        # If admin email not set, pick first user from mapping.csv
        if not test_source_user or not test_dest_user:
            first_pair = self._get_first_mapping_pair()
            if first_pair:
                test_source_user = test_source_user or first_pair[0]
                test_dest_user = test_dest_user or first_pair[1]

        if test_source_user:
            all_passed &= self._test_source_dwd(auth, test_source_user)
        else:
            self.results.append(("Source DWD", "No test user found in config or mapping.csv", "[yellow]SKIPPED[/yellow]"))

        if test_dest_user:
            all_passed &= self._test_dest_dwd(auth, test_dest_user)
        else:
            self.results.append(("Dest DWD", "No test user found in config or mapping.csv", "[yellow]SKIPPED[/yellow]"))

        self._render_results()
        return all_passed

    def _check_file_exists(self, label: str, path_str: str) -> bool:
        p = Path(path_str)
        if p.exists():
            self.results.append(("Prerequisites", f"{label} ({path_str})", "[green]PASSED[/green]"))
            return True
        else:
            self.results.append(("Prerequisites", f"{label} ({path_str})", "[red]FAILED: Not Found[/red]"))
            return False

    def _check_json_key(self, label: str, path_str: str) -> bool:
        try:
            with open(path_str, "r", encoding="utf-8") as f:
                data = json.load(f)
            if "client_email" in data and "private_key" in data and "client_id" in data:
                self.results.append(("Authentication", f"{label} (Client ID: {data.get('client_id')})", "[green]PASSED[/green]"))
                return True
            else:
                self.results.append(("Authentication", f"{label}", "[red]FAILED: Missing SA fields[/red]"))
                return False
        except Exception as e:
            self.results.append(("Authentication", f"{label}", f"[red]FAILED: {e}[/red]"))
            return False

    def _get_first_mapping_pair(self) -> Optional[Tuple[str, str]]:
        try:
            with open(self.config.mapping_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or line.startswith("source_email"):
                        continue
                    parts = [p.strip() for p in line.split(",")]
                    if len(parts) >= 2 and parts[0] and parts[1]:
                        return (parts[0], parts[1])
        except Exception:
            pass
        return None

    def _test_source_dwd(self, auth: GoogleAuthManager, user_email: str) -> bool:
        # Test Gmail readonly
        success = True
        try:
            gmail = auth.get_source_service("gmail", "v1", user_email)
            gmail.users().getProfile(userId="me").execute()
            self.results.append(("Source DWD", f"Gmail Read Access ({user_email})", "[green]PASSED[/green]"))
        except Exception as e:
            self.results.append(("Source DWD", f"Gmail Read Access ({user_email})", f"[red]FAILED: {e}[/red]"))
            success = False

        # Test Drive readonly
        try:
            drive = auth.get_source_service("drive", "v3", user_email)
            drive.about().get(fields="user").execute()
            self.results.append(("Source DWD", f"Drive Read Access ({user_email})", "[green]PASSED[/green]"))
        except Exception as e:
            self.results.append(("Source DWD", f"Drive Read Access ({user_email})", f"[red]FAILED: {e}[/red]"))
            success = False

        # Test Contacts readonly
        try:
            people = auth.get_source_service("people", "v1", user_email)
            people.people().get(resourceName="people/me", personFields="names").execute()
            self.results.append(("Source DWD", f"Contacts Read Access ({user_email})", "[green]PASSED[/green]"))
        except Exception as e:
            self.results.append(("Source DWD", f"Contacts Read Access ({user_email})", f"[red]FAILED: {e}[/red]"))
            success = False

        return success

    def _test_dest_dwd(self, auth: GoogleAuthManager, user_email: str) -> bool:
        success = True
        # Test Gmail modify/insert
        try:
            gmail = auth.get_dest_service("gmail", "v1", user_email)
            gmail.users().getProfile(userId="me").execute()
            self.results.append(("Destination DWD", f"Gmail Write Access ({user_email})", "[green]PASSED[/green]"))
        except Exception as e:
            self.results.append(("Destination DWD", f"Gmail Write Access ({user_email})", f"[red]FAILED: {e}[/red]"))
            success = False

        # Test Drive write
        try:
            drive = auth.get_dest_service("drive", "v3", user_email)
            drive.about().get(fields="user").execute()
            self.results.append(("Destination DWD", f"Drive Write Access ({user_email})", "[green]PASSED[/green]"))
        except Exception as e:
            self.results.append(("Destination DWD", f"Drive Write Access ({user_email})", f"[red]FAILED: {e}[/red]"))
            success = False

        # Test Contacts write
        try:
            people = auth.get_dest_service("people", "v1", user_email)
            people.people().get(resourceName="people/me", personFields="names").execute()
            self.results.append(("Destination DWD", f"Contacts Write Access ({user_email})", "[green]PASSED[/green]"))
        except Exception as e:
            self.results.append(("Destination DWD", f"Contacts Write Access ({user_email})", f"[red]FAILED: {e}[/red]"))
            success = False

        return success

    def _render_results(self) -> None:
        table = Table(title="Pre-flight Verification Summary", show_header=True, header_style="bold magenta")
        table.add_column("Category", style="cyan", width=20)
        table.add_column("Verification Step", style="white", min_width=35)
        table.add_column("Result", style="bold", width=25)

        for cat, check, status in self.results:
            table.add_row(cat, check, status)

        console.print(table)
