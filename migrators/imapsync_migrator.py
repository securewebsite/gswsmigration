"""
IMAP & Third-Party Email Migration Module.
Wraps 'imapsync' CLI tool for high-performance, RFC-compliant mailbox synchronization
between any generic IMAP provider (cPanel, Zimbra, Zoho, Postfix, Dovecot, Yahoo, GoDaddy),
Microsoft 365 (Exchange Online), and Google Workspace.
"""

from datetime import datetime
import imaplib
import os
from pathlib import Path
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.logger import get_logger

logger = get_logger()

# Active running subprocesses mapped by job_id
_ACTIVE_PROCESSES: Dict[int, subprocess.Popen] = {}
_PROCESS_LOCK = threading.Lock()

IMAP_PROVIDER_PRESETS = {
    "google": {
        "id": "google",
        "name": "Google Workspace / Gmail",
        "host": "imap.gmail.com",
        "port": 993,
        "ssl": True,
        "note": "Requires 2-Step Verification enabled and an App Password from myaccount.google.com/apppasswords",
    },
    "microsoft": {
        "id": "microsoft",
        "name": "Microsoft 365 / Outlook",
        "host": "outlook.office365.com",
        "port": 993,
        "ssl": True,
        "note": "Requires IMAP enabled in Exchange Admin Center and an App Password (or OAuth2 app registration)",
    },
    "zoho": {
        "id": "zoho",
        "name": "Zoho Mail",
        "host": "imappro.zoho.com",
        "port": 993,
        "ssl": True,
        "note": "Use 'imappro.zoho.com' for Workspace or 'imap.zoho.com' for personal. Requires Zoho App Password if 2FA is active",
    },
    "titan": {
        "id": "titan",
        "name": "Titan Email (Global)",
        "host": "imap.titan.email",
        "port": 993,
        "ssl": True,
        "note": "Host: imap.titan.email (port 993 SSL). Requires 'Allow access to third-party apps via IMAP' enabled in Titan Webmail Preferences, or an App Password if 2FA is active.",
    },
    "titan_eu": {
        "id": "titan_eu",
        "name": "Titan Email (UK / Europe)",
        "host": "imap0101.titan.email",
        "port": 993,
        "ssl": True,
        "note": "Host: imap0101.titan.email (port 993 SSL). Used for UK/EU domains (like .co.uk). Requires 'Allow access to third-party apps via IMAP' enabled in Titan Settings.",
    },
    "cpanel": {
        "id": "cpanel",
        "name": "cPanel / Generic Webmail",
        "host": "",
        "port": 993,
        "ssl": True,
        "note": "Typically mail.yourdomain.com. Use your full email address and account password.",
    },
    "godaddy": {
        "id": "godaddy",
        "name": "GoDaddy Workspace Email",
        "host": "imap.secureserver.net",
        "port": 993,
        "ssl": True,
        "note": "Standard GoDaddy legacy Workspace IMAP server (port 993 SSL).",
    },
    "yahoo": {
        "id": "yahoo",
        "name": "Yahoo Mail",
        "host": "imap.mail.yahoo.com",
        "port": 993,
        "ssl": True,
        "note": "Requires an App Password generated under Yahoo Account Security.",
    },
    "fastmail": {
        "id": "fastmail",
        "name": "Fastmail",
        "host": "imap.fastmail.com",
        "port": 993,
        "ssl": True,
        "note": "Requires an App Password from Fastmail Settings -> Password & Security.",
    },
    "custom": {
        "id": "custom",
        "name": "Custom IMAP Server",
        "host": "",
        "port": 993,
        "ssl": True,
        "note": "Enter custom IMAP hostname and port (e.g., Zimbra, Dovecot, Postfix).",
    },
}


def find_imapsync_binary() -> Optional[str]:
    """Finds the absolute path of the imapsync binary on the system."""
    candidate = shutil.which("imapsync")
    if candidate:
        return candidate

    common_paths = [
        "/usr/local/bin/imapsync",
        "/usr/bin/imapsync",
        "/opt/imapsync/imapsync",
        str(Path.home() / "bin" / "imapsync"),
    ]
    for p in common_paths:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def get_google_user_oauth_token(user_email: str) -> Tuple[bool, str]:
    """Generates an OAuth2 access token for user_email using Google Service Account DWD."""
    try:
        from google.oauth2 import service_account
        from google.auth.transport.requests import Request
        from core.config import load_config
        cfg = load_config()
        sa_path = cfg.dest_service_account_path or cfg.source_service_account_path
        if not sa_path or not os.path.exists(sa_path):
            common_paths = [
                "credentials/service_account.json",
                "credentials/dest_service_account.json",
                "credentials/source_service_account.json",
            ]
            for p in common_paths:
                if os.path.exists(p):
                    sa_path = p
                    break

        if not sa_path or not os.path.exists(sa_path):
            return False, f"Service account file not found (configured: {sa_path})"

        creds = service_account.Credentials.from_service_account_file(
            sa_path,
            scopes=["https://mail.google.com/"],
            subject=user_email.strip().lower(),
        )
        creds.refresh(Request())
        if creds.token:
            return True, creds.token.strip()
        return False, "Failed to obtain access token from Google."
    except Exception as e:
        return False, str(e)


