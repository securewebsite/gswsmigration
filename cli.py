#!/usr/bin/env python3
"""
Enterprise Google Workspace Cross-Domain Automated Migration Suite.
CLI entrypoint orchestrating pre-flight verification, user discovery,
concurrent migration workers, live tracking, and audit reporting.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional
import click
from core.auth import GoogleAuthManager
from core.config import AppConfig, load_config
from core.db import MigrationDB
from core.logger import console, get_logger, setup_logger
from core.pause_manager import is_migration_paused
from migrators.contacts_migrator import ContactsMigrator
from migrators.drive_migrator import DriveMigrator
from migrators.mail_migrator import MailMigrator
from migrators.chat_migrator import ChatMigrator
from utils.discovery import discover_users
from utils.report import generate_migration_report, print_terminal_dashboard
from utils.validator import PreflightValidator


def parse_mapping_csv(file_path: str) -> List[Dict[str, Any]]:
    """Reads mapping.csv and yields clean user jobs."""
    jobs = []
    p = Path(file_path)
    if not p.exists():
        return jobs

    with open(p, "r", encoding="utf-8") as f:
        reader = csv.reader(f)
        for line_num, row in enumerate(reader, 1):
            if not row or not row[0] or row[0].strip().startswith("#"):
                continue
            if row[0].strip().lower() == "source_email":
                continue

            src = row[0].strip().lower()
            tgt = row[1].strip().lower() if len(row) > 1 else ""
            if not src or not tgt:
                continue

            migrate_mail = True if len(row) <= 2 else row[2].strip().lower() in ("true", "1", "yes")
            migrate_drive = True if len(row) <= 3 else row[3].strip().lower() in ("true", "1", "yes")
            migrate_contacts = True if len(row) <= 4 else row[4].strip().lower() in ("true", "1", "yes")
            migrate_calendar = True if len(row) <= 5 else row[5].strip().lower() in ("true", "1", "yes")
            migrate_chat = False
            query = None
            if len(row) > 6 and row[6].strip():
                col6 = row[6].strip().lower()
                if col6 in ("true", "false", "1", "0", "yes", "no"):
                    migrate_chat = col6 in ("true", "1", "yes")
                    query = row[7].strip() if len(row) > 7 and row[7].strip() else None
                else:
                    query = row[6].strip()

            jobs.append({
                "source_user": src,
                "target_user": tgt,
                "migrate_mail": migrate_mail,
                "migrate_drive": migrate_drive,
                "migrate_contacts": migrate_contacts,
                "migrate_calendar": migrate_calendar,
                "migrate_chat": migrate_chat,
                "query": query,
            })

    return jobs


def migrate_single_user_job(
    job: Dict[str, Any],
    config: AppConfig,
    auth_manager: GoogleAuthManager,
    db: MigrationDB,
) -> bool:
    """Worker function executing migration for one user across all enabled services."""
    source_user = job["source_user"]
    target_user = job["target_user"]
    logger = get_logger()

    if is_migration_paused(source_user):
        logger.info(f"[{source_user}] Migration is paused; skipping execution.")
        db.update_user_status(source_user, overall_status="PAUSED")
        return False

    logger.info(f"==> [START] Processing account: {source_user} -> {target_user}")

    mail_enabled = bool(job.get("migrate_mail", False) and config.mail.enabled)
    drive_enabled = bool(job.get("migrate_drive", True) and config.drive.enabled)
    contacts_enabled = bool(job.get("migrate_contacts", True) and config.contacts.enabled)
    calendar_enabled = bool(job.get("migrate_calendar", True) and config.calendar.enabled)
    chat_enabled = bool(job.get("migrate_chat", False) and config.chat.enabled)

    cur_status = db.get_user_status(source_user) or {}
    mail_st = cur_status.get("mail_status") if cur_status.get("mail_status") in ("SUCCESS", "SKIPPED") else ("PENDING" if mail_enabled else "SKIPPED")
    drive_st = cur_status.get("drive_status") if cur_status.get("drive_status") in ("SUCCESS", "SKIPPED") else ("PENDING" if drive_enabled else "SKIPPED")
    contacts_st = cur_status.get("contacts_status") if cur_status.get("contacts_status") in ("SUCCESS", "SKIPPED") else ("PENDING" if contacts_enabled else "SKIPPED")
    cal_st = cur_status.get("calendar_status") if cur_status.get("calendar_status") in ("SUCCESS", "SKIPPED") else ("PENDING" if calendar_enabled else "SKIPPED")
    chat_st = cur_status.get("chat_status") if cur_status.get("chat_status") in ("SUCCESS", "SKIPPED") else ("PENDING" if chat_enabled else "SKIPPED")

    db.register_user(
        source_user,
        target_user,
        mail_status=mail_st,
        drive_status=drive_st,
        contacts_status=contacts_st,
        calendar_status=cal_st,
        chat_status=chat_st,
    )
    db.update_user_status(
        source_user,
        overall_status="IN_PROGRESS",
        mail_status=mail_st,
        drive_status=drive_st,
        contacts_status=contacts_st,
        calendar_status=cal_st,
        chat_status=chat_st,
    )

    user_success = True
    any_service_run = False

    # 0. Sync Account Display Name from Source to Destination (Google Workspace Directory Profile)
    try:
        src_dom = source_user.split("@")[1]
        dst_dom = target_user.split("@")[1]
        src_adm = config.source_admin_email or f"admin@{src_dom}"
        dst_adm = config.dest_admin_email or f"admin@{dst_dom}"

        src_admin_svc = auth_manager.get_admin_service(config.source_service_account_path, src_adm)
        dst_admin_svc = auth_manager.get_admin_service(config.dest_service_account_path, dst_adm)

        u_src = src_admin_svc.users().get(userKey=source_user).execute()
        src_name = u_src.get("name", {})
        given_name = src_name.get("givenName")
        family_name = src_name.get("familyName")
        full_name = src_name.get("fullName") or f"{given_name} {family_name}".strip()

        if given_name or family_name:
            dst_admin_svc.users().update(
                userKey=target_user,
                body={
                    "primaryEmail": target_user,
                    "name": {
                        "givenName": given_name or source_user.split("@")[0].capitalize(),
                        "familyName": family_name or source_user.split("@")[0].capitalize(),
                    }
                }
            ).execute()
            logger.info(f"[{source_user} -> {target_user}] Successfully synced display name '{full_name}' to destination Google Workspace profile.")
    except Exception as e:
        logger.debug(f"[{source_user}] Profile display name sync note: {e}")

    # 1. Mail Migration
    if mail_enabled:
        if is_migration_paused(source_user):
            logger.info(f"[{source_user}] Migration paused before Mail.")
            db.update_user_status(source_user, overall_status="PAUSED")
            return False
        any_service_run = True
        try:
            migrator = MailMigrator(source_user, target_user, auth_manager, db, config)
            res = migrator.run(query=job.get("query"))
            if is_migration_paused(source_user) or res.get("paused"):
                logger.info(f"[{source_user}] Mail migration paused.")
                db.update_user_status(source_user, overall_status="PAUSED")
                return False
            if res.get("failed", 0) > 0 and res.get("migrated", 0) == 0:
                user_success = False
        except Exception as e:
            logger.error(f"[{source_user}] Fatal error in Mail migration: {e}")
            db.update_user_status(source_user, mail_status="FAILED", error=str(e))
            user_success = False
    else:
        db.update_user_status(source_user, mail_status="SKIPPED")

    # 2. Drive Migration
    if drive_enabled:
        if is_migration_paused(source_user):
            logger.info(f"[{source_user}] Migration paused before Drive.")
            db.update_user_status(source_user, overall_status="PAUSED")
            return False
        any_service_run = True
        try:
            migrator = DriveMigrator(source_user, target_user, auth_manager, db, config)
            res = migrator.run()
            if is_migration_paused(source_user) or res.get("paused"):
                logger.info(f"[{source_user}] Drive migration paused.")
                db.update_user_status(source_user, overall_status="PAUSED")
                return False
            if res.get("failed", 0) > 0 and res.get("migrated", 0) == 0:
                user_success = False
        except Exception as e:
            logger.error(f"[{source_user}] Fatal error in Drive migration: {e}")
            db.update_user_status(source_user, drive_status="FAILED", error=str(e))
            user_success = False
    else:
        db.update_user_status(source_user, drive_status="SKIPPED")

    # 3. Contacts Migration
    if contacts_enabled:
        if is_migration_paused(source_user):
            logger.info(f"[{source_user}] Migration paused before Contacts.")
            db.update_user_status(source_user, overall_status="PAUSED")
            return False
        any_service_run = True
        try:
            migrator = ContactsMigrator(source_user, target_user, auth_manager, db, config)
            res = migrator.run()
            if is_migration_paused(source_user) or res.get("paused"):
                logger.info(f"[{source_user}] Contacts migration paused.")
                db.update_user_status(source_user, overall_status="PAUSED")
                return False
            if res.get("failed", 0) > 0 and res.get("migrated", 0) == 0:
                user_success = False
        except Exception as e:
            logger.error(f"[{source_user}] Fatal error in Contacts migration: {e}")
            db.update_user_status(source_user, contacts_status="FAILED", error=str(e))
            user_success = False
    else:
        db.update_user_status(source_user, contacts_status="SKIPPED")

    # 4. Calendar Migration
    if calendar_enabled:
        if is_migration_paused(source_user):
            logger.info(f"[{source_user}] Migration paused before Calendar.")
            db.update_user_status(source_user, overall_status="PAUSED")
            return False
        any_service_run = True
        try:
            from migrators.calendar_migrator import CalendarMigrator
            migrator = CalendarMigrator(source_user, target_user, auth_manager, db, config)
            res = migrator.run()
            if is_migration_paused(source_user) or res.get("paused"):
                logger.info(f"[{source_user}] Calendar migration paused.")
                db.update_user_status(source_user, overall_status="PAUSED")
                return False
            if res.get("failed", 0) > 0 and res.get("migrated", 0) == 0:
                user_success = False
        except Exception as e:
            logger.error(f"[{source_user}] Fatal error in Calendar migration: {e}")
            db.update_user_status(source_user, calendar_status="FAILED", error=str(e))
            user_success = False
    else:
        db.update_user_status(source_user, calendar_status="SKIPPED")

    # 5. Google Chat Migration (Import Mode API)
    if chat_enabled:
        if is_migration_paused(source_user):
            logger.info(f"[{source_user}] Migration paused before Chat.")
            db.update_user_status(source_user, overall_status="PAUSED")
            return False
        any_service_run = True
        try:
            migrator = ChatMigrator(source_user, target_user, auth_manager, db, config)
            res = migrator.run()
            if is_migration_paused(source_user) or res.get("paused"):
                logger.info(f"[{source_user}] Chat migration paused.")
                db.update_user_status(source_user, overall_status="PAUSED")
                return False
            if res.get("failed", 0) > 0 and res.get("migrated", 0) == 0:
                user_success = False
        except Exception as e:
            logger.error(f"[{source_user}] Fatal error in Chat migration: {e}")
            db.update_user_status(source_user, chat_status="FAILED", error=str(e))
            user_success = False
    else:
        db.update_user_status(source_user, chat_status="SKIPPED")

    if is_migration_paused(source_user):
        overall_status = "PAUSED"
    else:
        overall_status = "COMPLETED" if (user_success and any_service_run) else ("SKIPPED" if not any_service_run else "FAILED")
    db.update_user_status(source_user, overall_status=overall_status)
    logger.info(f"<== [FINISH] Account {source_user} marked as {overall_status}")
    return user_success


# ------------------------------------------------------------------------------
# CLI Commands
# ------------------------------------------------------------------------------
@click.group()
@click.option("--config", "config_path", default="config.yaml", help="Path to configuration YAML file.")
@click.pass_context
def cli(ctx: click.Context, config_path: str):
    """Google Workspace Enterprise Cross-Domain Migration Tool."""
    ctx.ensure_object(dict)
    cfg = load_config(config_path)
    ctx.obj["config"] = cfg
    ctx.obj["logger"] = setup_logger(cfg.log_directory, cfg.log_level)
    ctx.obj["db"] = MigrationDB(cfg.database_path)


@cli.command("preflight")
@click.pass_context
def preflight_cmd(ctx: click.Context):
    """Run comprehensive credentials and API scope verification."""
    config: AppConfig = ctx.obj["config"]
    validator = PreflightValidator(config)
    passed = validator.run_all_checks()
    if not passed:
        console.print("\n[bold red]Pre-flight checks encountered issues.[/bold red] Please review the items marked FAILED above.")
        sys.exit(1)
    else:
        console.print("\n[bold green]All pre-flight checks passed successfully![/bold green] Ready to migrate.")


@cli.command("discover")
@click.option("--target-domain", default=None, help="Destination domain name to append (e.g. newcompany.com).")
@click.option("--output", default="mapping.csv", help="Output CSV path.")
@click.option("--include-suspended", is_flag=True, default=False, help="Include suspended users.")
@click.pass_context
def discover_cmd(ctx: click.Context, target_domain: Optional[str], output: str, include_suspended: bool):
    """Auto-discover all users in the source domain and generate mapping.csv."""
    config: AppConfig = ctx.obj["config"]
    count = discover_users(config, target_domain, output, include_suspended)
    if count == 0:
        sys.exit(1)


@cli.command("migrate")
@click.option("--user", "single_user", default=None, help="Migrate only a specific source user email.")
@click.pass_context
def migrate_cmd(ctx: click.Context, single_user: Optional[str]):
    """Execute automated migration across all mapped users."""
    config: AppConfig = ctx.obj["config"]
    db: MigrationDB = ctx.obj["db"]
    logger = ctx.obj["logger"]

    jobs = parse_mapping_csv(config.mapping_file)
    if not jobs:
        console.print(f"[bold red]No user mappings found in {config.mapping_file}![/bold red]")
        sys.exit(1)

    if single_user:
        jobs = [j for j in jobs if j["source_user"] == single_user.lower()]
        if not jobs:
            console.print(f"[bold red]User {single_user} not found in {config.mapping_file}![/bold red]")
            sys.exit(1)

    console.rule(f"[bold green]Starting Migration for {len(jobs)} Users[/bold green]")
    console.print(f"Parallel Accounts Worker Pool: [bold cyan]{config.max_parallel_users}[/bold cyan]")

    auth_manager = GoogleAuthManager(
        source_key_path=config.source_service_account_path,
        dest_key_path=config.dest_service_account_path,
    )

    with ThreadPoolExecutor(max_workers=config.max_parallel_users) as executor:
        futures = {
            executor.submit(migrate_single_user_job, job, config, auth_manager, db): job["source_user"]
            for job in jobs
        }

        for fut in as_completed(futures):
            u_email = futures[fut]
            try:
                success = fut.result()
                status_str = "[green]SUCCESS[/green]" if success else "[red]FAILED[/red]"
                console.print(f"User worker finished: {u_email} -> {status_str}")
            except Exception as e:
                console.print(f"[red]Exception processing {u_email}: {e}[/red]")

    console.rule("[bold cyan]Migration Run Completed[/bold cyan]")
    print_terminal_dashboard(db)
    generate_migration_report(db, config.report_directory)


@cli.command("status")
@click.pass_context
def status_cmd(ctx: click.Context):
    """Display real-time migration status dashboard."""
    db: MigrationDB = ctx.obj["db"]
    print_terminal_dashboard(db)


@cli.command("retry")
@click.pass_context
def retry_cmd(ctx: click.Context):
    """Retry failed items without re-migrating completed data."""
    db: MigrationDB = ctx.obj["db"]
    config: AppConfig = ctx.obj["config"]

    e, f, c, cal, ch = db.clear_failed_status_for_retry()
    console.print(
        f"[yellow]Cleared failure states for re-attempt:[/yellow] "
        f"{e} emails, {f} drive files, {c} contacts, {cal} calendar events, {ch} chat messages."
    )
    ctx.invoke(migrate_cmd)


@cli.command("provision")
@click.option("--target-domain", default=None, help="Destination domain name to create users on.")
@click.option("--default-password", default=None, help="Optional default temporary password.")
@click.pass_context
def provision_cmd(ctx: click.Context, target_domain: Optional[str], default_password: Optional[str]):
    """Step 2: Clone/create matching users in destination domain with same display names."""
    from utils.user_provisioner import UserProvisioner
    config: AppConfig = ctx.obj["config"]
    prov = UserProvisioner(config)
    res = prov.provision_all(target_domain=target_domain, default_password=default_password)
    console.print(f"[bold green]Provisioning complete.[/bold green] Total processed: {len(res)}")


@cli.command("rename-users")
@click.option("--tenant", type=click.Choice(["source", "dest"]), required=True, help="Which tenant to rename users in.")
@click.option("--from-domain", required=True, help="Current domain suffix to match (e.g. primarydomain.com).")
@click.option("--to-domain", required=True, help="New domain suffix to apply (e.g. thirddomain.com).")
@click.option("--remove-alias/--keep-alias", default=True, help="Delete automatically created alias of old domain.")
@click.pass_context
def rename_cmd(ctx: click.Context, tenant: str, from_domain: str, to_domain: str, remove_alias: bool):
    """Steps 5 & 8: Rename all users between domains and strip old domain aliases."""
    from utils.domain_swap import DomainSwapManager
    config: AppConfig = ctx.obj["config"]
    mgr = DomainSwapManager(config)
    res = mgr.rename_users(tenant=tenant, from_domain=from_domain, to_domain=to_domain, remove_old_alias=remove_alias)
    console.print(f"[bold green]Renaming complete.[/bold green] Total users modified: {len(res)}")


@cli.command("audit-domain")
@click.option("--tenant", type=click.Choice(["source", "dest"]), required=True, help="Tenant to inspect.")
@click.option("--domain", required=True, help="Domain name to check (e.g. primarydomain.com).")
@click.pass_context
def audit_cmd(ctx: click.Context, tenant: str, domain: str):
    """Step 6: Check if a domain has 0 users, aliases, or groups and is ready to be released."""
    from utils.domain_swap import DomainSwapManager
    config: AppConfig = ctx.obj["config"]
    mgr = DomainSwapManager(config)
    res = mgr.audit_domain_usage(tenant=tenant, domain_name=domain)

    if res["is_ready_to_release"]:
        console.print(f"[bold green]SUCCESS: Domain @{domain} has 0 attachments![/bold green] Ready to be deleted.")
    else:
        console.print(f"[bold red]Domain @{domain} STILL IN USE:[/bold red]")
        if res["blocking_users"]:
            console.print(f"Users: {res['blocking_users']}")
        if res["blocking_aliases"]:
            console.print(f"Aliases: {res['blocking_aliases']}")
        if res["blocking_groups"]:
            console.print(f"Groups: {res['blocking_groups']}")


@cli.command("serve")
@click.option("--host", default="127.0.0.1", help="Web server host (defaults to localhost; use a TLS reverse proxy for public access).")
@click.option("--port", default=8080, type=int, help="Web server port.")
@click.pass_context
def serve_cmd(ctx: click.Context, host: str, port: int):
    """Launch the Web UI for remote operators and users."""
    import uvicorn
    console.print(f"[bold green]Starting Web UI at http://{host}:{port}[/bold green]")
    uvicorn.run("web.server:app", host=host, port=port, reload=False)


@cli.command("create-invite")
@click.option("--email", required=True, help="Email address of the user to invite.")
@click.pass_context
def create_invite_cmd(ctx: click.Context, email: str):
    """Generate a single-use 24-hour login/invite link (?ml=...) for a registered user."""
    db: MigrationDB = ctx.obj["db"]
    user = db.get_app_user_by_email(email)
    if not user:
        console.print(f"[bold red]No account found for {email}.[/bold red]")
        raise SystemExit(1)
    ml_tok = db.create_auth_challenge(user["id"], "magic_link", ttl_seconds=86400)
    console_url = os.getenv("CONSOLE_URL", "http://127.0.0.1:8080").strip().rstrip("/")
    console.print(f"[bold green]Single-use invite link (valid 24h):[/bold green]\n{console_url}/?ml={ml_tok}")


@cli.command("rotate-token")
@click.option("--email", required=True, help="Email address of the user whose personal token should be rotated.")
@click.pass_context
def rotate_token_cmd(ctx: click.Context, email: str):
    """Rotate a user's personal access token and print the new token once."""
    db: MigrationDB = ctx.obj["db"]
    user = db.get_app_user_by_email(email)
    if not user:
        console.print(f"[bold red]No account found for {email}.[/bold red]")
        raise SystemExit(1)
    new_tok = db.rotate_app_user_token(user["id"])
    console.print(f"[bold green]New personal access token for {email} (save now):[/bold green]\n{new_tok}")


