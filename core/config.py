"""
Configuration loader and validator for Google Workspace Migration Suite.
"""

from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Any, Dict, List, Optional
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    # Zero-dependency fallback to read .env
    _env_p = Path(".env")
    if _env_p.exists():
        with open(_env_p, "r", encoding="utf-8") as _f:
            for _line in _f:
                _line = _line.strip()
                if _line and not _line.startswith("#") and "=" in _line:
                    _k, _v = _line.split("=", 1)
                    _k = _k.strip()
                    _v = _v.strip().strip("'\"")
                    if _k and _k not in os.environ:
                        os.environ[_k] = _v
import yaml


@dataclass
class MailConfig:
    enabled: bool = True
    method: str = "import"
    preserve_date_header: bool = True
    sync_labels: bool = True
    max_message_size_bytes: int = 36700160
    list_batch_size: int = 500
    query_filter: Optional[str] = None


@dataclass
class DriveConfig:
    enabled: bool = True
    target_root_folder_name: str = "Migrated Drive"
    convert_google_docs: bool = True
    upload_chunk_size_bytes: int = 8388608
    max_file_size_bytes: int = 0
    include_shared_with_me: bool = False


@dataclass
class ContactsConfig:
    enabled: bool = True
    deduplicate: bool = True
    sync_contact_groups: bool = True
    include_other_contacts: bool = True


@dataclass
class CalendarConfig:
    enabled: bool = True
    sync_recurring: bool = True
    send_updates: str = "none" # 'none' prevents spamming attendees with notification emails


@dataclass
class ChatConfig:
    enabled: bool = True
    include_direct_messages: bool = True
    include_group_chats: bool = True
    complete_import: bool = True
    migrate_attachments: bool = True
    migrate_reactions: bool = True


@dataclass
class DomainConfig:
    source_domain: str = "primarydomain.com"
    dest_domain: str = "justanydomain.com"
    holding_domain: str = "thirddomain.com"


@dataclass
class AppConfig:
    source_service_account_path: str = "credentials/source_service_account.json"
    dest_service_account_path: str = "credentials/dest_service_account.json"
    source_admin_email: str = ""
    dest_admin_email: str = ""

    # Primary Admin (.env)
    admin_email: str = "admin@example.com"
    admin_name: str = "Administrator"
    admin_token: str = ""

    domains: DomainConfig = field(default_factory=DomainConfig)

    max_parallel_users: int = 24
    max_threads_per_user: int = 5

    max_retries: int = 7
    initial_backoff_seconds: float = 2.0
    max_backoff_seconds: float = 64.0
    jitter: bool = True

    mapping_file: str = "mapping.csv"
    database_path: str = "migration_state.db"

    mail: MailConfig = field(default_factory=MailConfig)
    drive: DriveConfig = field(default_factory=DriveConfig)
    contacts: ContactsConfig = field(default_factory=ContactsConfig)
    calendar: CalendarConfig = field(default_factory=CalendarConfig)
    chat: ChatConfig = field(default_factory=ChatConfig)

    log_level: str = "INFO"
    log_directory: str = "logs"
    report_directory: str = "reports"