def test_imap_connection(
    host: str,
    port: int = 993,
    use_ssl: bool = True,
    username: str = "",
    password: str = "",
    auth_mech: str = "LOGIN",
    timeout: int = 12,
) -> Tuple[bool, str]:
    """
    Validates IMAP server reachability and user credentials using native Python imaplib.
    Supports standard LOGIN (passwords / app passwords) and Google XOAUTH2 via Service Account.
    Returns (success: bool, message: str).
    """
    if not host or not host.strip():
        return False, "Host cannot be empty."
    if not username or not username.strip():
        return False, "Username/Email cannot be empty."

    host = host.strip()
    username = username.strip()

    # If XOAUTH2 or if host is Gmail and password is empty, test via Google Service Account
    if auth_mech.upper() == "XOAUTH2" or (not password and "gmail.com" in host.lower()):
        ok, token_or_err = get_google_user_oauth_token(username)
        if not ok:
            return False, f"Google Service Account error for {username}: {token_or_err}"
        try:
            ctx = ssl.create_default_context()
            client = imaplib.IMAP4_SSL(host, port=port, ssl_context=ctx, timeout=timeout)
            auth_string = f"user={username}\1auth=Bearer {token_or_err}\1\1"
            typ, data = client.authenticate("XOAUTH2", lambda x: auth_string.encode("utf-8"))
            if typ == "OK":
                try:
                    client.logout()
                except Exception:
                    pass
                return True, f"Google Workspace Service Account (XOAUTH2) authenticated successfully for {username}."
            return False, f"Google XOAUTH2 failed: {data}"
        except Exception as e:
            return False, f"Google IMAP XOAUTH2 error: {e}"

    # Standard password login
    try:
        if use_ssl:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            client = imaplib.IMAP4_SSL(host, port=port, ssl_context=ctx, timeout=timeout)
        else:
            client = imaplib.IMAP4(host, port=port, timeout=timeout)
            try:
                client.starttls()
            except Exception:
                pass

        typ, data = client.login(username, password)
        if typ == "OK":
            try:
                client.list()
                client.logout()
            except Exception:
                pass
            return True, f"Authentication successful on {host}:{port} ({username})"
        else:
            return False, f"Login failed: {data}"
    except imaplib.IMAP4.error as e:
        err_str = str(e)
        if "AccountNotFound" in err_str:
            return False, f"Server rejected login: 'AccountNotFound' for {username} on {host}. For UK/EU domains (like .co.uk), please change IMAP Host to 'imap0101.titan.email' instead of 'imap.titan.email', or 'imap.secureserver.net' if hosted on GoDaddy."
        if "AUTHENTICATIONFAILED" in err_str or "Invalid credentials" in err_str or "login failed" in err_str.lower():
            return False, "Authentication failed: invalid email or password (or App Password required)."
        return False, f"IMAP authentication error: {err_str}"
    except (socket_timeout := TimeoutError):
        return False, f"Connection timed out reaching {host}:{port}. Check firewall or hostname."
    except Exception as e:
        return False, f"Failed to connect to {host}:{port}: {e}"


