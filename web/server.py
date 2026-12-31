"""
FastAPI Server providing REST APIs and serving the Web UI Console.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Dict, List, Optional, Set
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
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

from fastapi import BackgroundTasks, Body, FastAPI, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import yaml

from core.auth import GoogleAuthManager
from core.config import AppConfig, load_config, save_domains
from core.db import MigrationDB
from core.logger import get_logger
from core.pause_manager import is_migration_paused, pause_all, resume_all, pause_user, unpause_user
from migrators.imapsync_migrator import stop_all_imapsync_jobs
from utils.discovery import discover_users, fetch_directory_users
from utils.domain_swap import DomainSwapManager
from utils.mailer import (
    get_smtp_config,
    save_smtp_config,
    send_login_otp_email,
    send_magic_link_email,
    send_verification_email,
    test_smtp_connection,
    send_migration_progress_email,
    send_migration_completion_email,
)
from utils.progress_notifier import check_and_notify_progress, get_progress_summary
from utils.report import generate_migration_report
from utils.totp import (
    format_secret_display,
    generate_email_otp,
    generate_secret,
    get_totp_uri,
    verify_totp_code,
)
from utils.user_provisioner import UserProvisioner
from utils.validator import PreflightValidator
from migrators.chat_migrator import ChatMigrator, CHAT_IMPORT_SCOPE
from migrators.imapsync_migrator import (
    IMAP_PROVIDER_PRESETS,
    find_imapsync_binary,
    test_imap_connection,
    run_imapsync_job,
    stop_imapsync_job,
    is_job_running,
)

app = FastAPI(title="Google Workspace Migration Console", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Shared state
config: AppConfig = load_config()
db = MigrationDB(config.database_path)
logger = get_logger()

# Recover any stalled IN_PROGRESS accounts left behind by a server crash/reboot
try:
    stalled_count = db.reset_stalled_in_progress_users()
    if stalled_count > 0:
        logger.info(f"Recovered {stalled_count} stalled IN_PROGRESS account(s) from previous crash -> reset to PENDING.")
except Exception as e:
    logger.warning(f"Note on startup recovery: {e}")

executor = ThreadPoolExecutor(max_workers=config.max_parallel_users)
active_migration_running = False
active_futures: Dict[str, Any] = {}
migration_paused: bool = False
supervisor_running: bool = False
supervisor_lock = threading.Lock()
supervisor_target_filter: Optional[set] = None
supervisor_resume_only: bool = True
supervisor_query: Optional[str] = None

# Static directory
STATIC_DIR = Path(__file__).parent / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.middleware("http")
async def force_no_cache_middleware(request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


# ------------------------------------------------------------------------------
# Request Models
# ------------------------------------------------------------------------------
class SignupRequest(BaseModel):
    email: str
    name: Optional[str] = ""
    role: Optional[str] = "USER"


class SigninRequest(BaseModel):
    token: Optional[str] = None
    email: Optional[str] = None
    code: Optional[str] = None


class VerifyEmailRequest(BaseModel):
    email: str
    code: Optional[str] = None
    token: Optional[str] = None


class TotpActivateRequest(BaseModel):
    code: str
    email: Optional[str] = None


class OtpRequest(BaseModel):
    email: str


class OtpVerifyRequest(BaseModel):
    email: str
    code: str


class MagicLinkRequest(BaseModel):
    email: str


class SmtpConfigRequest(BaseModel):
    host: Optional[str] = None
    smtp_host: Optional[str] = None
    port: Optional[int] = 587
    smtp_port: Optional[int] = None
    user: Optional[str] = None
    smtp_user: Optional[str] = None
    password: Optional[str] = None
    smtp_pass: Optional[str] = None
    from_email: Optional[str] = None
    smtp_from: Optional[str] = None
    tls: Optional[bool] = True
    smtp_tls: Optional[bool] = None


class SmtpTestRequest(BaseModel):
    email: Optional[str] = None
    test_email: Optional[str] = None
    host: Optional[str] = None
    smtp_host: Optional[str] = None
    port: Optional[int] = None
    smtp_port: Optional[int] = None
    user: Optional[str] = None
    smtp_user: Optional[str] = None
    password: Optional[str] = None
    smtp_pass: Optional[str] = None
    from_email: Optional[str] = None
    smtp_from: Optional[str] = None
    tls: Optional[bool] = None
    smtp_tls: Optional[bool] = None


class DomainUpdateRequest(BaseModel):
    source_domain: str
    dest_domain: str
    holding_domain: str


class ProvisionRequest(BaseModel):
    target_domain: Optional[str] = None
    dest_admin_email: Optional[str] = None
    source_admin_email: Optional[str] = None
    source_domain: Optional[str] = None
    source_users: Optional[List[Dict[str, Any]]] = None
    default_password: Optional[str] = None


class SyncNamesRequest(BaseModel):
    pairs: Optional[List[Dict[str, str]]] = None
    dest_admin_email: Optional[str] = None
    source_admin_email: Optional[str] = None


class RenameRequest(BaseModel):
    tenant: str  # 'source' or 'dest'
    from_domain: str
    to_domain: str
    remove_alias: bool = True


class MigrateUserRequest(BaseModel):
    source_email: str
    target_email: Optional[str] = None
    migrate_mail: Optional[bool] = None
    migrate_drive: Optional[bool] = None
    migrate_contacts: Optional[bool] = None
    migrate_calendar: Optional[bool] = None
    migrate_chat: Optional[bool] = None
    query: Optional[str] = None


class StartMigrationRequest(BaseModel):
    query: Optional[str] = None
    accounts: Optional[List[str]] = None
    domain: Optional[str] = None
    resume_only: bool = False


class DeleteDomainRequest(BaseModel):
    domain: str
    all_inactive: Optional[bool] = True
    force: Optional[bool] = False


class ImapTestRequest(BaseModel):
    host: str
    port: Optional[int] = 993
    ssl: Optional[bool] = True
    user: str
    password: Optional[str] = ""
    auth_mech: Optional[str] = "LOGIN"


class ImapSyncRequest(BaseModel):
    source_host: str
    source_port: Optional[int] = 993
    source_ssl: Optional[bool] = True
    source_user: str
    source_pass: Optional[str] = ""
    source_auth_mech: Optional[str] = "LOGIN"
    target_host: str
    target_port: Optional[int] = 993
    target_ssl: Optional[bool] = True
    target_user: str
    target_pass: Optional[str] = ""
    target_auth_mech: Optional[str] = "LOGIN"
    dry_run: Optional[bool] = False
    subfolder_dest: Optional[str] = ""
    exclude_folders: Optional[str] = ""


class FindUsersRequest(BaseModel):
    domain: Optional[str] = None
    admin_email: Optional[str] = None


class MappingItem(BaseModel):
    source_user: str
    target_user: str
    migrate_mail: bool = True
    migrate_drive: bool = True
    migrate_contacts: bool = True
    migrate_calendar: bool = True
    migrate_chat: bool = False


class SaveMappingRequest(BaseModel):
    mappings: List[MappingItem]
    auto_start: bool = True


class CredentialsPasteRequest(BaseModel):
    json_content: str


class ChatImportTestRequest(BaseModel):
    target_email: str
    source_email: Optional[str] = None


class ChatMigrateUserRequest(BaseModel):
    source_email: str
    target_email: Optional[str] = None


REQUIRED_SCOPES_LIST = [
    "https://mail.google.com/",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/contacts",
    "https://www.googleapis.com/auth/contacts.other.readonly",
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/chat.import",
    "https://www.googleapis.com/auth/chat.spaces.readonly",
    "https://www.googleapis.com/auth/chat.messages.readonly",
    "https://www.googleapis.com/auth/chat.memberships.readonly",
    "https://www.googleapis.com/auth/chat.memberships",
    "https://www.googleapis.com/auth/admin.directory.user",
    "https://www.googleapis.com/auth/admin.directory.group",
]
REQUIRED_SCOPES_STRING = ",".join(REQUIRED_SCOPES_LIST)


def _apply_service_account_json(data: Dict[str, Any]) -> Dict[str, Any]:
    """Saves service account JSON and updates config.yaml."""
    global config
    if "client_id" not in data or "client_email" not in data or "private_key" not in data:
        raise HTTPException(
            status_code=400,
            detail="Invalid Google Service Account JSON. Missing 'client_id', 'client_email', or 'private_key'."
        )

    creds_dir = Path("credentials")
    creds_dir.mkdir(parents=True, exist_ok=True)
    target_path = creds_dir / "service_account.json"

    with open(target_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

    # Update config.yaml to use this key for both source and destination
    cfg_file = Path("config.yaml")
    if cfg_file.exists():
        with open(cfg_file, "r", encoding="utf-8") as f:
            cfg_data = yaml.safe_load(f) or {}
        if "credentials" not in cfg_data:
            cfg_data["credentials"] = {}
        cfg_data["credentials"]["source_service_account_path"] = str(target_path)
        cfg_data["credentials"]["dest_service_account_path"] = str(target_path)
        with open(cfg_file, "w", encoding="utf-8") as f:
            yaml.safe_dump(cfg_data, f, default_flow_style=False, sort_keys=False)

    config = load_config("config.yaml")
    return {
        "status": "CONFIGURED",
        "client_id": data.get("client_id"),
        "client_email": data.get("client_email"),
        "project_id": data.get("project_id"),
        "scopes_list": REQUIRED_SCOPES_LIST,
        "scopes_string": REQUIRED_SCOPES_STRING,
    }


# ------------------------------------------------------------------------------
# Root and SOP Pages
# ------------------------------------------------------------------------------
NO_CACHE_HEADERS = {
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}


@app.get("/")
@app.get("/login")
def get_index():
    index_file = STATIC_DIR / "index.html"
    if index_file.exists():
        return FileResponse(index_file, headers=NO_CACHE_HEADERS)
    return HTMLResponse("<h1>Google Workspace Migration Web UI loading...</h1>")


@app.get("/logout")
def get_logout():
    return RedirectResponse(url="/login?logout=1", headers=NO_CACHE_HEADERS)


@app.get("/work-document")
def get_work_document():
    """Returns the printable Work Document & SOP."""
    doc_html = Path("MIGRATION_WORK_DOCUMENT.html")
    if doc_html.exists():
        return FileResponse(doc_html, media_type="text/html", headers=NO_CACHE_HEADERS)
    return FileResponse("MIGRATION_WORK_DOCUMENT.md", media_type="text/markdown", headers=NO_CACHE_HEADERS)


# ------------------------------------------------------------------------------
# Auth Endpoints (Passwordless Access with Token / Magic Link)
# ------------------------------------------------------------------------------
def _extract_token(request: Request) -> Optional[str]:
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header[7:].strip()
    custom_header = request.headers.get("X-Auth-Token")
    if custom_header:
        return custom_header.strip()
    query_token = request.query_params.get("token")
    if query_token:
        return query_token.strip()
    return None


@app.post("/api/auth/signup")
def auth_signup(req: SignupRequest, request: Request):
    """User signup: Dispatches verification email with OTP & Authenticator setup link."""
    email = req.email.strip().lower()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Please provide a valid email address.")

    admin_env_email = os.getenv("ADMIN_EMAIL", "admin@example.com").strip().lower()
    if email == admin_env_email:
        role = "ADMIN"
    else:
        role = "USER"  # Signups can NEVER self-promote to ADMIN

    name = req.name.strip() if req.name else email.split("@")[0].capitalize()

    user = db.create_app_user(email=email, name=name, role=role)
    base_url = str(request.base_url).rstrip("/")

    # Generate 6-digit email verification OTP (15 min expiry)
    otp_code = generate_email_otp()
    expires_at = (datetime.utcnow() + timedelta(minutes=15)).isoformat()
    db.set_app_user_otp(user["id"], otp_code, expires_at)

    # Generate or reuse TOTP secret for Authenticator App
    secret = user.get("totp_secret") or generate_secret()
    db.set_totp_secret(user["id"], secret)

    verify_link = f"{base_url}/?verify_email={user['email']}&token={user['token']}"
    magic_link = f"{base_url}/?token={user['token']}"

    mail_res = send_verification_email(
        to_email=email,
        user_name=user.get("name", "User"),
        verify_link=verify_link,
        otp_code=otp_code,
    )

    otp_sent = mail_res.get("sent", False)

    return {
        "status": "SUCCESS",
        "user": user,
        "email": email,
        "token": user["token"],
        "otp_sent": otp_sent,
        "otp_code": otp_code if not otp_sent else None,
        "reason": mail_res.get("reason"),
        "verify_link": None,
        "magic_link": None,
        "totp_secret": secret,
        "totp_secret_display": format_secret_display(secret),
        "totp_uri": get_totp_uri(secret, email),
        "message": (
            f"Verification email sent to {email}. Check your inbox for your 6-digit code to pair your Authenticator App."
            if otp_sent
            else f"SMTP mail delivery failed ({mail_res.get('reason', 'connection refused')}). Use the direct verification code shown below."
        ),
    }


@app.post("/api/auth/verify-email")
def auth_verify_email(req: VerifyEmailRequest, request: Request):
    """Verifies a user's email via 6-digit OTP code or verification token."""
    email = req.email.strip().lower()
    user = db.get_app_user_by_email(email)
    if not user:
        raise HTTPException(status_code=404, detail="Account not found.")

    verified = False
    # If 6-digit code was submitted, it MUST match the actual generated OTP in the database!
    if req.code and req.code.strip():
        verified_user = db.verify_app_user_otp(email, req.code.strip())
        if verified_user:
            verified = True
            user = verified_user
        else:
            raise HTTPException(status_code=400, detail="Invalid or expired 6-digit verification code.")
    # Direct verification via email link click (?token=...)
    elif req.token and req.token.strip() == user.get("token"):
        verified = True

    if not verified:
        raise HTTPException(status_code=400, detail="Please enter a valid verification code.")

    db.verify_email(user["id"])
    secret = user.get("totp_secret") or generate_secret()
    db.set_totp_secret(user["id"], secret)

    return {
        "status": "SUCCESS",
        "verified": True,
        "user": user,
        "token": user["token"],
        "totp_enabled": bool(user.get("totp_enabled")),
        "totp_secret": secret,
        "totp_secret_display": format_secret_display(secret),
        "totp_uri": get_totp_uri(secret, user["email"]),
        "message": "Email verified! You can now pair your Authenticator App.",
    }