@cli.command("report")
@click.pass_context
def report_cmd(ctx: click.Context):
    """Generate detailed Markdown and HTML audit reports."""
    db: MigrationDB = ctx.obj["db"]
    config: AppConfig = ctx.obj["config"]
    generate_migration_report(db, config.report_directory)


@cli.command("inspect-source")
@click.option("--user", "single_user", default=None, help="Inspect only a specific user email.")
@click.option("--workers", default=6, help="Concurrent worker threads.")
@click.pass_context
def inspect_source_cmd(ctx: click.Context, single_user: Optional[str], workers: int):
    """Step 0: Scan and calculate total data size & objects at source to track remaining work."""
    from utils.source_inspector import inspect_all_source_users, inspect_single_user_source
    config: AppConfig = ctx.obj["config"]
    db: MigrationDB = ctx.obj["db"]
    auth = GoogleAuthManager(config.source_service_account_path, config.dest_service_account_path)

    console.rule("[bold cyan]Scanning Source Accounts Data & Objects[/bold cyan]")
    if single_user:
        res = inspect_single_user_source(
            single_user,
            auth,
            db,
            inspect_drive=config.drive.enabled,
            inspect_contacts=config.contacts.enabled,
            inspect_calendar=config.calendar.enabled,
            inspect_mail=config.mail.enabled,
        )
        console.print(f"[bold green]Inspection Result for {single_user}:[/bold green]")
        console.print(f"  Drive: {res['drive_files']} files ({res['drive_bytes']/(1024**2):.1f} MB)")
        console.print(f"  Contacts: {res['contacts']}")
        console.print(f"  Calendar: {res['calendar_events']}")
    else:
        summary = inspect_all_source_users(config=config, auth=auth, db=db, max_workers=workers)
        tot = summary["totals"]
        console.print(f"[bold green]Source Inspection Complete across {len(summary['users'])} users in {summary['duration_seconds']}s:[/bold green]")
        console.print(f"  Total Source Data Volume: [bold cyan]{tot['source_total_bytes']/(1024**3):.2f} GB[/bold cyan]")
        console.print(f"  Total Drive Files: [bold cyan]{tot['source_drive_files']}[/bold cyan]")
        console.print(f"  Total Contacts: [bold cyan]{tot['source_contacts']}[/bold cyan]")
        console.print(f"  Total Calendar Events: [bold cyan]{tot['source_calendar_events']}[/bold cyan]")
        console.print(f"  Total Items Across All Services: [bold cyan]{tot['source_total_items']}[/bold cyan]")