def run_imapsync_job(
    job_id: int,
    source_host: str,
    source_port: int,
    source_ssl: bool,
    source_user: str,
    source_pass: str = "",
    target_host: str = "",
    target_port: int = 993,
    target_ssl: bool = True,
    target_user: str = "",
    target_pass: str = "",
    target_auth_mech: str = "LOGIN",
    source_auth_mech: str = "LOGIN",
    db: Any = None,
    dry_run: bool = False,
    subfolder_dest: str = "",
    exclude_folders: str = "",
    extra_args: Optional[List[str]] = None,
    log_dir: str = "logs/imapsync",
) -> bool:
    """
    Executes imapsync as a managed background process with live stdout/stderr parsing,
    real-time DB progress updates, and secure temporary passfiles or Google Service Account XOAUTH2.
    """
    binary = find_imapsync_binary()
    if not binary:
        err_msg = "imapsync binary not found on server. Please install imapsync."
        logger.error(err_msg)
        if db:
            db.update_imap_job(
                job_id,
                status="FAILED",
                error_message=err_msg,
                last_output=err_msg,
                completed_at=datetime.utcnow().isoformat(),
            )
        return False

    os.makedirs(log_dir, exist_ok=True)
    timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    clean_src = re.sub(r"[^a-zA-Z0-9_.-]", "_", source_user)
    clean_dst = re.sub(r"[^a-zA-Z0-9_.-]", "_", target_user)
    log_filename = f"imapsync_{job_id}_{clean_src}_to_{clean_dst}_{timestamp}.log"
    log_path = os.path.join(log_dir, log_filename)

    tmp_p1 = None
    tmp_p2 = None
    tmp_t1 = None
    tmp_t2 = None

    try:
        is_target_gmail = "gmail.com" in target_host.lower() or "googlemail.com" in target_host.lower()
        is_target_xoauth2 = (
            (target_auth_mech and target_auth_mech.upper() == "XOAUTH2")
            or (is_target_gmail and target_auth_mech.upper() != "APP_PASSWORD")
        )
        is_source_gmail = "gmail.com" in source_host.lower() or "googlemail.com" in source_host.lower()
        is_source_xoauth2 = (
            (source_auth_mech and source_auth_mech.upper() == "XOAUTH2")
            or (is_source_gmail and source_auth_mech.upper() != "APP_PASSWORD" and not source_pass)
        )

        cmd = [
            binary,
            "--host1", source_host,
            "--port1", str(source_port),
            "--user1", source_user,
            "--host2", target_host,
            "--port2", str(target_port),
            "--user2", target_user,
            "--automap",              # Map standard folders across languages (Sent, Drafts, Trash)
            "--errorsmax", "10000",   # Tolerate occasional skipped/corrupted emails without aborting
            "--reconnectretry1", "10",# Retry reconnection up to 10 times if connection drops
            "--reconnectretry2", "10",
        ]

        if is_target_gmail:
            cmd.extend([
                "--maxsize", "35651584",  # Skip messages > 35.6MB (Gmail RFC822 limit)
                "--idatefromheader",      # Extract internal dates from Date header for Gmail
            ])
        else:
            cmd.extend([
                "--syncinternaldates",    # Standard IMAP internal date sync
                "--maxsize", "52428800",  # 50MB limit
            ])

        python_bin = sys.executable
        venv_cand = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".venv", "bin", "python"))
        if os.path.isfile(venv_cand):
            python_bin = venv_cand

        token_script = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "utils", "get_google_token.py")
        )

        # Configure Source Auth
        if is_source_xoauth2:
            ok_s, token_s = get_google_user_oauth_token(source_user)
            if not ok_s:
                err_msg = f"Failed to acquire Google OAuth token for source {source_user}: {token_s}"
                logger.error(err_msg)
                if db:
                    db.update_imap_job(
                        job_id,
                        status="FAILED",
                        error_message=err_msg,
                        last_output=err_msg,
                        completed_at=datetime.utcnow().isoformat(),
                    )
                return False
            tmp_t1 = tempfile.NamedTemporaryFile(mode="w", delete=False, prefix="imapsync_tok1_")
            os.chmod(tmp_t1.name, 0o600)
            tmp_t1.write(token_s.strip() + "\n")
            tmp_t1.flush()
            tmp_t1.close()
            cmd.extend(["--authmech1", "XOAUTH2", "--oauthaccesstoken1", tmp_t1.name])
            if os.path.isfile(token_script):
                cmd.extend(["--oauthrefreshcmd1", f'"{python_bin}" "{token_script}" "{source_user}" "{tmp_t1.name}"'])
        else:
            tmp_p1 = tempfile.NamedTemporaryFile(mode="w", delete=False, prefix="imapsync_p1_")
            os.chmod(tmp_p1.name, 0o600)
            tmp_p1.write(source_pass or "")
            tmp_p1.flush()
            tmp_p1.close()
            cmd.extend(["--passfile1", tmp_p1.name])

        # Configure Target Auth
        if is_target_xoauth2:
            ok_t, token_t = get_google_user_oauth_token(target_user)
            if not ok_t:
                err_msg = f"Failed to acquire Google OAuth token for target {target_user}: {token_t}"
                logger.error(err_msg)
                if db:
                    db.update_imap_job(
                        job_id,
                        status="FAILED",
                        error_message=err_msg,
                        last_output=err_msg,
                        completed_at=datetime.utcnow().isoformat(),
                    )
                return False
            tmp_t2 = tempfile.NamedTemporaryFile(mode="w", delete=False, prefix="imapsync_tok2_")
            os.chmod(tmp_t2.name, 0o600)
            tmp_t2.write(token_t.strip() + "\n")
            tmp_t2.flush()
            tmp_t2.close()
            cmd.extend(["--authmech2", "XOAUTH2", "--oauthaccesstoken2", tmp_t2.name])
            if os.path.isfile(token_script):
                cmd.extend(["--oauthrefreshcmd2", f'"{python_bin}" "{token_script}" "{target_user}" "{tmp_t2.name}"'])
        else:
            tmp_p2 = tempfile.NamedTemporaryFile(mode="w", delete=False, prefix="imapsync_p2_")
            os.chmod(tmp_p2.name, 0o600)
            tmp_p2.write(target_pass or "")
            tmp_p2.flush()
            tmp_p2.close()
            cmd.extend(["--passfile2", tmp_p2.name])

        if source_ssl:
            cmd.append("--ssl1")
        else:
            cmd.append("--nossl1")

        if target_ssl:
            cmd.append("--ssl2")
        else:
            cmd.append("--nossl2")

        if dry_run:
            cmd.append("--dry")

        if subfolder_dest and subfolder_dest.strip():
            cmd.extend(["--subfolder2", subfolder_dest.strip()])

        if exclude_folders and exclude_folders.strip():
            cmd.extend(["--exclude", exclude_folders.strip()])

        if extra_args:
            cmd.extend(extra_args)

        logger.info(
            f"==> [IMAPSync START] Job #{job_id}: {source_user} ({source_host}) -> {target_user} ({target_host}) [DryRun: {dry_run}]"
        )

        if db:
            db.update_imap_job(
                job_id,
                status="RUNNING",
                started_at=datetime.utcnow().isoformat(),
                log_file=log_path,
            )

        total_msgs = 0
        migrated_msgs = 0
        error_count = 0
        recent_lines: List[str] = []

        # Launch background subprocess
        with open(log_path, "w", encoding="utf-8", errors="replace") as log_out:
            log_out.write(f"=== IMAPSync Job #{job_id} ===\n")
            log_out.write(f"Source: {source_user}@{source_host}:{source_port} (SSL={source_ssl})\n")
            log_out.write(f"Target: {target_user}@{target_host}:{target_port} (SSL={target_ssl})\n")
            log_out.write(f"Started: {datetime.utcnow().isoformat()}\n\n")
            log_out.flush()

            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                universal_newlines=True,
            )

            with _PROCESS_LOCK:
                _ACTIVE_PROCESSES[job_id] = proc

            # Stream output line by line
            line_counter = 0
            for line in iter(proc.stdout.readline, ""):
                line_str = line.rstrip()
                if not line_str:
                    continue

                log_out.write(line_str + "\n")
                log_out.flush()

                recent_lines.append(line_str)
                if len(recent_lines) > 25:
                    recent_lines.pop(0)

                # Parse metrics from imapsync progress output
                m_nb = re.search(r"Host1 Nb messages:\s+(\d+)\s+messages", line_str, re.IGNORECASE)
                if m_nb:
                    try:
                        total_msgs = max(total_msgs, int(m_nb.group(1)))
                    except Exception:
                        pass

                m_left = re.search(r"(\d+)/(\d+)\s+msgs\s+left", line_str, re.IGNORECASE)
                if m_left:
                    try:
                        left = int(m_left.group(1))
                        tot = int(m_left.group(2))
                        total_msgs = max(total_msgs, tot)
                        migrated_msgs = max(migrated_msgs, max(0, tot - left))
                    except Exception:
                        pass

                m_total = re.search(r"(\d+)\s+messages\s+to\s+transfer", line_str, re.IGNORECASE)
                if m_total:
                    try:
                        total_msgs = max(total_msgs, int(m_total.group(1)))
                    except Exception:
                        pass

                m_trans = re.search(r"(\d+)\s+transferred", line_str, re.IGNORECASE)
                if m_trans:
                    try:
                        migrated_msgs = max(migrated_msgs, int(m_trans.group(1)))
                    except Exception:
                        pass

                m_err = re.search(r"(\d+)\s+errors", line_str, re.IGNORECASE)
                if m_err:
                    try:
                        error_count = max(error_count, int(m_err.group(1)))
                    except Exception:
                        pass

                m_err_idx = re.search(r"Err\s+(\d+)/\d+:", line_str)
                if m_err_idx:
                    try:
                        error_count = max(error_count, int(m_err_idx.group(1)))
                    except Exception:
                        pass

                line_counter += 1
                # Periodically sync progress metrics to DB
                if db and line_counter % 15 == 0:
                    db.update_imap_job(
                        job_id,
                        total_messages=total_msgs,
                        migrated_messages=migrated_msgs,
                        errors_count=error_count,
                        last_output="\n".join(recent_lines[-10:]),
                    )

            proc.stdout.close()
            return_code = proc.wait()

        with _PROCESS_LOCK:
            _ACTIVE_PROCESSES.pop(job_id, None)

        is_success = return_code in (0, 1)  # imapsync 0 = complete success, 1 = warning/some skipped but ok
        final_status = "COMPLETED" if is_success else "FAILED"

        if is_success:
            err_msg = ""
        else:
            exit_code_map = {
                0: "Migration completed successfully.",
                1: "Migration completed with minor warnings or skipped messages.",
                10: "Connection error: Unable to contact mail server.",
                11: "Connection timed out reaching mail server.",
                12: "TLS/SSL negotiation failed.",
                16: "Authentication failure.",
                64: "IMAP command line parameter error.",
                101: f"Connection failed to Source server ({source_host}).",
                102: f"Connection failed to Destination server ({target_host}).",
                111: "Migration finished with errors on some messages.",
                112: "Maximum error limit reached (aborted).",
                113: "Destination mailbox quota exceeded (storage full).",
                114: "Append error on Destination (some messages exceeded size limits or were rejected by destination server).",
                115: "Fetch error from Source server.",
                116: "Folder creation error on Destination server.",
                117: "Folder selection error.",
                118: "Transfer limit exceeded.",
                161: f"Source authentication failed ({source_user}@{source_host}).",
                162: f"Target authentication failed ({target_user}@{target_host}).",
                163: "Authentication failed on both Source and Destination servers.",
            }
            err_msg = exit_code_map.get(return_code, f"imapsync exited with return code {return_code}")
            if return_code in (16, 161, 162, 163):
                for l in reversed(recent_lines):
                    if "AccountNotFound" in l:
                        err_msg += " Reason: 'AccountNotFound' (account does not exist on this server)."
                        break
                    elif "AUTHENTICATIONFAILED" in l or "Invalid credentials" in l:
                        err_msg += " Reason: Invalid credentials or App Password required."
                        break

        logger.info(
            f"<== [IMAPSync FINISH] Job #{job_id}: {final_status} (Transferred: {migrated_msgs}/{total_msgs}, Errors: {error_count})"
        )

        if db:
            db.update_imap_job(
                job_id,
                status=final_status,
                total_messages=total_msgs,
                migrated_messages=migrated_msgs,
                errors_count=error_count,
                completed_at=datetime.utcnow().isoformat(),
                error_message=err_msg,
                last_output="\n".join(recent_lines[-15:]),
            )

        return is_success

    except Exception as exc:
        logger.error(f"[IMAPSync ERROR] Job #{job_id} failed: {exc}", exc_info=True)
        if db:
            db.update_imap_job(
                job_id,
                status="FAILED",
                error_message=str(exc),
                completed_at=datetime.utcnow().isoformat(),
            )
        return False
    finally:
        # Securely delete temporary password and token files
        for tmp_file in (tmp_p1, tmp_p2, tmp_t1, tmp_t2):
            if tmp_file is not None:
                try:
                    if os.path.exists(tmp_file.name):
                        os.remove(tmp_file.name)
                except Exception:
                    pass


def stop_imapsync_job(job_id: int, db: Any = None) -> bool:
    """Terminates a running imapsync subprocess."""
    with _PROCESS_LOCK:
        proc = _ACTIVE_PROCESSES.get(job_id)
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            _ACTIVE_PROCESSES.pop(job_id, None)
            if db:
                db.update_imap_job(
                    job_id,
                    status="CANCELLED",
                    completed_at=datetime.utcnow().isoformat(),
                    error_message="Job manually stopped by operator.",
                )
            return True
    return False


def stop_all_imapsync_jobs(db: Any = None) -> int:
    """Terminates all running imapsync subprocesses."""
    with _PROCESS_LOCK:
        job_ids = list(_ACTIVE_PROCESSES.keys())
    stopped = 0
    for jid in job_ids:
        if stop_imapsync_job(jid, db):
            stopped += 1
    return stopped


def is_job_running(job_id: int) -> bool:
    """Checks if a job's subprocess is actively executing."""
    with _PROCESS_LOCK:
        proc = _ACTIVE_PROCESSES.get(job_id)
        return bool(proc and proc.poll() is None)