@app.post("/api/auth/totp/setup")
def auth_totp_setup(request: Request):
    """Returns TOTP secret and otpauth URI for pairing Authenticator App."""
    token = _extract_token(request)
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required.")
    user = db.get_app_user_by_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid token.")

    secret = user.get("totp_secret") or generate_secret()
    db.set_totp_secret(user["id"], secret)

    return {
        "secret": secret,
        "secret_display": format_secret_display(secret),
        "uri": get_totp_uri(secret, user["email"]),
        "totp_enabled": bool(user.get("totp_enabled")),
    }


@app.post("/api/auth/totp/activate")
def auth_totp_activate(req: TotpActivateRequest, request: Request):
    """Verifies 6-digit Authenticator code and enables Authenticator App login."""
    user = None
    token = _extract_token(request)
    if token:
        user = db.get_app_user_by_token(token)
    if not user and req.email:
        user = db.get_app_user_by_email(req.email.strip().lower())
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")

    secret = user.get("totp_secret")
    if not secret:
        raise HTTPException(status_code=400, detail="No Authenticator pairing key found. Please restart setup.")

    if not verify_totp_code(secret, req.code.strip()):
        raise HTTPException(status_code=400, detail="Invalid 6-digit Authenticator code. Check your app and try again.")

    db.activate_totp(user["id"])
    return {
        "status": "SUCCESS",
        "message": "✅ Authenticator App (2FA) successfully paired and activated!",
        "user": db.get_app_user_by_id(user["id"]),
    }


@app.post("/api/auth/totp/disable")
def auth_totp_disable(request: Request):
    """Disables Authenticator App 2FA for the current user."""
    token = _extract_token(request)
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required.")
    user = db.get_app_user_by_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid token.")
    db.disable_totp(user["id"])
    return {
        "status": "SUCCESS",
        "message": "Authenticator App login has been disabled.",
        "user": db.get_app_user_by_id(user["id"]),
    }


@app.post("/api/auth/otp/request")
def auth_request_otp(req: OtpRequest, request: Request):
    """Requests a sign-in OTP or prompts for Authenticator App code."""
    email = req.email.strip().lower()
    user = db.get_app_user_by_email(email)
    if not user:
        raise HTTPException(status_code=404, detail=f"No account found with email '{email}'. Please sign up first.")

    # If Authenticator (TOTP) is enabled, prompt directly for the 6-digit app code!
    if user.get("totp_enabled"):
        return {
            "status": "TOTP_REQUIRED",
            "method": "AUTHENTICATOR",
            "email": email,
            "message": "Enter the 6-digit code from your Google Authenticator or 2FA App.",
        }

    # Otherwise dispatch Email OTP code
    otp_code = generate_email_otp()
    expires_at = (datetime.utcnow() + timedelta(minutes=10)).isoformat()
    db.set_app_user_otp(user["id"], otp_code, expires_at)

    base_url = str(request.base_url).rstrip("/")
    magic_link = f"{base_url}/?token={user['token']}"

    mail_res = send_login_otp_email(
        to_email=email,
        user_name=user.get("name", "User"),
        otp_code=otp_code,
        magic_link=magic_link,
    )

    otp_sent = mail_res.get("sent", False)
    reason = mail_res.get("reason")
    if not otp_sent:
        logger.warning(f"[AUTH] Failed to send login OTP email to {email}: {reason}")

    return {
        "status": "EMAIL_OTP_SENT",
        "method": "EMAIL_OTP",
        "email": email,
        "otp_sent": otp_sent,
        "otp_code": otp_code if not otp_sent else None,
        "reason": reason,
        "message": (
            f"A 6-digit sign-in passcode has been sent to {email}."
            if otp_sent
            else f"SMTP delivery failed ({reason}). Use direct passcode: {otp_code}"
        ),
    }


@app.post("/api/auth/otp/verify")
def auth_verify_otp(req: OtpVerifyRequest):
    """Verifies sign-in using Authenticator App 6-digit code or Email OTP."""
    email = req.email.strip().lower()
    code = req.code.strip()
    user = db.get_app_user_by_email(email)
    if not user:
        raise HTTPException(status_code=404, detail="No account found with this email. Please sign up first.")

    # 1. Try Authenticator App (TOTP)
    secret = user.get("totp_secret")
    if secret and verify_totp_code(secret, code):
        if not user.get("totp_enabled"):
            db.activate_totp(user["id"])
        return {
            "status": "SUCCESS",
            "user": user,
            "token": user["token"],
            "method": "AUTHENTICATOR",
            "message": "Successfully authenticated via Authenticator App!",
        }

    # 2. Try Email OTP
    verified_user = db.verify_app_user_otp(email, code)
    if verified_user:
        return {
            "status": "SUCCESS",
            "user": verified_user,
            "token": verified_user["token"],
            "method": "EMAIL_OTP",
            "message": "Successfully authenticated via Email OTP!",
        }

    if user.get("totp_enabled"):
        raise HTTPException(status_code=400, detail="Invalid 6-digit code. Check your Google Authenticator app or request an Email OTP.")
    else:
        raise HTTPException(status_code=400, detail="Invalid or expired 6-digit passcode. Please check your email or resend.")


@app.post("/api/auth/signin")
def auth_signin(req: SigninRequest, request: Request):
    """Passwordless signin using Token, Email, or OTP/Authenticator code."""
    token = req.token.strip() if req.token else None
    if token:
        if "token=" in token:
            import urllib.parse
            if "?" in token:
                q = token.split("?", 1)[1]
            else:
                q = token
            qs = urllib.parse.parse_qs(q)
            if "token" in qs and qs["token"]:
                token = qs["token"][0].strip()

    email = req.email.strip().lower() if req.email else None
    code = req.code.strip() if req.code else None

    user = None
    if token and not email:
        user = db.get_app_user_by_token(token)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid or expired access token.")
    elif email:
        user = db.get_app_user_by_email(email)
        if not user:
            raise HTTPException(
                status_code=404,
                detail=f"No account found with email '{email}'. Please sign up first.",
            )

        # If user supplied a 6-digit code, verify it!
        if code:
            if user.get("totp_enabled"):
                secret = user.get("totp_secret")
                if not secret or not verify_totp_code(secret, code):
                    raise HTTPException(status_code=400, detail="Invalid 6-digit Authenticator code.")
            else:
                verified_user = db.verify_app_user_otp(email, code)
                if not verified_user:
                    raise HTTPException(status_code=400, detail="Invalid or expired verification code.")
                user = verified_user

        elif not token:
            # Check if user has TOTP enabled
            if user.get("totp_enabled"):
                return {
                    "status": "TOTP_REQUIRED",
                    "requires_code": True,
                    "method": "AUTHENTICATOR",
                    "email": user["email"],
                    "name": user["name"],
                    "message": "Please enter the 6-digit code from your Authenticator app.",
                }
            # Otherwise prompt for OTP or Token
            role_desc = "Administrator" if user.get("role") == "ADMIN" else "Operator"
            return {
                "status": "TOKEN_REQUIRED",
                "requires_token": True,
                "email": user["email"],
                "name": user["name"],
                "role": user["role"],
                "message": f"Welcome {user['name']}. Enter your 6-digit OTP or Access Token to sign in.",
            }

        else:
            # Token provided along with email
            admin_env_email = os.getenv("ADMIN_EMAIL", "admin@example.com").strip().lower()
            admin_env_token = os.getenv("ADMIN_TOKEN", "").strip()
            token_matches = (user["token"] == token)
            if not token_matches and email == admin_env_email and admin_env_token and admin_env_token not in ("CHANGE_ME_GENERATE_RANDOM_TOKEN", "your_secure_admin_token") and token == admin_env_token:
                token_matches = True
            if not token_matches and (token.endswith("...") or token.endswith("…")):
                prefix = token.rstrip(".…").strip()
                if len(prefix) >= 10 and user["token"].startswith(prefix):
                    token_matches = True

            if not token_matches:
                raise HTTPException(
                    status_code=401,
                    detail="Invalid Access Token for this account. Please verify your token.",
                )
    else:
        raise HTTPException(
            status_code=400,
            detail="Please provide an access token, verification code, or registered email.",
        )

    base_url = str(request.base_url).rstrip("/")
    magic_link = f"{base_url}/?token={user['token']}"

    return {
        "status": "SUCCESS",
        "user": user,
        "token": user["token"],
        "magic_link": magic_link,
    }


@app.post("/api/auth/send-magic-link")
def auth_send_magic_link(req: MagicLinkRequest, request: Request):
    """Dispatches a passwordless magic sign-in link via SMTP (or returns fallback link)."""
    email = req.email.strip().lower()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Please provide a valid email address.")

    user = db.get_app_user_by_email(email)
    if not user:
        raise HTTPException(
            status_code=404,
            detail=f"No account found with email '{email}'. Please sign up first.",
        )

    base_url = str(request.base_url).rstrip("/")
    magic_link = f"{base_url}/?token={user['token']}"

    result = send_magic_link_email(
        to_email=email,
        user_name=user.get("name", "User"),
        magic_link=magic_link,
        token=user["token"],
    )

    if result.get("sent"):
        return {
            "status": "SENT",
            "sent": True,
            "message": f"A secure magic link has been emailed to {email}. Please check your inbox!",
            "email": email,
        }
    else:
        return {
            "status": "FALLBACK",
            "sent": False,
            "message": result.get("reason", "SMTP is not configured yet on this server."),
            "magic_link": magic_link,
            "token": user["token"],
            "email": email,
        }