@cli.command("imap")
@click.option("--src-host", required=True, help="Source IMAP hostname (e.g. mail.domain.com)")
@click.option("--src-port", default=993, help="Source IMAP port (default 993)")
@click.option("--src-ssl/--src-no-ssl", default=True, help="Use SSL for source IMAP (default True)")
@click.option("--src-user", required=True, help="Source username/email")
@click.option("--src-pass", default="", help="Source password or app password")
@click.option("--dst-host", default="imap.gmail.com", help="Target IMAP hostname (default imap.gmail.com)")
@click.option("--dst-port", default=993, help="Target IMAP port (default 993)")
@click.option("--dst-ssl/--dst-no-ssl", default=True, help="Use SSL for target IMAP (default True)")
@click.option("--dst-user", required=True, help="Target username/email")
@click.option("--dst-pass", default="", help="Target password (optional for Google Workspace via Service Account)")
@click.option("--target-auth-mech", default="LOGIN", help="Target authentication mechanism ('LOGIN' or 'XOAUTH2')")
@click.option("--dry-run", is_flag=True, default=False, help="Run simulation without writing messages")
@click.option("--subfolder", default="", help="Subfolder prefix in target mailbox")
@click.option("--exclude", default="", help="Regex for folder names to exclude")
@click.pass_context
def imap_cmd(ctx: click.Context, src_host, src_port, src_ssl, src_user, src_pass,
             dst_host, dst_port, dst_ssl, dst_user, dst_pass, target_auth_mech, dry_run, subfolder, exclude):
    """Run an IMAP sync migration job using imapsync."""
    from migrators.imapsync_migrator import run_imapsync_job, test_imap_connection
    db: MigrationDB = ctx.obj["db"]

    is_google_sa = (target_auth_mech.upper() == "XOAUTH2" or (not dst_pass and "gmail.com" in dst_host.lower()))
    eff_target_mech = "XOAUTH2" if is_google_sa else "LOGIN"

    console.rule("[bold cyan]Universal IMAP Mailbox Migration[/bold cyan]")
    console.print(f"Connecting to Source: [cyan]{src_user}@{src_host}:{src_port}[/cyan] (SSL={src_ssl})")
    ok1, msg1 = test_imap_connection(src_host, src_port, src_ssl, src_user, src_pass)
    if not ok1:
        console.print(f"[bold red]Source connection failed:[/bold red] {msg1}")
        sys.exit(1)
    console.print("[green]✓ Source IMAP authenticated.[/green]")

    auth_desc = "Google Service Account (XOAUTH2 - No Password Required)" if is_google_sa else f"Password: {'*' * len(dst_pass)}"
    console.print(f"Connecting to Target: [cyan]{dst_user}@{dst_host}:{dst_port}[/cyan] [{auth_desc}]")
    ok2, msg2 = test_imap_connection(dst_host, dst_port, dst_ssl, dst_user, dst_pass, auth_mech=eff_target_mech)
    if not ok2:
        console.print(f"[bold red]Target connection failed:[/bold red] {msg2}")
        sys.exit(1)
    console.print("[green]✓ Target IMAP authenticated.[/green]")

    job_id = db.create_imap_job(
        source_host=src_host, source_port=src_port, source_ssl=src_ssl, source_user=src_user,
        target_host=dst_host, target_port=dst_port, target_ssl=dst_ssl, target_user=dst_user,
        dry_run=dry_run, subfolder_dest=subfolder, exclude_folders=exclude, created_by="cli",
    )
    console.print(f"Created Job #{job_id}. Running imapsync...")

    success = run_imapsync_job(
        job_id=job_id,
        source_host=src_host, source_port=src_port, source_ssl=src_ssl, source_user=src_user, source_pass=src_pass,
        target_host=dst_host, target_port=dst_port, target_ssl=dst_ssl, target_user=dst_user, target_pass=dst_pass,
        target_auth_mech=eff_target_mech,
        db=db, dry_run=dry_run, subfolder_dest=subfolder, exclude_folders=exclude,
    )
    if success:
        console.print("[bold green]IMAP sync completed successfully![/bold green]")
    else:
        console.print("[bold red]IMAP sync failed or ended with errors. Check logs.[/bold red]")
        sys.exit(1)
        sys.exit(1)


if __name__ == "__main__":
    cli()