def load_config(config_path: str = "config.yaml") -> AppConfig:
    """Load configuration from a YAML file with robust fallback defaults."""
    path = Path(config_path)
    if not path.exists():
        return AppConfig()

    with open(path, "r", encoding="utf-8") as f:
        data: Dict[str, Any] = yaml.safe_load(f) or {}

    creds = data.get("credentials", {})
    conc = data.get("concurrency", {})
    rate = data.get("rate_limiting", {})
    msettings = data.get("migration_settings", {})
    logging_cfg = data.get("logging", {})

    mail_raw = msettings.get("mail", {})
    drive_raw = msettings.get("drive", {})
    contacts_raw = msettings.get("contacts", {})
    calendar_raw = msettings.get("calendar", {})
    chat_raw = msettings.get("chat", {})

    mail_cfg = MailConfig(
        enabled=mail_raw.get("enabled", True),
        method=mail_raw.get("method", "import"),
        preserve_date_header=mail_raw.get("preserve_date_header", True),
        sync_labels=mail_raw.get("sync_labels", True),
        max_message_size_bytes=mail_raw.get("max_message_size_bytes", 36700160),
        list_batch_size=mail_raw.get("list_batch_size", 500),
        query_filter=mail_raw.get("query_filter", None),
    )

    drive_cfg = DriveConfig(
        enabled=drive_raw.get("enabled", True),
        target_root_folder_name=drive_raw.get("target_root_folder_name", "Migrated Drive"),
        convert_google_docs=drive_raw.get("convert_google_docs", True),
        upload_chunk_size_bytes=drive_raw.get("upload_chunk_size_bytes", 8388608),
        max_file_size_bytes=drive_raw.get("max_file_size_bytes", 0),
        include_shared_with_me=drive_raw.get("include_shared_with_me", False),
    )

    contacts_cfg = ContactsConfig(
        enabled=contacts_raw.get("enabled", True),
        deduplicate=contacts_raw.get("deduplicate", True),
        sync_contact_groups=contacts_raw.get("sync_contact_groups", True),
        include_other_contacts=contacts_raw.get("include_other_contacts", True),
    )

    calendar_cfg = CalendarConfig(
        enabled=calendar_raw.get("enabled", True),
        sync_recurring=calendar_raw.get("sync_recurring", True),
        send_updates=calendar_raw.get("send_updates", "none"),
    )

    chat_cfg = ChatConfig(
        enabled=chat_raw.get("enabled", True),
        include_direct_messages=chat_raw.get("include_direct_messages", True),
        include_group_chats=chat_raw.get("include_group_chats", True),
        complete_import=chat_raw.get("complete_import", True),
        migrate_attachments=chat_raw.get("migrate_attachments", True),
        migrate_reactions=chat_raw.get("migrate_reactions", True),
    )

    domains_raw = data.get("domains", {})
    domains_cfg = DomainConfig(
        source_domain=domains_raw.get("source_domain", "primarydomain.com"),
        dest_domain=domains_raw.get("dest_domain", "justanydomain.com"),
        holding_domain=domains_raw.get("holding_domain", "thirddomain.com"),
    )

    return AppConfig(
        source_service_account_path=creds.get("source_service_account_path", "credentials/source_service_account.json"),
        dest_service_account_path=creds.get("dest_service_account_path", "credentials/dest_service_account.json"),
        source_admin_email=creds.get("source_admin_email", ""),
        dest_admin_email=creds.get("dest_admin_email", ""),
        admin_email=os.getenv("ADMIN_EMAIL", "admin@example.com").strip().lower(),
        admin_name=os.getenv("ADMIN_NAME", "Administrator").strip(),
        admin_token=os.getenv("ADMIN_TOKEN", "").strip(),
        domains=domains_cfg,
        max_parallel_users=conc.get("max_parallel_users", 24),
        max_threads_per_user=conc.get("max_threads_per_user", 5),
        max_retries=rate.get("max_retries", 7),
        initial_backoff_seconds=float(rate.get("initial_backoff_seconds", 2.0)),
        max_backoff_seconds=float(rate.get("max_backoff_seconds", 64.0)),
        jitter=rate.get("jitter", True),
        mapping_file=msettings.get("mapping_file", "mapping.csv"),
        database_path=msettings.get("database_path", "migration_state.db"),
        mail=mail_cfg,
        drive=drive_cfg,
        contacts=contacts_cfg,
        calendar=calendar_cfg,
        chat=chat_cfg,
        log_level=logging_cfg.get("level", "INFO"),
        log_directory=logging_cfg.get("log_directory", "logs"),
        report_directory=logging_cfg.get("report_directory", "reports"),
    )


def save_domains(
    config_path: str,
    source_domain: str,
    dest_domain: str,
    holding_domain: str,
) -> None:
    """Updates the domains section in config.yaml."""
    path = Path(config_path)
    data: Dict[str, Any] = {}
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}

    data["domains"] = {
        "source_domain": source_domain.strip().lower(),
        "dest_domain": dest_domain.strip().lower(),
        "holding_domain": holding_domain.strip().lower(),
    }

    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f, default_flow_style=False, sort_keys=False)