@app.get("/api/config/smtp")
def get_smtp_settings():
    """Returns current SMTP settings (password masked)."""
    return get_smtp_config()


@app.post("/api/config/smtp")
def update_smtp_settings(req: SmtpConfigRequest):
    """Updates SMTP configuration in .env and runtime environment."""
    effective_host = (req.host or req.smtp_host or "").strip()
    effective_port = req.smtp_port or req.port or 587
    effective_user = (req.user or req.smtp_user or "").strip()
    effective_pass = req.password if req.password is not None else req.smtp_pass
    effective_from = (req.from_email or req.smtp_from or effective_user).strip()
    effective_tls = req.smtp_tls if req.smtp_tls is not None else (req.tls if req.tls is not None else True)

    if not effective_host or not effective_user:
        raise HTTPException(status_code=400, detail="Both SMTP Host and SMTP Username/Email are required.")

    cfg = save_smtp_config(
        host=effective_host,
        port=effective_port,
        user=effective_user,
        password=effective_pass,
        from_email=effective_from,
        tls=effective_tls,
    )
    return {"status": "SUCCESS", "success": True, "config": cfg}


@app.post("/api/config/smtp/test")
def test_smtp_settings(req: SmtpTestRequest):
    """Sends a test email to verify SMTP credentials."""
    target_email = (req.email or req.test_email or "").strip().lower()
    if not target_email:
        raise HTTPException(status_code=400, detail="Target recipient email is required to send test email.")

    override_cfg = {}
    host = (req.host or req.smtp_host or "").strip()
    if host:
        override_cfg["host"] = host
    port = req.smtp_port or req.port
    if port:
        override_cfg["port"] = port
    user = (req.user or req.smtp_user or "").strip()
    if user:
        override_cfg["user"] = user
    password = req.password if req.password is not None else req.smtp_pass
    if password is not None and password != "":
        override_cfg["password"] = password
    from_email = (req.from_email or req.smtp_from or "").strip()
    if from_email:
        override_cfg["from_email"] = from_email
    tls = req.smtp_tls if req.smtp_tls is not None else req.tls
    if tls is not None:
        override_cfg["tls"] = tls

    res = test_smtp_connection(target_email, override_cfg=override_cfg if override_cfg else None)
    if not res.get("sent"):
        raise HTTPException(status_code=400, detail=f"SMTP test failed: {res.get('reason')}")
    return {"status": "SUCCESS", "success": True, "message": f"Test email sent successfully to {target_email}!"}


@app.get("/api/auth/me")
def auth_me(request: Request):
    """Returns profile for currently authenticated user."""
    token = _extract_token(request)
    if not token:
        return {
            "authenticated": False,
            "user": None,
        }

    user = db.get_app_user_by_token(token)
    if not user:
        return {"authenticated": False, "user": None}

    return {"authenticated": True, "user": user}


@app.get("/api/auth/users")
def auth_list_users(request: Request):
    """Lists all registered users (Admin only)."""
    admin_env_email = os.getenv("ADMIN_EMAIL", "admin@example.com").strip().lower()
    users = db.list_app_users()
    for u in users:
        u["is_primary_admin"] = (u.get("email", "").strip().lower() == admin_env_email)
    return {"users": users}


@app.delete("/api/auth/users/{user_id}")
def auth_delete_user(user_id: int):
    """Deletes an application user."""
    success = db.delete_app_user(user_id)
    if not success:
        raise HTTPException(status_code=400, detail="Cannot delete this user (or Primary Administrator).")
    return {"status": "DELETED", "user_id": user_id}


def remove_accounts_from_mapping_csv(mapping_file: str, accounts_to_remove: Set[str]) -> int:
    """Removes deleted accounts from mapping.csv to prevent them from being resurrected."""
    if not os.path.exists(mapping_file) or not accounts_to_remove:
        return 0
    try:
        norm_remove = {a.strip().lower() for a in accounts_to_remove if a}
        if not norm_remove:
            return 0
        kept_lines = []
        removed_count = 0
        with open(mapping_file, "r", encoding="utf-8") as f:
            lines = f.readlines()
        if not lines:
            return 0
        kept_lines.append(lines[0])  # CSV Header
        for line in lines[1:]:
            parts = line.strip().split(",")
            if parts and parts[0].strip().lower() in norm_remove:
                removed_count += 1
            else:
                kept_lines.append(line)
        if removed_count > 0:
            with open(mapping_file, "w", encoding="utf-8") as f:
                f.writelines(kept_lines)
            logger.info(f"Removed {removed_count} deleted account(s) from {mapping_file}.")
        return removed_count
    except Exception as e:
        logger.warning(f"Could not remove accounts from mapping CSV: {e}")
        return 0


@app.delete("/api/users/{source_user:path}")
def delete_migration_process_user(source_user: str):
    """Deletes an account process/mapping from the migration table and tasks."""
    norm_user = source_user.strip().lower()
    pause_user(norm_user)
    if norm_user in active_futures:
        fut = active_futures[norm_user]
        fut.cancel()
        try:
            del active_futures[norm_user]
        except Exception:
            pass

    remove_accounts_from_mapping_csv(config.mapping_file, {norm_user})
    success = db.delete_migration_user(source_user)
    if not success:
        raise HTTPException(status_code=404, detail=f"Account '{source_user}' not found in migration queue.")
    return {"status": "DELETED", "source_user": source_user}


@app.post("/api/users/delete-completed-domain")
def delete_completed_domain_endpoint(req: DeleteDomainRequest, request: Request):
    """Deletes migration records for accounts under a specific domain (or ALL domains)."""
    token = _extract_token(request)
    current_app_user = db.get_app_user_by_token(token) if token else None
    is_admin = bool(current_app_user and current_app_user.get("role") == "ADMIN")
    filter_user = None if is_admin else (current_app_user["email"].strip().lower() if current_app_user else None)

    all_inactive = req.all_inactive if req.all_inactive is not None else True
    force = bool(req.force or (req.domain and req.domain.strip().upper() != "ALL"))
    norm_domain = req.domain.strip().lower()

    # Cancel any active futures for this domain if deleting domain
    if force:
        for u, fut in list(active_futures.items()):
            u_dom = u.split("@")[-1].strip().lower() if "@" in u else ""
            if norm_domain == "all" or u_dom == norm_domain:
                pause_user(u)
                fut.cancel()
                try:
                    del active_futures[u]
                except Exception:
                    pass

    deleted = db.delete_completed_domain_users(
        req.domain,
        filter_user=filter_user,
        all_inactive=all_inactive,
        force=force,
    )
    if deleted:
        remove_accounts_from_mapping_csv(config.mapping_file, set(deleted))

    return {
        "status": "DELETED",
        "domain": req.domain,
        "count": len(deleted),
        "deleted_users": deleted,
    }


@app.get("/api/credentials/info")
def get_credentials_info():
    """Returns whether service account credentials exist and the Client ID to authorize."""
    # Check if credentials file exists
    key_path = Path(config.source_service_account_path)
    if not key_path.exists():
        # Also check default credentials/service_account.json
        alt_path = Path("credentials/service_account.json")
        if alt_path.exists():
            key_path = alt_path

    if key_path.exists():
        try:
            with open(key_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return {
                "configured": True,
                "client_id": data.get("client_id"),
                "client_email": data.get("client_email"),
                "project_id": data.get("project_id"),
                "key_path": str(key_path),
                "scopes_list": REQUIRED_SCOPES_LIST,
                "scopes_string": REQUIRED_SCOPES_STRING,
            }
        except Exception:
            pass

    return {
        "configured": False,
        "client_id": None,
        "client_email": None,
        "key_path": str(key_path),
        "scopes_list": REQUIRED_SCOPES_LIST,
        "scopes_string": REQUIRED_SCOPES_STRING,
    }


@app.post("/api/credentials/upload")
async def upload_credentials_file(file: UploadFile = File(...)):
    """Uploads a service account JSON file from browser."""
    try:
        content = await file.read()
        data = json.loads(content.decode("utf-8"))
        res = _apply_service_account_json(data)
        return res
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Uploaded file is not valid JSON.")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/credentials/paste")
def paste_credentials_json(req: CredentialsPasteRequest):
    """Pastes service account JSON text directly."""
    try:
        data = json.loads(req.json_content.strip())
        res = _apply_service_account_json(data)
        return res
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Pasted content is not valid JSON.")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/status")
def get_status(request: Request):
    """Returns dashboard metrics, active workers, logs, and accounts progress."""
    token = _extract_token(request)
    current_app_user = db.get_app_user_by_token(token) if token else None
    is_admin = bool(current_app_user and current_app_user.get("role") == "ADMIN")

    # Operators only see their own accounts and logs
    filter_user = None if is_admin else (current_app_user["email"].strip().lower() if current_app_user else None)

    users = db.get_all_users_list(filter_user=filter_user) if (is_admin or filter_user) else []

    # Active user workers for this context
    user_accounts_set = {u["source_user"].lower() for u in users}
    active_user_list = [
        user for user, fut in list(active_futures.items())
        if not fut.done() and (is_admin or user.lower() in user_accounts_set)
    ]
    is_paused = is_migration_paused() or migration_paused
    is_engine_active = (supervisor_running or len(active_user_list) > 0) and not is_paused

    if is_admin:
        stats = db.get_summary_stats()
        from core.logger import get_recent_logs
        recent_logs = get_recent_logs(limit=30)
    else:
        # Calculate totals specifically for this operator's users
        source_bytes = sum(int(u.get("source_total_bytes") or 0) for u in users)
        source_files = sum(int(u.get("total_drive_files") or 0) for u in users)
        source_contacts = sum(int(u.get("total_contacts") or 0) for u in users)
        source_calendar = sum(int(u.get("total_calendar_events") or 0) for u in users)
        source_emails = sum(int(u.get("total_emails") or 0) for u in users)
        source_chat_msgs = sum(int(u.get("total_chat_messages") or 0) for u in users)

        migrated_bytes = sum(int(u.get("total_bytes_migrated") or 0) for u in users)
        migrated_files = sum(int(u.get("drive_files_migrated") or 0) for u in users)
        migrated_contacts = sum(int(u.get("contacts_migrated") or 0) for u in users)
        migrated_calendar = sum(int(u.get("calendar_events_migrated") or 0) for u in users)
        migrated_emails = sum(int(u.get("emails_migrated") or 0) for u in users)
        migrated_chat_msgs = sum(int(u.get("chat_messages_migrated") or 0) for u in users)

        rem_bytes = sum(int(u.get("drive_bytes_remaining") or 0) for u in users)
        rem_files = sum(int(u.get("drive_files_remaining") or 0) for u in users)
        rem_contacts = sum(int(u.get("contacts_remaining") or 0) for u in users)
        rem_calendar = sum(int(u.get("calendar_events_remaining") or 0) for u in users)
        rem_emails = sum(int(u.get("emails_remaining") if "emails_remaining" in u else max(0, int(u.get("total_emails") or 0) - int(u.get("emails_migrated") or 0))) for u in users)
        rem_chat_msgs = sum(int(u.get("chat_messages_remaining") or 0) for u in users)
        rem_items = rem_files + rem_contacts + rem_calendar + rem_emails + rem_chat_msgs

        completed_accs = sum(1 for u in users if u.get("overall_status") in ("COMPLETED", "SUCCESS"))
        rem_accs = max(0, len(users) - completed_accs)

        stats = {
            "total_users": len(users),
            "users": {
                "COMPLETED": completed_accs,
                "IN_PROGRESS": sum(1 for u in users if u.get("overall_status") in ("IN_PROGRESS", "RUNNING")),
                "FAILED": sum(1 for u in users if u.get("overall_status") == "FAILED"),
                "PENDING": sum(1 for u in users if u.get("overall_status") == "PENDING"),
            },
            "drive": {"SUCCESS": {"count": migrated_files, "bytes": migrated_bytes}},
            "emails": {"SUCCESS": migrated_emails},
            "contacts": {"SUCCESS": migrated_contacts},
            "calendar": {"SUCCESS": migrated_calendar},
            "chat": {"SUCCESS": migrated_chat_msgs},
            "totals": {
                "source_bytes": source_bytes,
                "source_files": source_files,
                "source_contacts": source_contacts,
                "source_calendar_events": source_calendar,
                "source_emails": source_emails,
                "source_chat_messages": source_chat_msgs,
                "source_total_items": source_files + source_contacts + source_calendar + source_emails + source_chat_msgs,
                "migrated_bytes": migrated_bytes,
                "migrated_files": migrated_files,
                "migrated_contacts": migrated_contacts,
                "migrated_calendar_events": migrated_calendar,
                "migrated_emails": migrated_emails,
                "migrated_chat_messages": migrated_chat_msgs,
                "total_items_migrated": migrated_files + migrated_contacts + migrated_calendar + migrated_emails + migrated_chat_msgs,
                "remaining_bytes": rem_bytes,
                "remaining_files": rem_files,
                "remaining_contacts": rem_contacts,
                "remaining_calendar": rem_calendar,
                "remaining_emails": rem_emails,
                "remaining_chat_messages": rem_chat_msgs,
                "remaining_items": rem_items,
                "completed_accounts": completed_accs,
                "remaining_accounts": rem_accs,
            }
        }

        from core.logger import get_recent_logs
        all_logs = get_recent_logs(limit=50)
        user_filter_keywords = [k for k in ([filter_user] + list(user_accounts_set)) if k]
        recent_logs = [
            l for l in all_logs
            if user_filter_keywords and any(kw in (l.get("message") or "").lower() for kw in user_filter_keywords)
        ]
        if not recent_logs and filter_user:
            recent_logs = [{
                "timestamp": datetime.now().strftime("%H:%M:%S"),
                "level": "INFO",
                "message": f"Welcome {filter_user}. Showing live progress for your accounts.",
            }]

    return {
        "is_running": is_engine_active,
        "engine_status": "PAUSED" if is_paused else ("RUNNING" if is_engine_active else "IDLE"),
        "active_users": active_user_list,
        "database": db.database_type,
        "stats": stats,
        "users": users,
        "recent_logs": recent_logs,
        "domains": {
            "source_domain": config.domains.source_domain,
            "dest_domain": config.domains.dest_domain,
            "holding_domain": config.domains.holding_domain,
        },
        "config": {
            "source_admin": config.source_admin_email,
            "dest_admin": config.dest_admin_email,
            "max_parallel_users": config.max_parallel_users,
            "mail_enabled": config.mail.enabled,
            "drive_enabled": config.drive.enabled,
            "contacts_enabled": config.contacts.enabled,
            "calendar_enabled": config.calendar.enabled,
            "chat_enabled": config.chat.enabled,
        },
    }


