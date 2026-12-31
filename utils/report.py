"""
Executive and Technical Migration Reporting Engine.
Produces Markdown, HTML, and rich terminal summaries of cross-domain migrations.
"""

from datetime import datetime
from pathlib import Path
from typing import Any, Dict
from rich.table import Table
from core.db import MigrationDB
from core.logger import console


def format_bytes(size_bytes: int) -> str:
    """Formats bytes into human readable KB/MB/GB."""
    if size_bytes <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    unit_idx = 0
    val = float(size_bytes)
    while val >= 1024.0 and unit_idx < len(units) - 1:
        val /= 1024.0
        unit_idx += 1
    return f"{val:.2f} {units[unit_idx]}"


def print_terminal_dashboard(db: MigrationDB) -> None:
    """Renders a live rich terminal dashboard of migration progress."""
    stats = db.get_summary_stats()

    console.rule("[bold cyan]Google Workspace Migration Live Status[/bold cyan]")

    # User Summary
    user_table = Table(title="Accounts Progress", show_header=True, header_style="bold blue")
    user_table.add_column("Total Mapped", justify="center")
    user_table.add_column("Completed", justify="center", style="green")
    user_table.add_column("In Progress", justify="center", style="yellow")
    user_table.add_column("Pending", justify="center", style="cyan")
    user_table.add_column("Failed", justify="center", style="red")

    u = stats.get("users", {})
    user_table.add_row(
        str(stats.get("total_users", 0)),
        str(u.get("COMPLETED", 0)),
        str(u.get("IN_PROGRESS", 0)),
        str(u.get("PENDING", 0)),
        str(u.get("FAILED", 0)),
    )
    console.print(user_table)

    # Asset Summary
    asset_table = Table(title="Asset Migration Metrics", show_header=True, header_style="bold magenta")
    asset_table.add_column("Service", style="cyan")
    asset_table.add_column("Successfully Migrated", justify="right", style="green")
    asset_table.add_column("Skipped", justify="right", style="yellow")
    asset_table.add_column("Failed", justify="right", style="red")
    asset_table.add_column("Data Volume", justify="right", style="bold")

    # Mail
    emails = stats.get("emails", {})
    asset_table.add_row(
        "Gmail Messages",
        f"{emails.get('SUCCESS', 0):,}",
        f"{emails.get('SKIPPED', 0):,}",
        f"{emails.get('FAILED', 0):,}",
        "—",
    )

    # Drive
    drive = stats.get("drive", {})
    drive_succ = drive.get("SUCCESS", {})
    drive_skip = drive.get("SKIPPED", {})
    drive_fail = drive.get("FAILED", {})
    total_bytes = drive_succ.get("bytes", 0)

    asset_table.add_row(
        "Google Drive Files",
        f"{drive_succ.get('count', 0):,}",
        f"{drive_skip.get('count', 0):,}",
        f"{drive_fail.get('count', 0):,}",
        format_bytes(total_bytes),
    )

    # Contacts
    contacts = stats.get("contacts", {})
    asset_table.add_row(
        "Google Contacts",
        f"{contacts.get('SUCCESS', 0):,}",
        f"{contacts.get('SKIPPED', 0):,}",
        f"{contacts.get('FAILED', 0):,}",
        "—",
    )

    console.print(asset_table)


def generate_migration_report(db: MigrationDB, report_dir: str = "reports") -> Path:
    """Generates Markdown and HTML audit reports."""
    stats = db.get_summary_stats()
    failures = db.get_failed_items()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    Path(report_dir).mkdir(parents=True, exist_ok=True)
    md_file = Path(report_dir) / f"migration_report_{timestamp}.md"
    html_file = Path(report_dir) / f"migration_report_{timestamp}.html"

    # Markdown content
    md = f"""# Google Workspace Cross-Domain Migration Audit Report

**Generated:** {now_str}  
**Database:** `{db.db_path}`

---

## 1. Executive Summary

| Metric | Total |
|---|---|
| **Total Users Mapped** | {stats.get('total_users', 0)} |
| **Completed Users** | {stats.get('users', {}).get('COMPLETED', 0)} |
| **Users In Progress** | {stats.get('users', {}).get('IN_PROGRESS', 0)} |
| **Users Pending** | {stats.get('users', {}).get('PENDING', 0)} |
| **Users Failed** | {stats.get('users', {}).get('FAILED', 0)} |

---

## 2. Workload Breakdown

### 📧 Gmail (Messages & Threads)
- **Migrated Successfully:** {stats.get('emails', {}).get('SUCCESS', 0):,}
- **Skipped (Empty/Duplicates):** {stats.get('emails', {}).get('SKIPPED', 0):,}
- **Failed:** {stats.get('emails', {}).get('FAILED', 0):,}

### 📁 Google Drive (Files & Folders)
- **Migrated Files:** {stats.get('drive', {}).get('SUCCESS', {}).get('count', 0):,}
- **Total Data Transferred:** {format_bytes(stats.get('drive', {}).get('SUCCESS', {}).get('bytes', 0))}
- **Failed Files:** {stats.get('drive', {}).get('FAILED', {}).get('count', 0):,}

### 📇 Google Contacts
- **Migrated Contacts:** {stats.get('contacts', {}).get('SUCCESS', 0):,}
- **Skipped / Duplicates:** {stats.get('contacts', {}).get('SKIPPED', 0):,}
- **Failed Contacts:** {stats.get('contacts', {}).get('FAILED', 0):,}

---

## 3. Failure Log & Retry Information

- **Failed Emails:** {len(failures.get('emails', []))}
- **Failed Drive Files:** {len(failures.get('files', []))}
- **Failed Contacts:** {len(failures.get('contacts', []))}

*To re-attempt failed items automatically without re-transferring successful data, execute:*
```bash
python cli.py retry
```
"""

    with open(md_file, "w", encoding="utf-8") as f:
        f.write(md)

    console.print(f"[bold green]Report generated:[/bold green] [cyan]{md_file}[/cyan]")
    return md_file


Tuple_Path = Path