@app.get("/api/notifications/progress")
def get_progress_notifications_endpoint(request: Request):
    """Returns milestone progress notifications history and current milestone status."""
    token = _extract_token(request)
    current_app_user = db.get_app_user_by_token(token) if token else None
    is_admin = bool(current_app_user and current_app_user.get("role") == "ADMIN")
    user_email = current_app_user["email"].strip().lower() if current_app_user else None

    run_id = db.get_active_run_id()
    filter_email = None if is_admin else user_email
    notifications = db.get_progress_notifications(recipient_email=filter_email, limit=50)
    current_summary = get_progress_summary(db, filter_user=user_email if not is_admin else None)

    return {
        "active_run_id": run_id,
        "current_percent": current_summary["percent"],
        "summary": current_summary,
        "notifications": notifications,
    }


@app.post("/api/notifications/test-milestone")
def test_milestone_notification_endpoint(
    request: Request,
    payload: Dict[str, Any] = Body(...),
):
    """
    Manually dispatches a test progress milestone (e.g. 10%, 50%, or 100%) to the user's registered email.
    """
    token = _extract_token(request)
    current_app_user = db.get_app_user_by_token(token) if token else None
    if not current_app_user:
        raise HTTPException(status_code=401, detail="Authentication token required.")

    target_email = payload.get("email") or current_app_user["email"]
    milestone = int(payload.get("milestone", 50))
    user_name = current_app_user.get("name") or target_email.split("@")[0]

    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    console_url = f"{scheme}://{host}"

    summary = get_progress_summary(db, filter_user=target_email)

    if milestone >= 100:
        res = send_migration_completion_email(
            to_email=target_email,
            user_name=user_name,
            stats=summary,
            account_details=summary.get("accounts"),
            console_url=console_url,
        )
    else:
        res = send_migration_progress_email(
            to_email=target_email,
            user_name=user_name,
            percent=milestone,
            stats=summary,
            console_url=console_url,
        )

    return res



@app.post("/api/scan-source")
def scan_source_endpoint(
    background_tasks: BackgroundTasks,
    single_user: Optional[str] = None,
    sync: bool = False,
):
    """Triggers parallel scan of source data volume and item counts across all accounts or single user."""
    from utils.source_inspector import inspect_all_source_users, inspect_single_user_source
    auth = GoogleAuthManager(config.source_service_account_path, config.dest_service_account_path)

    if single_user:
        res = inspect_single_user_source(
            user_email=single_user,
            auth=auth,
            db=db,
            inspect_drive=bool(config.drive.enabled),
            inspect_contacts=bool(config.contacts.enabled),
            inspect_calendar=bool(config.calendar.enabled),
            inspect_mail=bool(config.mail.enabled),
        )
        return {"status": "SUCCESS", "message": f"Scanned source for {single_user}", "result": res}

    if sync:
        summary = inspect_all_source_users(config=config, auth=auth, db=db, max_workers=6)
        return {"status": "SUCCESS", "message": "Source inspection completed.", "summary": summary}

    def _run_scan():
        inspect_all_source_users(config=config, auth=auth, db=db, max_workers=6)

    background_tasks.add_task(_run_scan)
    return {"status": "SUCCESS", "message": "Source inspection initiated in background."}


@app.get("/api/logs")
def get_logs(
    request: Request,
    service: Optional[str] = None,
    source_user: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
):
    """Returns item-level audit and activity logs with query filtering."""
    token = _extract_token(request)
    current_app_user = db.get_app_user_by_token(token) if token else None
    is_admin = bool(current_app_user and current_app_user.get("role") == "ADMIN")

    allowed_users = None
    if not is_admin:
        filter_user = current_app_user["email"].strip().lower() if current_app_user else None
        operator_users = {u["source_user"].lower() for u in db.get_all_users_list(filter_user=filter_user)} if filter_user else set()
        if source_user:
            if source_user.strip().lower() not in operator_users:
                return {
                    "logs": [],
                    "stats": {"total_logs": 0, "by_service": {}, "by_status": {}},
                    "database": db.database_type,
                }
        else:
            if not operator_users:
                return {
                    "logs": [],
                    "stats": {"total_logs": 0, "by_service": {}, "by_status": {}},
                    "database": db.database_type,
                }
            allowed_users = list(operator_users)

    logs = db.get_audit_logs(
        service=service,
        source_user=source_user,
        status=status,
        limit=limit,
        offset=offset,
        allowed_users=allowed_users,
    )
    stats = db.get_audit_stats(source_user=source_user, allowed_users=allowed_users)
    return {
        "logs": logs,
        "stats": stats,
        "database": db.database_type,
    }


@app.get("/api/config/domains")
def get_domains():
    """Returns current domain configuration."""
    return {
        "source_domain": config.domains.source_domain,
        "dest_domain": config.domains.dest_domain,
        "holding_domain": config.domains.holding_domain,
    }


@app.post("/api/config/domains")
def update_domains(req: DomainUpdateRequest):
    """Updates and saves domains in config.yaml."""
    global config
    save_domains(
        config_path="config.yaml",
        source_domain=req.source_domain,
        dest_domain=req.dest_domain,
        holding_domain=req.holding_domain,
    )
    config = load_config("config.yaml")
    return {
        "status": "UPDATED",
        "domains": {
            "source_domain": config.domains.source_domain,
            "dest_domain": config.domains.dest_domain,
            "holding_domain": config.domains.holding_domain,
        },
    }


@app.post("/api/preflight")
def run_preflight():
    """Runs pre-flight authorization and API scope checklist."""
    validator = PreflightValidator(config)
    passed = validator.run_all_checks()
    return {
        "passed": passed,
        "checks": [{"category": c[0], "check": c[1], "status": c[2]} for c in validator.results],
    }


@app.post("/api/discover")
def run_discovery(request: Request, target_domain: Optional[str] = Query(None)):
    """Auto-discovers source users and updates mapping.csv."""
    tgt = target_domain or config.domains.dest_domain
    count = discover_users(config, target_domain=tgt)
    # Register discovered users in DB
    from cli import parse_mapping_csv
    jobs = parse_mapping_csv(config.mapping_file)
    token = _extract_token(request)
    current_app_user = db.get_app_user_by_token(token) if token else None
    operator_email = current_app_user["email"].strip().lower() if current_app_user else None

    for j in jobs:
        db.register_user(j["source_user"], j["target_user"], created_by=operator_email)
    return {"discovered_count": count, "jobs": jobs}


def validate_dwd_connection(key_path: str, domain: str, admin_email: str):
    """Tests Domain-Wide Delegation authorization against Google Workspace Directory API.
    Returns (is_verified: bool, client_id: str, message: str).
    """
    if not Path(key_path).exists():
        return False, "", "Service Account JSON key file not found on server. Please upload it via Admin Console."

    client_id = ""
    try:
        with open(key_path, "r", encoding="utf-8") as f:
            sa_data = json.load(f)
            client_id = sa_data.get("client_id", "")
    except Exception:
        pass

    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    scopes = ["https://www.googleapis.com/auth/admin.directory.user"]
    try:
        creds = service_account.Credentials.from_service_account_file(
            key_path,
            scopes=scopes,
        ).with_subject(admin_email)
        service = build("admin", "directory_v1", credentials=creds, cache_discovery=False)
        req = service.users().list(domain=domain, maxResults=1)
        req.execute()
        return True, client_id, f"Domain-Wide Delegation successfully authorized and verified for {domain} (Admin: {admin_email})."
    except Exception as e:
        err = str(e)
        if "unauthorized_client" in err:
            msg = (
                f"Google Workspace rejected authorization (unauthorized_client). "
                f"Make sure Client ID '{client_id}' is added in Google Admin (admin.google.com -> Security -> API Controls -> "
                f"Domain-wide Delegation) for tenant '{domain}' with scope: https://www.googleapis.com/auth/admin.directory.user"
            )
        elif "invalid_grant" in err or "Invalid email or User ID" in err:
            msg = (
                f"Super Admin account '{admin_email}' does not exist on Google Workspace for '{domain}'. "
                f"Please enter an existing Google Workspace Super Admin email address (e.g. info@{domain})."
            )
        elif "Resource Not Found" in err or "Not Found" in err or "userDoesNotExist" in err:
            msg = f"Super Admin account '{admin_email}' does not exist on domain '{domain}'. Please verify the Admin Email address."
        else:
            msg = f"DWD Verification Error for '{domain}': {err}"
        return False, client_id, msg


@app.get("/api/validate/preflight")
@app.post("/api/validate/dwd")
def validate_dwd_endpoint(
    req: Optional[FindUsersRequest] = None,
    domain: Optional[str] = None,
    admin_email: Optional[str] = None,
):
    """Validates DWD connection for a given domain and admin email."""
    dom = (req.domain if req and req.domain else domain) or config.domains.source_domain or "primarydomain.com"
    adm = (req.admin_email if req and req.admin_email else admin_email) or config.source_admin_email or f"admin@{dom}"

    key_path = config.source_service_account_path
    if not Path(key_path).exists():
        key_path = "credentials/service_account.json"

    verified, client_id, message = validate_dwd_connection(key_path, dom, adm)
    return {
        "verified": verified,
        "overall_ready": verified,
        "domain": dom,
        "admin_email": adm,
        "client_id": client_id,
        "message": message,
    }


@app.post("/api/users/find-source")
def find_source_users_endpoint(req: FindUsersRequest):
    """Verifies DWD and finds all users from source domain."""
    domain = (req.domain or config.domains.source_domain).strip().lower()
    admin_email = (req.admin_email or config.source_admin_email or f"admin@{domain}").strip().lower()

    key_path = config.source_service_account_path
    if not Path(key_path).exists():
        key_path = "credentials/service_account.json"

    if not Path(key_path).exists():
        raise HTTPException(
            status_code=400,
            detail="Service account JSON key not found. Please upload it in the Admin console first."
        )

    # 1. Verify DWD with Google Workspace Directory API
    verified, client_id, dwd_msg = validate_dwd_connection(key_path, domain, admin_email)
    if not verified:
        logger.warning(f"DWD verification failed for {domain}: {dwd_msg}")
        raise HTTPException(
            status_code=400,
            detail=dwd_msg
        )

    # 2. Fetch real users from Google Workspace Directory API
    try:
        found_users = fetch_directory_users(key_path, admin_email, domain=domain)
    except Exception as e:
        logger.error(f"Directory API lookup for {domain} failed: {e}")
        raise HTTPException(
            status_code=400,
            detail=f"Error reading accounts from Google Directory API: {str(e)}"
        )

    return {
        "status": "SUCCESS",
        "dwd_verified": True,
        "dwd_message": dwd_msg,
        "domain": domain,
        "admin_email": admin_email,
        "count": len(found_users),
        "users": found_users,
    }


@app.post("/api/users/find-dest")
def find_dest_users_endpoint(req: FindUsersRequest):
    """Verifies DWD and finds all users from destination domain."""
    domain = (req.domain or config.domains.dest_domain).strip().lower()
    admin_email = (req.admin_email or config.dest_admin_email or f"admin@{domain}").strip().lower()

    key_path = config.dest_service_account_path
    if not Path(key_path).exists():
        key_path = "credentials/service_account.json"

    if not Path(key_path).exists():
        raise HTTPException(
            status_code=400,
            detail="Service account JSON key not found. Please upload it in the Admin console first."
        )

    verified, client_id, dwd_msg = validate_dwd_connection(key_path, domain, admin_email)
    if not verified:
        logger.warning(f"DWD verification failed for destination {domain}: {dwd_msg}")
        raise HTTPException(
            status_code=400,
            detail=dwd_msg
        )

    try:
        found_users = fetch_directory_users(key_path, admin_email, domain=domain)
    except Exception as e:
        logger.error(f"Directory API lookup for {domain} failed: {e}")
        raise HTTPException(
            status_code=400,
            detail=f"Error reading destination accounts from Google Directory API: {str(e)}"
        )

    return {
        "status": "SUCCESS",
        "dwd_verified": True,
        "dwd_message": dwd_msg,
        "domain": domain,
        "admin_email": admin_email,
        "count": len(found_users),
        "users": found_users,
    }


@app.post("/api/mapping/save-and-start")
def save_mapping_and_start_endpoint(req: SaveMappingRequest, background_tasks: BackgroundTasks, request: Request):
    """Saves user-selected mappings and optionally begins migration."""
    from cli import migrate_single_user_job

    token = _extract_token(request)
    current_app_user = db.get_app_user_by_token(token) if token else None
    operator_email = current_app_user["email"].strip().lower() if current_app_user else None

    csv_lines = ["source_email,target_email,migrate_mail,migrate_drive,migrate_contacts,migrate_calendar,migrate_chat\n"]
    jobs = []

    for m in req.mappings:
        src = m.source_user.strip().lower()
        tgt = m.target_user.strip().lower()
        if not src or not tgt:
            continue

        mail_st = "PENDING" if m.migrate_mail else "SKIPPED"
        drive_st = "PENDING" if m.migrate_drive else "SKIPPED"
        contacts_st = "PENDING" if m.migrate_contacts else "SKIPPED"
        cal_st = "PENDING" if m.migrate_calendar else "SKIPPED"
        chat_st = "PENDING" if m.migrate_chat else "SKIPPED"

        db.register_user(
            src, tgt,
            mail_status=mail_st,
            drive_status=drive_st,
            contacts_status=contacts_st,
            calendar_status=cal_st,
            chat_status=chat_st,
            created_by=operator_email,
        )
        existing_u = db.get_user_status(src)
        if not existing_u or existing_u.get("overall_status") not in ("COMPLETED", "IN_PROGRESS"):
            db.update_user_status(
                src,
                overall_status="PENDING",
                mail_status=mail_st if not existing_u or existing_u.get("mail_status") not in ("SUCCESS", "COMPLETED") else None,
                drive_status=drive_st if not existing_u or existing_u.get("drive_status") not in ("SUCCESS", "COMPLETED") else None,
                contacts_status=contacts_st if not existing_u or existing_u.get("contacts_status") not in ("SUCCESS", "COMPLETED") else None,
                calendar_status=cal_st if not existing_u or existing_u.get("calendar_status") not in ("SUCCESS", "COMPLETED") else None,
                chat_status=chat_st if not existing_u or existing_u.get("chat_status") not in ("SUCCESS", "COMPLETED") else None,
            )
        csv_lines.append(f"{src},{tgt},{m.migrate_mail},{m.migrate_drive},{m.migrate_contacts},{m.migrate_calendar},{m.migrate_chat}\n")

        jobs.append({
            "source_user": src,
            "target_user": tgt,
            "migrate_mail": m.migrate_mail,
            "migrate_drive": m.migrate_drive,
            "migrate_contacts": m.migrate_contacts,
            "migrate_calendar": m.migrate_calendar,
            "migrate_chat": m.migrate_chat,
        })

    # Update mapping.csv
    try:
        with open(config.mapping_file, "w", encoding="utf-8") as f:
            f.writelines(csv_lines)
    except Exception as e:
        logger.error(f"Error updating mapping file: {e}")

    if req.auto_start and jobs:
        def _run_mapped_jobs():
            auth = GoogleAuthManager(config.source_service_account_path, config.dest_service_account_path)
            for j in jobs:
                executor.submit(migrate_single_user_job, j, config, auth, db)

        background_tasks.add_task(_run_mapped_jobs)

    return {
        "status": "STARTED" if req.auto_start else "SAVED",
        "total_jobs": len(jobs),
        "jobs": jobs,
    }


@app.post("/api/provision")
def run_provision(req: ProvisionRequest):
    """Step 2: Clones/creates matching users on destination domain."""
    tgt = req.target_domain or config.domains.dest_domain
    provisioner = UserProvisioner(config)
    try:
        results = provisioner.provision_all(
            target_domain=tgt,
            dest_admin_email=req.dest_admin_email,
            source_admin_email=req.source_admin_email,
            source_users=req.source_users,
            default_password=req.default_password,
        )
        return {"results": results, "total_processed": len(results)}
    except Exception as e:
        logger.error(f"Error provisioning destination accounts: {e}")
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/users/sync-names")
def run_sync_names(req: Optional[SyncNamesRequest] = None):
    """Directly copies exact display names from source Google Workspace to destination users."""
    provisioner = UserProvisioner(config)
    pairs = req.pairs if req and req.pairs else []
    if not pairs:
        from cli import parse_mapping_csv
        if Path(config.mapping_file).exists():
            for j in parse_mapping_csv(config.mapping_file):
                pairs.append({"source_user": j["source_user"], "target_user": j["target_user"]})

    if not pairs:
        raise HTTPException(status_code=400, detail="No user pairs provided or found in mapping.csv to sync names.")

    src_adm = req.source_admin_email if req else None
    dst_adm = req.dest_admin_email if req else None
    try:
        results = provisioner.sync_display_names(pairs, dest_admin_email=dst_adm, source_admin_email=src_adm)
        success_count = sum(1 for r in results if r.get("status") == "SUCCESS")
        return {
            "status": "SUCCESS",
            "total": len(results),
            "synced_count": success_count,
            "results": results,
            "message": f"Successfully synced display names for {success_count} of {len(results)} accounts!"
        }
    except Exception as e:
        logger.error(f"Error syncing user display names: {e}")
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/swap/rename")
def run_rename(req: RenameRequest):
    """Steps 5 & 8: Renames users between domains and strips aliases."""
    mgr = DomainSwapManager(config)
    results = mgr.rename_users(
        tenant=req.tenant,
        from_domain=req.from_domain,
        to_domain=req.to_domain,
        remove_old_alias=req.remove_alias,
    )
    return {"results": results, "total_renamed": len(results)}


@app.get("/api/swap/audit")
def run_audit(tenant: str = Query(...), domain: str = Query(...)):
    """Step 6: Audits if a domain is free from all users, aliases, and groups."""
    mgr = DomainSwapManager(config)
    res = mgr.audit_domain_usage(tenant=tenant, domain_name=domain)
    return res


def _background_migrate_all(
    resume_only: bool = False,
    filter_accounts: Optional[set] = None,
    query: Optional[str] = None,
):
    global active_migration_running, migration_paused, supervisor_running
    global supervisor_target_filter, supervisor_resume_only, supervisor_query

    with supervisor_lock:
        migration_paused = False
        resume_all()
        supervisor_target_filter = filter_accounts
        supervisor_resume_only = resume_only
        supervisor_query = query
        if supervisor_running:
            logger.info("Continuous Migration Supervisor already running; updated parameters applied.")
            return
        supervisor_running = True
        active_migration_running = True

    try:
        from cli import parse_mapping_csv, migrate_single_user_job
        auth = GoogleAuthManager(config.source_service_account_path, config.dest_service_account_path)

        logger.info("🚀 Continuous Migration Supervisor started. Processing accounts continuously until complete.")

        user_failures: Dict[str, int] = {}
        last_failure_time: Dict[str, float] = {}
        consecutive_idle_cycles = 0

        while not is_migration_paused() and not migration_paused:
            current_filter = supervisor_target_filter
            current_resume = supervisor_resume_only
            current_query = supervisor_query

            # 1. Discover all candidate accounts
            jobs = []
            seen_src = set()

            if os.path.exists(config.mapping_file):
                try:
                    for j in parse_mapping_csv(config.mapping_file):
                        s = j["source_user"].strip().lower()
                        if s not in seen_src:
                            seen_src.add(s)
                            jobs.append(j)
                except Exception as e:
                    logger.warning(f"Error parsing mapping file: {e}")

            db_users = db.get_all_users_list()
            for u in db_users:
                src = u["source_user"].strip().lower()
                if src not in seen_src:
                    seen_src.add(src)
                    jobs.append({
                        "source_user": u["source_user"],
                        "target_user": u["target_user"],
                        "migrate_mail": u.get("mail_status") != "SKIPPED",
                        "migrate_drive": u.get("drive_status") != "SKIPPED",
                        "migrate_contacts": u.get("contacts_status") != "SKIPPED",
                        "migrate_calendar": u.get("calendar_status") != "SKIPPED",
                        "migrate_chat": u.get("chat_status") not in ("SKIPPED", None),
                    })

            # 2. Filter candidate accounts that need migration
            pending_jobs = []
            for job in jobs:
                src = job["source_user"].strip().lower()
                if current_filter is not None and src not in current_filter:
                    continue

                if current_query:
                    job["query"] = current_query

                st = db.get_user_status(src)
                # Never re-dispatch completed, successful, or skipped accounts!
                if st and st.get("overall_status") in ("COMPLETED", "SUCCESS", "SKIPPED"):
                    continue

                if current_resume and st:
                    if st.get("overall_status") not in ("PENDING", "PAUSED", "FAILED", "PARTIAL", "IN_PROGRESS"):
                        continue

                # If this user repeatedly failed 3+ times, apply a 3-minute cooldown so other accounts make progress
                if user_failures.get(src, 0) >= 3:
                    if time.time() - last_failure_time.get(src, 0) < 180:
                        continue

                pending_jobs.append(job)

            # Check if all targeted accounts are done
            active_list = [f for f in active_futures.values() if not f.done()]
            if not pending_jobs and not active_list:
                consecutive_idle_cycles += 1
                if consecutive_idle_cycles >= 2:
                    logger.info("🎉 [Supervisor] All targeted accounts completed! Engine entering standby.")
                    try:
                        check_and_notify_progress(db, force_final=True)
                    except Exception as notif_err:
                        logger.warning(f"Error triggering final completion notifications: {notif_err}")
                    break
                time.sleep(3)
                continue

            consecutive_idle_cycles = 0

            # 3. Dispatch available workers up to max_parallel_users
            dispatched = 0
            for job in pending_jobs:
                if is_migration_paused() or migration_paused:
                    break

                src_user = job["source_user"].strip().lower()

                # Skip if already actively running
                if src_user in active_futures and not active_futures[src_user].done():
                    continue

                running_count = sum(1 for f in active_futures.values() if not f.done())
                if running_count >= config.max_parallel_users:
                    break

                fut = executor.submit(migrate_single_user_job, job, config, auth, db)
                active_futures[src_user] = fut
                dispatched += 1

                def _make_done_cb(u_email):
                    def _cb(f):
                        try:
                            res = f.result()
                            if res:
                                user_failures.pop(u_email, None)
                            else:
                                user_failures[u_email] = user_failures.get(u_email, 0) + 1
                                last_failure_time[u_email] = time.time()
                        except Exception as exc:
                            user_failures[u_email] = user_failures.get(u_email, 0) + 1
                            last_failure_time[u_email] = time.time()
                            logger.error(f"[{u_email}] Worker exception: {exc}")
                        finally:
                            if u_email in active_futures and active_futures[u_email] == f:
                                try:
                                    del active_futures[u_email]
                                except Exception:
                                    pass
                            try:
                                check_and_notify_progress(db)
                            except Exception as notif_err:
                                logger.warning(f"Error checking progress notifications on worker done: {notif_err}")
                    return _cb

                fut.add_done_callback(_make_done_cb(src_user))

            if dispatched > 0:
                cur_active = sum(1 for f in active_futures.values() if not f.done())
                logger.info(f"[Supervisor] Dispatched {dispatched} account(s). Active workers: {cur_active}/{config.max_parallel_users}.")

            # 4. Wait for a worker to finish or timeout after 5 seconds to re-evaluate
            active_list = [f for f in active_futures.values() if not f.done()]
            if active_list:
                wait(active_list, timeout=5, return_when=FIRST_COMPLETED)
            else:
                time.sleep(3)

            # Check and trigger milestone email notifications if 10%, 20%, ..., 100% reached
            try:
                check_and_notify_progress(db)
            except Exception as notif_err:
                logger.warning(f"Error evaluating milestone notifications: {notif_err}")

    except Exception as e:
        logger.error(f"Error in continuous migration supervisor: {e}", exc_info=True)
    finally:
        with supervisor_lock:
            supervisor_running = False
            active_migration_running = any(not f.done() for f in active_futures.values())
        try:
            check_and_notify_progress(db, force_final=True)
        except Exception:
            pass
        logger.info("[Supervisor] Continuous migration supervisor loop stopped.")


@app.post("/api/migrate/start")
def start_full_migration(
    background_tasks: BackgroundTasks,
    request: Request,
    req: Optional[StartMigrationRequest] = Body(None),
):
    """Triggers background migration for all users (or current operator's users, or selected domain)."""
    global migration_paused
    migration_paused = False
    resume_all()

    token = _extract_token(request)
    current_app_user = db.get_app_user_by_token(token) if token else None
    is_admin = bool(current_app_user and current_app_user.get("role") == "ADMIN")
    filter_user = None if is_admin else (current_app_user["email"].strip().lower() if current_app_user else None)
    filter_accounts = None

    if filter_user:
        user_list = db.get_all_users_list(filter_user=filter_user)
        filter_accounts = {u["source_user"].strip().lower() for u in user_list}

    if req and req.domain and req.domain.strip().upper() != "ALL":
        target_domain = req.domain.strip().lower()
        all_users = db.get_all_users_list(filter_user=filter_user)
        domain_accounts = {
            u["source_user"].strip().lower()
            for u in all_users
            if u.get("source_user", "").strip().lower().split("@")[-1] == target_domain
        }
        filter_accounts = domain_accounts if filter_accounts is None else (filter_accounts & domain_accounts)

    if req and req.accounts:
        specified = {a.strip().lower() for a in req.accounts}
        filter_accounts = specified if filter_accounts is None else (filter_accounts & specified)

    query_filter = req.query if req else None
    if not (req and req.resume_only):
        db.reset_active_run_id()
    background_tasks.add_task(
        _background_migrate_all,
        resume_only=bool(req and req.resume_only),
        filter_accounts=filter_accounts,
        query=query_filter,
    )
    return {
        "status": "STARTED",
        "domain": req.domain if req else None,
        "query": query_filter,
    }


@app.post("/api/migrate/resume")
def resume_migration(
    background_tasks: BackgroundTasks,
    request: Request,
    req: Optional[StartMigrationRequest] = Body(None),
):
    """Resumes background migration for all remaining, in-progress, or pending accounts (optionally filtered by domain)."""
    global migration_paused
    migration_paused = False
    resume_all()

    token = _extract_token(request)
    current_app_user = db.get_app_user_by_token(token) if token else None
    is_admin = bool(current_app_user and current_app_user.get("role") == "ADMIN")
    filter_user = None if is_admin else (current_app_user["email"].strip().lower() if current_app_user else None)
    filter_accounts = None

    if filter_user:
        user_list = db.get_all_users_list(filter_user=filter_user)
        filter_accounts = {u["source_user"].strip().lower() for u in user_list}

    if req and req.domain and req.domain.strip().upper() != "ALL":
        target_domain = req.domain.strip().lower()
        all_users = db.get_all_users_list(filter_user=filter_user)
        domain_accounts = {
            u["source_user"].strip().lower()
            for u in all_users
            if u.get("source_user", "").strip().lower().split("@")[-1] == target_domain
        }
        filter_accounts = domain_accounts if filter_accounts is None else (filter_accounts & domain_accounts)

    if req and req.accounts:
        specified = {a.strip().lower() for a in req.accounts}
        filter_accounts = specified if filter_accounts is None else (filter_accounts & specified)

    query_filter = req.query if req else None
    background_tasks.add_task(
        _background_migrate_all,
        resume_only=True,
        filter_accounts=filter_accounts,
        query=query_filter,
    )
    domain_msg = f" for domain {req.domain}" if req and req.domain and req.domain.strip().upper() != "ALL" else ""
    return {
        "status": "RESUMED",
        "domain": req.domain if req else None,
        "message": f"Migration resumed for remaining accounts{domain_msg}.",
        "query": query_filter,
    }


@app.post("/api/migrate/delta")
def delta_migration(
    background_tasks: BackgroundTasks,
    request: Request,
    req: Optional[StartMigrationRequest] = Body(None),
):
    """
    Triggers incremental catch-up delta migration.
    Scans for new / missed items since initial sync, optionally filtering by source domain and query.
    Previously migrated items are instantly skipped using database deduplication.
    """
    token = _extract_token(request)
    current_app_user = db.get_app_user_by_token(token) if token else None
    is_admin = bool(current_app_user and current_app_user.get("role") == "ADMIN")
    filter_user = None if is_admin else (current_app_user["email"].strip().lower() if current_app_user else None)
    filter_accounts = None

    if filter_user:
        user_list = db.get_all_users_list(filter_user=filter_user)
        filter_accounts = {u["source_user"].strip().lower() for u in user_list}

    if req and req.domain and req.domain.strip().upper() != "ALL":
        target_domain = req.domain.strip().lower()
        all_users = db.get_all_users_list(filter_user=filter_user)
        domain_accounts = {
            u["source_user"].strip().lower()
            for u in all_users
            if u.get("source_user", "").strip().lower().split("@")[-1] == target_domain
        }
        filter_accounts = domain_accounts if filter_accounts is None else (filter_accounts & domain_accounts)

    if req and req.accounts:
        specified = {a.strip().lower() for a in req.accounts}
        filter_accounts = specified if filter_accounts is None else (filter_accounts & specified)

    query_filter = req.query if req else None
    background_tasks.add_task(
        _background_migrate_all,
        resume_only=False,
        filter_accounts=filter_accounts,
        query=query_filter,
    )
    domain_msg = f" for domain {req.domain}" if req and req.domain and req.domain.strip().upper() != "ALL" else ""
    return {
        "status": "DELTA_STARTED",
        "domain": req.domain if req else None,
        "message": f"Incremental delta catch-up started{domain_msg}. Newly received or missed items will be migrated; duplicates are skipped.",
        "query": query_filter,
    }


@app.post("/api/migrate/pause")
def pause_migration(request: Request):
    """Cancels pending queued migration jobs and signals all workers to pause immediately."""
    global migration_paused, supervisor_running
    migration_paused = True
    supervisor_running = False
    pause_all()

    token = _extract_token(request)
    current_app_user = db.get_app_user_by_token(token) if token else None
    is_admin = bool(current_app_user and current_app_user.get("role") == "ADMIN")
    filter_accounts = None
    if not is_admin and current_app_user:
        user_list = db.get_all_users_list(filter_user=current_app_user["email"].strip().lower())
        filter_accounts = {u["source_user"].strip().lower() for u in user_list}

    # 1. Stop all running IMAP sync jobs
    try:
        from migrators.imapsync_migrator import stop_all_imapsync_jobs
        stop_all_imapsync_jobs(db)
    except Exception as e:
        logger.warning(f"Error stopping imapsync jobs: {e}")

    # 2. Cancel and mark active workers as PAUSED
    cancelled = 0
    for u, fut in list(active_futures.items()):
        if filter_accounts is not None and u.lower() not in filter_accounts:
            continue
        pause_user(u)
        fut.cancel()
        cancelled += 1
        db.update_user_status(u, overall_status="PAUSED")
        try:
            del active_futures[u]
        except Exception:
            pass

    # 3. Mark any remaining IN_PROGRESS accounts in database as PAUSED
    try:
        users = db.get_all_users_list(filter_user=current_app_user["email"].strip().lower() if not is_admin and current_app_user else None)
        for u in users:
            if (u.get("overall_status") or "").upper() in ("IN_PROGRESS", "RUNNING"):
                src = u.get("source_user")
                if src:
                    db.update_user_status(src, overall_status="PAUSED")
    except Exception as e:
        logger.warning(f"Error marking in-progress accounts as paused: {e}")

    db.invalidate_stats_cache()
    logger.info(f"⏸️ Migration paused by operator ({cancelled} active worker(s) stopped and marked PAUSED).")
    return {"status": "PAUSED", "cancelled_pending": cancelled}


@app.get("/api/logs/recent")
def get_recent_logs_endpoint(request: Request, limit: int = 40):
    """Returns recent live execution log lines filtered for operator."""
    from core.logger import get_recent_logs
    all_logs = get_recent_logs(limit=limit)
    token = _extract_token(request)
    current_app_user = db.get_app_user_by_token(token) if token else None
    is_admin = bool(current_app_user and current_app_user.get("role") == "ADMIN")
    if is_admin:
        return {"logs": all_logs}

    filter_user = current_app_user["email"].strip().lower() if current_app_user else None
    users = db.get_all_users_list(filter_user=filter_user) if filter_user else []
    user_accounts_set = {u["source_user"].lower() for u in users}
    user_filter_keywords = [k for k in ([filter_user] + list(user_accounts_set)) if k]
    recent_logs = [
        l for l in all_logs
        if user_filter_keywords and any(kw in (l.get("message") or "").lower() for kw in user_filter_keywords)
    ]
    if not recent_logs and filter_user:
        recent_logs = [{
            "timestamp": datetime.now().strftime("%H:%M:%S"),
            "level": "INFO",
            "message": f"Welcome {filter_user}. Showing live progress for your accounts.",
        }]
    return {"logs": recent_logs}


@app.post("/api/migrate/user")
def migrate_single_user(req: MigrateUserRequest, background_tasks: BackgroundTasks, request: Request):
    """Triggers migration for a specific user (respecting mapping.csv settings)."""
    from cli import migrate_single_user_job

    token = _extract_token(request)
    current_app_user = db.get_app_user_by_token(token) if token else None
    operator_email = current_app_user["email"].strip().lower() if current_app_user else None

    src_email = req.source_email.strip().lower()

    # Look up user config from mapping.csv if present
    csv_cfg = None
    if os.path.exists(config.mapping_file):
        try:
            from cli import parse_mapping_csv
            for row in parse_mapping_csv(config.mapping_file):
                if row["source_user"].lower() == src_email:
                    csv_cfg = row
                    break
        except Exception as e:
            logger.warning(f"Could not parse mapping.csv for user settings: {e}")

    status_info = db.get_user_status(src_email)
    target_email = req.target_email
    if not target_email:
        if status_info and status_info.get("target_user"):
            target_email = status_info.get("target_user")
        elif csv_cfg and csv_cfg.get("target_user"):
            target_email = csv_cfg.get("target_user")
        else:
            tgt_domain = config.dest_admin_email.split("@")[1] if "@" in config.dest_admin_email else "dest.com"
            target_email = f"{src_email.split('@')[0]}@{tgt_domain}"

    def get_service_setting(req_val, csv_key, db_key, default_if_unspecified=True):
        if req_val is not None:
            return bool(req_val)
        if csv_cfg is not None and csv_key in csv_cfg:
            return bool(csv_cfg[csv_key])
        if status_info and status_info.get(db_key) == "SKIPPED":
            return False
        return default_if_unspecified

    migrate_mail = get_service_setting(req.migrate_mail, "migrate_mail", "mail_status", default_if_unspecified=False)
    migrate_drive = get_service_setting(req.migrate_drive, "migrate_drive", "drive_status", default_if_unspecified=True)
    migrate_contacts = get_service_setting(req.migrate_contacts, "migrate_contacts", "contacts_status", default_if_unspecified=True)
    migrate_calendar = get_service_setting(req.migrate_calendar, "migrate_calendar", "calendar_status", default_if_unspecified=True)
    migrate_chat = get_service_setting(req.migrate_chat, "migrate_chat", "chat_status", default_if_unspecified=False)

    job = {
        "source_user": src_email,
        "target_user": target_email.strip().lower(),
        "migrate_mail": migrate_mail,
        "migrate_drive": migrate_drive,
        "migrate_contacts": migrate_contacts,
        "migrate_calendar": migrate_calendar,
        "migrate_chat": migrate_chat,
        "query": req.query,
    }

    # Register/update user status so UI reflects skipped/pending services accurately
    mail_st = "PENDING" if migrate_mail else "SKIPPED"
    drive_st = "PENDING" if migrate_drive else "SKIPPED"
    contacts_st = "PENDING" if migrate_contacts else "SKIPPED"
    cal_st = "PENDING" if migrate_calendar else "SKIPPED"
    chat_st = "PENDING" if migrate_chat else "SKIPPED"

    db.register_user(
        src_email,
        job["target_user"],
        mail_status=mail_st,
        drive_status=drive_st,
        contacts_status=contacts_st,
        calendar_status=cal_st,
        chat_status=chat_st,
        created_by=operator_email,
    )
    db.update_user_status(
        src_email,
        overall_status="IN_PROGRESS",
        mail_status=mail_st,
        drive_status=drive_st,
        contacts_status=contacts_st,
        calendar_status=cal_st,
        chat_status=chat_st,
    )

    auth = GoogleAuthManager(config.source_service_account_path, config.dest_service_account_path)
    fut = executor.submit(migrate_single_user_job, job, config, auth, db)
    active_futures[src_email] = fut

    def make_done_callback(u):
        def _done(f):
            if u in active_futures and active_futures[u] == f:
                try:
                    del active_futures[u]
                except Exception:
                    pass
        return _done

    fut.add_done_callback(make_done_callback(src_email))
    return {"status": "QUEUED", "job": job}


@app.post("/api/retry")
def trigger_retry(background_tasks: BackgroundTasks, request: Request):
    """Resets failed records and restarts migration."""
    token = _extract_token(request)
    current_app_user = db.get_app_user_by_token(token) if token else None
    is_admin = bool(current_app_user and current_app_user.get("role") == "ADMIN")
    filter_user = None if is_admin else (current_app_user["email"].strip().lower() if current_app_user else None)

    e, f, c, cal, ch = db.clear_failed_status_for_retry(filter_user=filter_user)

    filter_accounts = None
    if not is_admin and current_app_user:
        user_list = db.get_all_users_list(filter_user=current_app_user["email"].strip().lower())
        filter_accounts = {u["source_user"].strip().lower() for u in user_list}

    background_tasks.add_task(_background_migrate_all, resume_only=True, filter_accounts=filter_accounts)
    return {
        "status": "RETRY_TRIGGERED",
        "cleared_items": {"emails": e, "drive_files": f, "contacts": c, "calendar_events": cal, "chat_messages": ch},
    }


# ------------------------------------------------------------------------------
# IMAP & Third-Party Migration Endpoints (imapsync)
# ------------------------------------------------------------------------------
@app.get("/api/imap/presets")
def get_imap_presets():
    """Returns popular email provider presets with default host, port, and security notes."""
    imapsync_path = find_imapsync_binary()
    return {
        "presets": list(IMAP_PROVIDER_PRESETS.values()),
        "imapsync_installed": bool(imapsync_path),
        "imapsync_path": imapsync_path,
    }


@app.post("/api/imap/test")
def test_imap_endpoint(req: ImapTestRequest):
    """Tests connection and credentials against an IMAP server."""
    logger.info(f"[IMAP Test] Testing {req.user} against {req.host}:{req.port} (ssl={req.ssl}, mech={req.auth_mech})")
    ok, msg = test_imap_connection(
        host=req.host,
        port=req.port or 993,
        use_ssl=bool(req.ssl if req.ssl is not None else True),
        username=req.user,
        password=req.password or "",
        auth_mech=req.auth_mech or "LOGIN",
    )
    logger.info(f"[IMAP Test Result] Host: {req.host}, Success={ok}, Msg={msg}")
    return {"success": ok, "message": msg}


@app.post("/api/imap/start")
def start_imap_job(
    background_tasks: BackgroundTasks,
    request: Request,
    req: ImapSyncRequest,
):
    """Creates and starts an IMAP sync migration job using imapsync."""
    token = _extract_token(request)
    current_app_user = db.get_app_user_by_token(token) if token else None
    created_by = current_app_user["email"] if current_app_user else "admin"

    job_id = db.create_imap_job(
        source_host=req.source_host.strip(),
        source_port=req.source_port or 993,
        source_ssl=bool(req.source_ssl if req.source_ssl is not None else True),
        source_user=req.source_user.strip(),
        target_host=req.target_host.strip(),
        target_port=req.target_port or 993,
        target_ssl=bool(req.target_ssl if req.target_ssl is not None else True),
        target_user=req.target_user.strip(),
        dry_run=bool(req.dry_run),
        subfolder_dest=req.subfolder_dest or "",
        exclude_folders=req.exclude_folders or "",
        created_by=created_by,
    )

    def _worker():
        run_imapsync_job(
            job_id=job_id,
            source_host=req.source_host.strip(),
            source_port=req.source_port or 993,
            source_ssl=bool(req.source_ssl if req.source_ssl is not None else True),
            source_user=req.source_user.strip(),
            source_pass=req.source_pass or "",
            target_host=req.target_host.strip(),
            target_port=req.target_port or 993,
            target_ssl=bool(req.target_ssl if req.target_ssl is not None else True),
            target_user=req.target_user.strip(),
            target_pass=req.target_pass or "",
            target_auth_mech=req.target_auth_mech or "LOGIN",
            source_auth_mech=req.source_auth_mech or "LOGIN",
            db=db,
            dry_run=bool(req.dry_run),
            subfolder_dest=req.subfolder_dest or "",
            exclude_folders=req.exclude_folders or "",
        )

    background_tasks.add_task(_worker)

    return {
        "status": "QUEUED",
        "job_id": job_id,
        "message": f"IMAP sync job #{job_id} queued: {req.source_user} -> {req.target_user}",
    }


@app.post("/api/imap/batch")
async def start_batch_imap_sync(
    background_tasks: BackgroundTasks,
    request: Request,
    file: UploadFile = File(...),
    default_source_host: str = Body(""),
    default_source_port: int = Body(993),
    default_source_ssl: bool = Body(True),
    default_target_host: str = Body(""),
    default_target_port: int = Body(993),
    default_target_ssl: bool = Body(True),
    default_target_auth_mech: str = Body("LOGIN"),
    dry_run: bool = Body(False),
):
    """
    Accepts a CSV file with columns:
    source_user, source_pass, target_user, [target_pass], [source_host], [target_host]
    and queues multiple imapsync jobs.
    """
    token = _extract_token(request)
    current_app_user = db.get_app_user_by_token(token) if token else None
    created_by = current_app_user["email"] if current_app_user else "admin"

    content = await file.read()
    text = content.decode("utf-8-sig", errors="replace")
    import csv, io
    reader = csv.DictReader(io.StringIO(text))

    created_job_ids = []
    for row in reader:
        s_user = row.get("source_user", "").strip()
        s_pass = row.get("source_pass", "").strip()
        t_user = row.get("target_user", "").strip()
        t_pass = row.get("target_pass", "").strip()
        if not s_user or not t_user:
            continue

        s_host = row.get("source_host", "").strip() or default_source_host.strip()
        s_port = int(row.get("source_port", 0) or default_source_port or 993)
        s_ssl = row.get("source_ssl", "").lower() in ("true", "1", "yes") if "source_ssl" in row else default_source_ssl

        t_host = row.get("target_host", "").strip() or default_target_host.strip()
        t_port = int(row.get("target_port", 0) or default_target_port or 993)
        t_ssl = row.get("target_ssl", "").lower() in ("true", "1", "yes") if "target_ssl" in row else default_target_ssl

        # Force XOAUTH2 if target is gmail/google workspace
        t_auth_mech = row.get("target_auth_mech", "").strip().upper() or default_target_auth_mech.upper()
        if "gmail.com" in t_host.lower() or "googlemail.com" in t_host.lower() or not t_pass or t_auth_mech == "XOAUTH2":
            t_auth_mech = "XOAUTH2"

        if not s_host or not t_host:
            continue

        j_id = db.create_imap_job(
            source_host=s_host,
            source_port=s_port,
            source_ssl=s_ssl,
            source_user=s_user,
            target_host=t_host,
            target_port=t_port,
            target_ssl=t_ssl,
            target_user=t_user,
            dry_run=dry_run,
            created_by=created_by,
        )
        created_job_ids.append((j_id, s_host, s_port, s_ssl, s_user, s_pass, t_host, t_port, t_ssl, t_user, t_pass, t_auth_mech))

    # Queue jobs into executor
    def _run_batch():
        for item in created_job_ids:
            j_id, s_h, s_p, s_ssl, s_u, s_pass, t_h, t_p, t_ssl, t_u, t_pass, t_mech = item
            run_imapsync_job(
                job_id=j_id,
                source_host=s_h,
                source_port=s_p,
                source_ssl=s_ssl,
                source_user=s_u,
                source_pass=s_pass,
                target_host=t_h,
                target_port=t_p,
                target_ssl=t_ssl,
                target_user=t_u,
                target_pass=t_pass,
                target_auth_mech=t_mech,
                db=db,
                dry_run=dry_run,
            )

    background_tasks.add_task(_run_batch)

    return {
        "status": "BATCH_QUEUED",
        "total_queued": len(created_job_ids),
        "job_ids": [x[0] for x in created_job_ids],
    }


@app.get("/api/imap/jobs")
def list_imap_jobs(request: Request, limit: int = 50):
    """Lists IMAP sync jobs with live status and progress."""
    token = _extract_token(request)
    current_app_user = db.get_app_user_by_token(token) if token else None
    is_admin = bool(current_app_user and current_app_user.get("role") == "ADMIN")
    filter_user = None if is_admin else (current_app_user["email"].strip().lower() if current_app_user else None)

    jobs = db.get_imap_jobs(filter_user=filter_user, limit=limit)
    for j in jobs:
        j["is_running"] = is_job_running(j["id"])
    return {"jobs": jobs}


@app.get("/api/imap/jobs/{job_id}/log")
def get_imap_job_log(job_id: int):
    """Returns the log file text for an IMAP sync job."""
    job = db.get_imap_job_by_id(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    log_file = job.get("log_file")
    if log_file and os.path.exists(log_file):
        try:
            with open(log_file, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
                return {"log": "".join(lines[-500:]), "total_lines": len(lines)}
        except Exception as e:
            return {"log": f"Error reading log file: {e}"}

    return {"log": job.get("last_output") or "No log output recorded yet."}


@app.post("/api/imap/jobs/{job_id}/stop")
def stop_imap_job_endpoint(job_id: int):
    """Cancels and terminates a running IMAP sync job."""
    stopped = stop_imapsync_job(job_id, db=db)
    return {"job_id": job_id, "stopped": stopped}


@app.delete("/api/imap/jobs/{job_id}")
def delete_imap_job_endpoint(job_id: int):
    """Deletes an IMAP sync job record."""
    stop_imapsync_job(job_id, db=db)
    db.delete_imap_job(job_id)
    return {"job_id": job_id, "deleted": True}


@app.get("/api/report")
def export_report():
    """Generates and returns the latest migration report."""
    md_file = generate_migration_report(db, config.report_directory)
    if md_file.exists():
        return FileResponse(md_file, media_type="text/markdown", filename=md_file.name)
    raise HTTPException(status_code=404, detail="Report generation failed")


# ------------------------------------------------------------------------------
# Google Chat Import Mode APIs (https://www.googleapis.com/auth/chat.import)
# ------------------------------------------------------------------------------
@app.get("/api/chat/spaces")
def list_chat_import_spaces_endpoint(request: Request, limit: int = 200):
    """Returns tracked Google Chat Import Mode spaces and message counts."""
    token = _extract_token(request)
    current_app_user = db.get_app_user_by_token(token) if token else None
    is_admin = bool(current_app_user and current_app_user.get("role") == "ADMIN")
    filter_user = None if is_admin else (current_app_user["email"].strip().lower() if current_app_user else None)

    spaces = db.list_chat_spaces(filter_user=filter_user, limit=limit)
    return {
        "spaces": spaces,
        "import_scope": CHAT_IMPORT_SCOPE,
        "required_chat_scopes": [
            CHAT_IMPORT_SCOPE,
            "https://www.googleapis.com/auth/chat.spaces.readonly",
            "https://www.googleapis.com/auth/chat.messages.readonly",
            "https://www.googleapis.com/auth/chat.memberships.readonly",
            "https://www.googleapis.com/auth/chat.memberships",
        ],
    }


@app.post("/api/chat/test")
def test_chat_import_dwd_endpoint(req: ChatImportTestRequest):
    """
    Tests Domain-Wide Delegation authorization for https://www.googleapis.com/auth/chat.import
    on the target user (and optionally read scopes on source_email).
    """
    from google.auth.transport.requests import Request as GoogleAuthRequest

    target_email = req.target_email.strip().lower()
    if not target_email or "@" not in target_email:
        raise HTTPException(status_code=400, detail="Valid target_email is required.")

    auth = GoogleAuthManager(config.source_service_account_path, config.dest_service_account_path)
    result: Dict[str, Any] = {
        "target_email": target_email,
        "chat_import_authorized": False,
        "chat_import_message": "",
        "source_read_authorized": None,
        "source_spaces_found": None,
        "source_read_message": "",
    }

    try:
        creds = auth.get_dest_credentials(impersonate_email=target_email, scopes=[CHAT_IMPORT_SCOPE])
        creds.refresh(GoogleAuthRequest())
        result["chat_import_authorized"] = bool(creds.token)
        result["chat_import_message"] = (
            f"✅ DWD token issued successfully for {CHAT_IMPORT_SCOPE} impersonating {target_email}."
        )
    except Exception as e:
        result["chat_import_authorized"] = False
        result["chat_import_message"] = f"❌ Failed DWD authorization for {CHAT_IMPORT_SCOPE}: {e}"

    if req.source_email and req.source_email.strip():
        src_email = req.source_email.strip().lower()
        try:
            src_chat = auth.get_source_chat_service(src_email, include_memberships=False)
            sp_resp = src_chat.spaces().list(pageSize=50).execute()
            spaces = sp_resp.get("spaces", [])
            result["source_read_authorized"] = True
            result["source_spaces_found"] = len(spaces)
            result["source_read_message"] = (
                f"✅ Source Google Chat read access verified ({len(spaces)} space(s) visible to {src_email})."
            )
        except Exception as e:
            result["source_read_authorized"] = False
            result["source_read_message"] = f"❌ Failed source Chat read check: {e}"

    if not result["chat_import_authorized"]:
        raise HTTPException(status_code=400, detail=result["chat_import_message"])

    return result


@app.post("/api/chat/migrate-user")
def migrate_user_chat_endpoint(
    req: ChatMigrateUserRequest,
    background_tasks: BackgroundTasks,
    request: Request,
):
    """Launches Google Workspace -> Google Workspace Chat Spaces & Messages migration for a user pair."""
    token = _extract_token(request)
    current_app_user = db.get_app_user_by_token(token) if token else None
    operator_email = current_app_user["email"].strip().lower() if current_app_user else None

    src_email = req.source_email.strip().lower()
    if not src_email or "@" not in src_email:
        raise HTTPException(status_code=400, detail="Valid source_email is required.")

    tgt_email = (req.target_email or "").strip().lower()
    if not tgt_email:
        st = db.get_user_status(src_email)
        if st and st.get("target_user"):
            tgt_email = st["target_user"].strip().lower()
        else:
            dest_dom = config.domains.dest_domain or (
                config.dest_admin_email.split("@")[1] if "@" in config.dest_admin_email else ""
            )
            if not dest_dom:
                raise HTTPException(status_code=400, detail="target_email is required.")
            tgt_email = f"{src_email.split('@')[0]}@{dest_dom}"

    db.register_user(src_email, tgt_email, chat_status="IN_PROGRESS", created_by=operator_email)

    def _run_chat_job():
        try:
            auth = GoogleAuthManager(config.source_service_account_path, config.dest_service_account_path)
            migrator = ChatMigrator(src_email, tgt_email, auth, db, config)
            migrator.run()
        except Exception as exc:
            logger.error(f"[{src_email}] Standalone Chat migration failed: {exc}")
            db.update_user_status(src_email, chat_status="FAILED", error=str(exc))

    background_tasks.add_task(_run_chat_job)
    return {
        "status": "STARTED",
        "source_email": src_email,
        "target_email": tgt_email,
        "scope": CHAT_IMPORT_SCOPE,
    }


@app.post("/api/chat/import-json")
def import_chat_json_endpoint(
    request: Request,
    payload: Dict[str, Any] = Body(...),
):
    """
    Injects historical Google Chat Spaces, Memberships, and Messages directly from JSON
    using https://www.googleapis.com/auth/chat.import (Import Mode).
    """
    token = _extract_token(request)
    current_app_user = db.get_app_user_by_token(token) if token else None
    operator_email = current_app_user["email"].strip().lower() if current_app_user else "json_import"

    actor_email = (payload.get("actor_email") or "").strip().lower()
    if not actor_email or "@" not in actor_email:
        raise HTTPException(status_code=400, detail="actor_email (destination Workspace user) is required.")

    auth = GoogleAuthManager(config.source_service_account_path, config.dest_service_account_path)
    migrator = ChatMigrator(
        source_user=operator_email,
        target_user=actor_email,
        auth_manager=auth,
        db=db,
        config=config,
    )
    try:
        res = migrator.import_from_json_payload(payload)
        return res
    except Exception as e:
        logger.error(f"Chat JSON import failed for actor {actor_email}: {e}", exc_info=True)
        raise HTTPException(status_code=400, detail=f"Chat import failed: {e}")


@app.post("/api/chat/import-json-file")
async def import_chat_json_file_endpoint(
    request: Request,
    file: UploadFile = File(...),
    actor_email: str = Query(..., description="Destination Google Workspace user email"),
    complete_import: bool = Query(True),
):
    """Uploads a JSON file of historical Chat Spaces/Messages and injects via chat.import."""
    content = await file.read()
    try:
        payload = json.loads(content.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Uploaded file is not valid UTF-8 JSON.")

    if isinstance(payload, list):
        # Allow bare array of spaces or messages
        if payload and ("messages" in payload[0] or "display_name" in payload[0]):
            payload = {"spaces": payload}
        else:
            payload = {"messages": payload, "display_name": Path(file.filename or "Imported Chat").stem}

    payload["actor_email"] = actor_email.strip().lower()
    if "complete_import" not in payload:
        payload["complete_import"] = complete_import

    return import_chat_json_endpoint(request=request, payload=payload)


@app.post("/api/chat/spaces/{space_row_id}/complete")
def complete_chat_space_import_endpoint(
    space_row_id: int,
    payload: Optional[Dict[str, Any]] = Body(None),
):
    """Finalizes an open Import Mode Space by calling spaces.completeImport."""
    sp = db.get_chat_space_by_id(space_row_id)
    if not sp:
        raise HTTPException(status_code=404, detail="Chat space record not found.")

    target_sp_name = sp.get("target_space_name")
    if not target_sp_name:
        raise HTTPException(status_code=400, detail="Target space resource name missing.")

    actor = ((payload or {}).get("actor_email") or sp.get("target_user") or config.dest_admin_email or "").strip().lower()
    if not actor:
        raise HTTPException(status_code=400, detail="actor_email is required to completeImport.")

    members = (payload or {}).get("members") or []
    auth = GoogleAuthManager(config.source_service_account_path, config.dest_service_account_path)
    migrator = ChatMigrator(sp["source_user"], actor, auth, db, config)
    try:
        return migrator.complete_space_import(
            source_space_id=sp["source_space_id"],
            target_space_name=target_sp_name,
            actor_email=actor,
            active_member_emails=members,
            display_name=sp.get("display_name"),
            space_type=sp.get("space_type") or "SPACE",
            message_count=int(sp.get("message_count") or 0),
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"completeImport failed: {e}")


@app.delete("/api/chat/spaces/{space_row_id}")
def delete_chat_space_endpoint(space_row_id: int):
    """Deletes a Chat space import tracking record from local database."""
    if not db.delete_chat_space_record(space_row_id):
        raise HTTPException(status_code=404, detail="Chat space record not found.")
    return {"deleted": True, "id": space_row_id}
