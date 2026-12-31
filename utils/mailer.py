"""
SMTP Mailer utility for passwordless Magic Link dispatch and notifications.
Built entirely with Python standard library (smtplib, email).
"""

from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import os
from pathlib import Path
import smtplib
from typing import Any, Dict, List, Optional


def get_smtp_config() -> Dict[str, Any]:
    """Retrieves current SMTP configuration from environment."""
    host = os.getenv("SMTP_HOST", "").strip()
    port = int(os.getenv("SMTP_PORT", "587"))
    user = os.getenv("SMTP_USER", "").strip()
    from_email = os.getenv("SMTP_FROM", "").strip() or user
    tls = os.getenv("SMTP_TLS", "true").lower() in ("true", "1", "yes")
    password = os.getenv("SMTP_PASSWORD", "").strip()
    has_valid_password = bool(password and password != "sample_pass")
    is_configured = bool(host and user and has_valid_password)

    return {
        "host": host,
        "smtp_host": host,
        "port": port,
        "smtp_port": port,
        "user": user,
        "smtp_user": user,
        "from_email": from_email,
        "smtp_from": from_email,
        "tls": tls,
        "smtp_tls": tls,
        "is_configured": is_configured,
        "configured": is_configured,
        "has_password": has_valid_password,
    }


def save_smtp_config(
    host: str,
    port: int,
    user: str,
    password: Optional[str],
    from_email: str,
    tls: bool = True,
) -> Dict[str, Any]:
    """Updates SMTP settings in memory and writes them to .env."""
    env_path = Path(".env")
    lines = []
    if env_path.exists():
        with open(env_path, "r", encoding="utf-8") as f:
            lines = f.readlines()

    updates = {
        "SMTP_HOST": host.strip(),
        "SMTP_PORT": str(port),
        "SMTP_USER": user.strip(),
        "SMTP_FROM": from_email.strip() or user.strip(),
        "SMTP_TLS": "true" if tls else "false",
    }
    if password is not None and password.strip():
        updates["SMTP_PASSWORD"] = password.strip()

    # Apply to os.environ immediately
    for k, v in updates.items():
        os.environ[k] = v

    # Write back to .env preserving existing structure
    found_keys = set()
    new_lines = []
    for line in lines:
        stripped = line.strip()
        matched = False
        for k, v in updates.items():
            if stripped.startswith(f"{k}="):
                new_lines.append(f"{k}={v}\n")
                found_keys.add(k)
                matched = True
                break
        if not matched:
            new_lines.append(line)

    for k, v in updates.items():
        if k not in found_keys:
            new_lines.append(f"{k}={v}\n")

    with open(env_path, "w", encoding="utf-8") as f:
        f.writelines(new_lines)

    return get_smtp_config()


def send_magic_link_email(
    to_email: str,
    user_name: str,
    magic_link: str,
    token: Optional[str] = None,
    override_cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Sends a rich HTML magic sign-in link via SMTP.
    Falls back gracefully if SMTP is not yet configured.
    Supports runtime override_cfg for instant testing from the UI form.
    """
    cfg = get_smtp_config()
    smtp_pass = os.getenv("SMTP_PASSWORD", "").strip()

    if override_cfg:
        if override_cfg.get("host"):
            cfg["host"] = str(override_cfg["host"]).strip()
        if override_cfg.get("port"):
            try:
                cfg["port"] = int(override_cfg["port"])
            except (ValueError, TypeError):
                pass
        if override_cfg.get("user"):
            cfg["user"] = str(override_cfg["user"]).strip()
        if override_cfg.get("from_email"):
            cfg["from_email"] = str(override_cfg["from_email"]).strip()
        if "tls" in override_cfg and override_cfg["tls"] is not None:
            cfg["tls"] = bool(override_cfg["tls"])
        if override_cfg.get("password"):
            smtp_pass = str(override_cfg["password"]).strip()

    if not cfg["host"] or not cfg["user"]:
        return {
            "sent": False,
            "reason": "SMTP is not configured yet. Please enter SMTP Host and Username in Admin Settings.",
            "magic_link": magic_link,
            "token": token,
        }
    if not smtp_pass or smtp_pass == "sample_pass":
        return {
            "sent": False,
            "reason": "SMTP password has not been configured (placeholder 'sample_pass' detected). Please enter your valid SMTP or Zoho App Password in Admin Settings.",
            "magic_link": magic_link,
            "token": token,
        }

    try:
        from_addr = cfg["from_email"] or cfg["user"]
        msg = MIMEMultipart("alternative")
        msg["Subject"] = "🔐 Your Magic Sign-In Link — Google Workspace Migration Console"
        msg["From"] = f"Workspace Migration <{from_addr}>"
        msg["To"] = to_email

        token_text = f"\nYour Personal Access Token: {token}\n" if token else ""
        text_content = f"""Hello {user_name},

Click the link below to access the Google Workspace Migration Console:
{magic_link}
{token_text}
This single-use link expires in 15 minutes and allows you to sign in securely.
If you did not request this email, you can safely ignore it.
"""
        token_html_block = (
            f"""
    <div style="background: #f1f5f9; padding: 14px; border-radius: 6px; margin-top: 24px; font-size: 12px; color: #475569;">
      <strong>Your Personal Access Token:</strong><br/>
      <code style="font-family: monospace; background: #e2e8f0; padding: 3px 6px; border-radius: 4px; display: inline-block; margin-top: 6px; word-break: break-all; color: #0f172a;">{token}</code>
      <p style="margin: 6px 0 0 0; font-size: 11px; color: #64748b;">You can also paste this token directly into the login prompt.</p>
    </div>"""
            if token
            else ""
        )

        html_content = f"""<!DOCTYPE html>
<html>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 40px 20px;">
  <div style="max-width: 520px; margin: 0 auto; background: #ffffff; border-radius: 8px; border: 1px solid #e2e8f0; padding: 32px; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05);">
    <div style="text-align: center; margin-bottom: 24px;">
      <div style="display: inline-block; font-size: 32px; margin-bottom: 8px;">🔄</div>
      <h2 style="margin: 0; font-size: 20px; font-weight: 700; color: #0f172a;">Google Workspace Migration</h2>
      <p style="margin: 4px 0 0 0; font-size: 13px; color: #64748b;">Enterprise Cross-Tenant Migration Suite</p>
    </div>
    
    <p style="font-size: 14px; color: #334155; line-height: 1.5;">Hello <strong>{user_name}</strong>,</p>
    <p style="font-size: 14px; color: #334155; line-height: 1.5;">
      You requested a sign-in link for your account (<code>{to_email}</code>). Click the button below to sign in securely (link expires in 15 minutes):
    </p>
    
    <div style="text-align: center; margin: 30px 0;">
      <a href="{magic_link}" style="background-color: #2563eb; color: #ffffff; padding: 13px 30px; text-decoration: none; font-size: 14px; font-weight: 600; border-radius: 6px; display: inline-block;">
        Sign In to Migration Console →
      </a>
    </div>
{token_html_block}
    
    <p style="font-size: 11px; color: #94a3b8; margin-top: 24px; text-align: center; line-height: 1.4;">
      This single-use link was sent from your Google Workspace Migration Console server.<br/>
      If you did not request this link, you can safely disregard this message.
    </p>
  </div>
</body>
</html>
"""
        msg.attach(MIMEText(text_content, "plain"))
        msg.attach(MIMEText(html_content, "html"))

        if cfg["port"] == 465:
            server = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=10)
        else:
            server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=10)
            if cfg["tls"]:
                server.starttls()

        if cfg["user"] and smtp_pass:
            server.login(cfg["user"], smtp_pass)

        server.sendmail(from_addr, [to_email], msg.as_string())
        server.quit()
        return {"sent": True, "magic_link": magic_link}
    except smtplib.SMTPAuthenticationError as e:
        err_detail = e.smtp_error.decode(errors="replace") if isinstance(e.smtp_error, bytes) else str(e.smtp_error)
        return {
            "sent": False,
            "reason": f"Authentication failed: Username or password rejected by {cfg['host']} ({e.smtp_code}: {err_detail})",
            "magic_link": magic_link,
            "token": token,
        }
    except smtplib.SMTPConnectError as e:
        return {
            "sent": False,
            "reason": f"Could not establish connection to {cfg['host']}:{cfg['port']} ({e})",
            "magic_link": magic_link,
            "token": token,
        }
    except (smtplib.SMTPServerDisconnected, ConnectionResetError) as e:
        return {
            "sent": False,
            "reason": f"SMTP server disconnected. If using port 587 make sure STARTTLS is enabled, or use port 465 for SSL ({e})",
            "magic_link": magic_link,
            "token": token,
        }
    except Exception as e:
        return {
            "sent": False,
            "reason": str(e),
            "magic_link": magic_link,
            "token": token,
        }


def test_smtp_connection(
    target_email: str,
    override_cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Sends a quick test message to verify SMTP settings."""
    test_link = "http://localhost:8080/?token=test"
    return send_magic_link_email(
        to_email=target_email,
        user_name="Administrator Test",
        magic_link=test_link,
        token="test_token_verification",
        override_cfg=override_cfg,
    )


def send_verification_email(
    to_email: str,
    user_name: str,
    verify_link: str,
    otp_code: str,
) -> Dict[str, Any]:
    """
    Sends email verification with 6-digit code and one-click Authenticator setup link.
    """
    cfg = get_smtp_config()
    smtp_pass = os.getenv("SMTP_PASSWORD", "").strip()

    if not cfg["host"] or not cfg["user"]:
        return {
            "sent": False,
            "reason": "SMTP is not configured yet on this server. Please configure SMTP in Admin Settings.",
            "verify_link": verify_link,
            "otp_code": otp_code,
        }
    if not smtp_pass or smtp_pass == "sample_pass":
        return {
            "sent": False,
            "reason": "SMTP password has not been configured (placeholder 'sample_pass' detected). Please enter your valid SMTP or Zoho App Password in Admin Settings.",
            "verify_link": verify_link,
            "otp_code": otp_code,
        }

    try:
        from_addr = cfg["from_email"] or cfg["user"]
        msg = MIMEMultipart("alternative")
        msg["Subject"] = f"🔐 Verification Code: {otp_code} — Google Workspace Migration"
        msg["From"] = f"Workspace Migration <{from_addr}>"
        msg["To"] = to_email

        text_content = f"""Hello {user_name},

Your email verification code is: {otp_code}

Or click the link below to verify your email and set up Authenticator App login:
{verify_link}

This code will expire in 15 minutes.
"""
        html_content = f"""<!DOCTYPE html>
<html>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 40px 20px;">
  <div style="max-width: 520px; margin: 0 auto; background: #ffffff; border-radius: 8px; border: 1px solid #e2e8f0; padding: 32px; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05);">
    <div style="text-align: center; margin-bottom: 24px;">
      <div style="display: inline-block; font-size: 32px; margin-bottom: 8px;">🔄</div>
      <h2 style="margin: 0; font-size: 20px; font-weight: 700; color: #0f172a;">Google Workspace Migration</h2>
      <p style="margin: 4px 0 0 0; font-size: 13px; color: #64748b;">Account Verification & Authenticator Setup</p>
    </div>
    
    <p style="font-size: 14px; color: #334155; line-height: 1.5;">Hello <strong>{user_name}</strong>,</p>
    <p style="font-size: 14px; color: #334155; line-height: 1.5;">
      Please verify your email address to complete registration and configure your <strong>Authenticator App (2FA)</strong>:
    </p>
    
    <div style="text-align: center; margin: 24px 0; background: #f8fafc; border: 1px dashed #cbd5e1; border-radius: 8px; padding: 18px;">
      <div style="font-size: 12px; font-weight: 600; color: #64748b; text-transform: uppercase; margin-bottom: 6px;">Your 6-Digit Verification Code</div>
      <div style="font-size: 32px; font-weight: 800; letter-spacing: 8px; color: #0f172a; font-family: monospace;">{otp_code}</div>
      <div style="font-size: 11px; color: #94a3b8; margin-top: 6px;">Valid for 15 minutes</div>
    </div>

    <div style="text-align: center; margin: 24px 0;">
      <a href="{verify_link}" style="background-color: #2563eb; color: #ffffff; padding: 13px 30px; text-decoration: none; font-size: 14px; font-weight: 600; border-radius: 6px; display: inline-block;">
        Verify Email & Setup Authenticator →
      </a>
    </div>

    <p style="font-size: 11px; color: #94a3b8; margin-top: 24px; text-align: center; line-height: 1.4;">
      If you did not sign up for the Migration Console, you can safely disregard this message.
    </p>
  </div>
</body>
</html>
"""
        msg.attach(MIMEText(text_content, "plain"))
        msg.attach(MIMEText(html_content, "html"))

        if cfg["port"] == 465:
            server = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=10)
        else:
            server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=10)
            if cfg["tls"]:
                server.starttls()

        if cfg["user"] and smtp_pass:
            server.login(cfg["user"], smtp_pass)

        server.sendmail(from_addr, [to_email], msg.as_string())
        server.quit()
        return {"sent": True, "verify_link": verify_link, "otp_code": otp_code}
    except Exception as e:
        return {"sent": False, "reason": str(e), "verify_link": verify_link, "otp_code": otp_code}


def send_login_otp_email(
    to_email: str,
    user_name: str,
    otp_code: str,
    magic_link: str,
) -> Dict[str, Any]:
    """Sends one-time login OTP code to user's registered email."""
    cfg = get_smtp_config()
    smtp_pass = os.getenv("SMTP_PASSWORD", "").strip()

    if not cfg["host"] or not cfg["user"]:
        return {
            "sent": False,
            "reason": "SMTP is not configured yet on this server. Please configure SMTP in Admin Settings.",
            "otp_code": otp_code,
            "magic_link": magic_link,
        }
    if not smtp_pass or smtp_pass == "sample_pass":
        return {
            "sent": False,
            "reason": "SMTP password has not been configured (placeholder 'sample_pass' detected). Please enter your valid SMTP or Zoho App Password in Admin Settings.",
            "otp_code": otp_code,
            "magic_link": magic_link,
        }

    try:
        from_addr = cfg["from_email"] or cfg["user"]
        msg = MIMEMultipart("alternative")
        msg["Subject"] = f"🔑 Your Sign-In Code: {otp_code} — Workspace Migration"
        msg["From"] = f"Workspace Migration <{from_addr}>"
        msg["To"] = to_email

        text_content = f"""Hello {user_name},

Your one-time sign-in code is: {otp_code}

Or sign in instantly with this magic link:
{magic_link}

This code will expire in 10 minutes.
"""
        html_content = f"""<!DOCTYPE html>
<html>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 40px 20px;">
  <div style="max-width: 520px; margin: 0 auto; background: #ffffff; border-radius: 8px; border: 1px solid #e2e8f0; padding: 32px; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05);">
    <div style="text-align: center; margin-bottom: 24px;">
      <div style="display: inline-block; font-size: 32px; margin-bottom: 8px;">🔐</div>
      <h2 style="margin: 0; font-size: 20px; font-weight: 700; color: #0f172a;">Sign-In Verification</h2>
    </div>
    
    <p style="font-size: 14px; color: #334155; line-height: 1.5;">Hello <strong>{user_name}</strong>,</p>
    <p style="font-size: 14px; color: #334155; line-height: 1.5;">
      Use the one-time code below to access your Google Workspace Migration session:
    </p>
    
    <div style="text-align: center; margin: 24px 0; background: #f8fafc; border: 1px dashed #cbd5e1; border-radius: 8px; padding: 18px;">
      <div style="font-size: 12px; font-weight: 600; color: #64748b; text-transform: uppercase; margin-bottom: 6px;">Your One-Time Passcode (OTP)</div>
      <div style="font-size: 32px; font-weight: 800; letter-spacing: 8px; color: #0f172a; font-family: monospace;">{otp_code}</div>
      <div style="font-size: 11px; color: #94a3b8; margin-top: 6px;">Valid for 10 minutes</div>
    </div>

    <div style="text-align: center; margin: 24px 0;">
      <a href="{magic_link}" style="background-color: #2563eb; color: #ffffff; padding: 13px 30px; text-decoration: none; font-size: 14px; font-weight: 600; border-radius: 6px; display: inline-block;">
        Sign In Instantly (1-Click) →
      </a>
    </div>
  </div>
</body>
</html>
"""
        msg.attach(MIMEText(text_content, "plain"))
        msg.attach(MIMEText(html_content, "html"))

        if cfg["port"] == 465:
            server = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=10)
        else:
            server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=10)
            if cfg["tls"]:
                server.starttls()

        if cfg["user"] and smtp_pass:
            server.login(cfg["user"], smtp_pass)

        server.sendmail(from_addr, [to_email], msg.as_string())
        server.quit()
        return {"sent": True, "otp_code": otp_code, "magic_link": magic_link}
    except Exception as e:
        return {"sent": False, "reason": str(e), "otp_code": otp_code, "magic_link": magic_link}


def _format_size(size_bytes: int) -> str:
    """Formats raw bytes into human-readable string (KB, MB, GB)."""
    try:
        val = float(size_bytes or 0)
    except (ValueError, TypeError):
        return "0 B"
    if val <= 0:
        return "0 B"
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if val < 1024.0:
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} PB"


def send_migration_progress_email(
    to_email: str,
    user_name: str,
    percent: int,
    stats: Dict[str, Any],
    console_url: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Sends a milestone progress notification (10%, 20%, ... 90%) to the registered user.
    """
    cfg = get_smtp_config()
    smtp_pass = os.getenv("SMTP_PASSWORD", "").strip()
    url = (console_url or os.getenv("CONSOLE_URL") or "http://localhost:8080").rstrip("/")

    if not cfg["host"] or not cfg["user"]:
        return {
            "sent": False,
            "reason": "SMTP is not configured on this server.",
            "recipient": to_email,
            "percent": percent,
        }
    if not smtp_pass or smtp_pass == "sample_pass":
        return {
            "sent": False,
            "reason": "SMTP password has placeholder 'sample_pass'.",
            "recipient": to_email,
            "percent": percent,
        }

    total_accts = stats.get("total_accounts", 0)
    completed_accts = stats.get("completed_accounts", 0)
    skipped_accts = stats.get("skipped_accounts", 0)
    in_progress_accts = stats.get("in_progress_accounts", 0)
    migrated_items = stats.get("migrated_items", 0)
    migrated_emails = stats.get("migrated_emails", 0)
    migrated_files = stats.get("migrated_files", 0)
    migrated_contacts = stats.get("migrated_contacts", 0)
    migrated_calendar = stats.get("migrated_calendar", 0)
    migrated_bytes_str = _format_size(stats.get("migrated_bytes", 0))

    try:
        from_addr = cfg["from_email"] or cfg["user"]
        msg = MIMEMultipart("alternative")
        msg["Subject"] = f"⚡ [{percent}% Complete] Google Workspace Migration Progress Update"
        msg["From"] = f"Workspace Migration <{from_addr}>"
        msg["To"] = to_email

        text_content = f"""Hello {user_name},

Your Google Workspace Migration has reached {percent}% completion!

Progress Highlights:
- Overall Progress: {percent}%
- Accounts Completed / Skipped: {completed_accts + skipped_accts} / {total_accts}
- Active Accounts Running: {in_progress_accts}
- Total Items Transferred: {migrated_items:,}
  * Emails: {migrated_emails:,}
  * Drive Files: {migrated_files:,}
  * Contacts: {migrated_contacts:,}
  * Calendar Events: {migrated_calendar:,}
- Total Data Transferred: {migrated_bytes_str}

View live progress and worker logs in your console:
{url}

Best regards,
Google Workspace Migration Team
"""

        html_content = f"""<!DOCTYPE html>
<html>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #0f172a; margin: 0; padding: 40px 16px;">
  <div style="max-width: 600px; margin: 0 auto; background: #1e293b; border-radius: 12px; border: 1px solid #334155; padding: 32px; box-shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.4); color: #f8fafc;">
    
    <div style="text-align: center; margin-bottom: 24px;">
      <div style="display: inline-block; font-size: 36px; margin-bottom: 8px;">🔄</div>
      <h2 style="margin: 0; font-size: 22px; font-weight: 700; color: #ffffff;">Workspace Migration Console</h2>
      <p style="margin: 4px 0 0 0; font-size: 13px; color: #94a3b8;">Automated Migration Progress Notification</p>
    </div>

    <div style="background: linear-gradient(135deg, #1e3a8a, #0284c7); border-radius: 10px; padding: 20px; text-align: center; margin-bottom: 24px;">
      <div style="font-size: 12px; text-transform: uppercase; letter-spacing: 1.5px; color: #bae6fd; font-weight: 600;">Current Milestone</div>
      <div style="font-size: 44px; font-weight: 800; color: #ffffff; margin: 6px 0;">{percent}%</div>
      <div style="font-size: 13px; color: #e0f2fe;">{completed_accts + skipped_accts} of {total_accts} account(s) processed</div>
      
      <!-- Progress Bar -->
      <div style="background: rgba(255, 255, 255, 0.2); border-radius: 9999px; height: 10px; margin-top: 14px; overflow: hidden;">
        <div style="background: #38bdf8; height: 100%; width: {percent}%; border-radius: 9999px;"></div>
      </div>
    </div>

    <p style="font-size: 14px; color: #cbd5e1; line-height: 1.5;">Hello <strong>{user_name}</strong>,</p>
    <p style="font-size: 14px; color: #94a3b8; line-height: 1.5;">
      Your workspace data migration is advancing smoothly. Here is a summary of data transferred so far:
    </p>

    <!-- Stats Grid -->
    <table style="width: 100%; border-collapse: separate; border-spacing: 8px; margin: 20px 0;">
      <tr>
        <td style="background: #0f172a; padding: 14px; border-radius: 8px; border: 1px solid #334155; width: 50%;">
          <div style="font-size: 11px; color: #94a3b8; text-transform: uppercase; font-weight: 600;">📧 Migrated Emails</div>
          <div style="font-size: 20px; font-weight: 700; color: #38bdf8; margin-top: 4px;">{migrated_emails:,}</div>
        </td>
        <td style="background: #0f172a; padding: 14px; border-radius: 8px; border: 1px solid #334155; width: 50%;">
          <div style="font-size: 11px; color: #94a3b8; text-transform: uppercase; font-weight: 600;">📁 Drive Files</div>
          <div style="font-size: 20px; font-weight: 700; color: #34d399; margin-top: 4px;">{migrated_files:,}</div>
        </td>
      </tr>
      <tr>
        <td style="background: #0f172a; padding: 14px; border-radius: 8px; border: 1px solid #334155;">
          <div style="font-size: 11px; color: #94a3b8; text-transform: uppercase; font-weight: 600;">👥 Contacts</div>
          <div style="font-size: 20px; font-weight: 700; color: #fbbf24; margin-top: 4px;">{migrated_contacts:,}</div>
        </td>
        <td style="background: #0f172a; padding: 14px; border-radius: 8px; border: 1px solid #334155;">
          <div style="font-size: 11px; color: #94a3b8; text-transform: uppercase; font-weight: 600;">📅 Calendar Events</div>
          <div style="font-size: 20px; font-weight: 700; color: #c084fc; margin-top: 4px;">{migrated_calendar:,}</div>
        </td>
      </tr>
      <tr>
        <td colspan="2" style="background: #0f172a; padding: 14px; border-radius: 8px; border: 1px solid #334155;">
          <div style="font-size: 11px; color: #94a3b8; text-transform: uppercase; font-weight: 600;">💾 Total Data Transferred</div>
          <div style="font-size: 20px; font-weight: 700; color: #ffffff; margin-top: 4px;">{migrated_bytes_str} <span style="font-size: 13px; font-weight: 400; color: #94a3b8;">across {migrated_items:,} total items</span></div>
        </td>
      </tr>
    </table>

    <div style="text-align: center; margin: 30px 0 10px 0;">
      <a href="{url}" style="background-color: #2563eb; color: #ffffff; padding: 14px 32px; text-decoration: none; font-size: 14px; font-weight: 600; border-radius: 8px; display: inline-block; box-shadow: 0 4px 12px rgba(37, 99, 235, 0.4);">
        View Live Migration Console →
      </a>
    </div>

    <div style="margin-top: 30px; padding-top: 18px; border-top: 1px solid #334155; font-size: 11px; color: #64748b; text-align: center; line-height: 1.5;">
      You are receiving this automated update because you initiated migration tasks on the Google Workspace Migration Console.<br/>
      Next notification will arrive upon completing the next 10% milestone.
    </div>
  </div>
</body>
</html>
"""
        msg.attach(MIMEText(text_content, "plain"))
        msg.attach(MIMEText(html_content, "html"))

        if cfg["port"] == 465:
            server = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=10)
        else:
            server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=10)
            if cfg["tls"]:
                server.starttls()

        if cfg["user"] and smtp_pass:
            server.login(cfg["user"], smtp_pass)

        server.sendmail(from_addr, [to_email], msg.as_string())
        server.quit()
        return {"sent": True, "percent": percent, "recipient": to_email}
    except Exception as e:
        return {"sent": False, "reason": str(e), "percent": percent, "recipient": to_email}


def send_migration_completion_email(
    to_email: str,
    user_name: str,
    stats: Dict[str, Any],
    account_details: Optional[List[Dict[str, Any]]] = None,
    console_url: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Sends the 100% completion executive summary email with full account status and transfer details.
    """
    cfg = get_smtp_config()
    smtp_pass = os.getenv("SMTP_PASSWORD", "").strip()
    url = (console_url or os.getenv("CONSOLE_URL") or "http://localhost:8080").rstrip("/")

    if not cfg["host"] or not cfg["user"]:
        return {
            "sent": False,
            "reason": "SMTP is not configured on this server.",
            "recipient": to_email,
        }
    if not smtp_pass or smtp_pass == "sample_pass":
        return {
            "sent": False,
            "reason": "SMTP password has placeholder 'sample_pass'.",
            "recipient": to_email,
        }

    total_accts = stats.get("total_accounts", 0)
    completed_accts = stats.get("completed_accounts", 0)
    skipped_accts = stats.get("skipped_accounts", 0)
    failed_accts = stats.get("failed_accounts", 0)
    migrated_items = stats.get("migrated_items", 0)
    migrated_emails = stats.get("migrated_emails", 0)
    migrated_files = stats.get("migrated_files", 0)
    migrated_contacts = stats.get("migrated_contacts", 0)
    migrated_calendar = stats.get("migrated_calendar", 0)
    migrated_bytes_str = _format_size(stats.get("migrated_bytes", 0))

    try:
        from_addr = cfg["from_email"] or cfg["user"]
        msg = MIMEMultipart("alternative")
        msg["Subject"] = f"🎉 [100% COMPLETE] Google Workspace Migration Finished — Final Summary & Audit"
        msg["From"] = f"Workspace Migration <{from_addr}>"
        msg["To"] = to_email

        # Build account table rows
        acct_rows_html = ""
        acct_rows_text = ""
        display_accts = (account_details or [])[:100]  # Display up to 100 accounts in email body

        for acct in display_accts:
            src = acct.get("source_user", "")
            tgt = acct.get("target_user", "")
            st = acct.get("overall_status", "COMPLETED")
            em = acct.get("migrated_emails", 0)
            dr = acct.get("migrated_drive_files", 0)
            
            badge_color = "#10b981" if st in ("COMPLETED", "SUCCESS") else ("#64748b" if st == "SKIPPED" else "#ef4444")
            acct_rows_html += f"""
            <tr style="border-bottom: 1px solid #334155;">
              <td style="padding: 10px 12px; font-size: 13px; color: #f8fafc; font-family: monospace;">{src}</td>
              <td style="padding: 10px 12px; font-size: 13px; color: #94a3b8; font-family: monospace;">{tgt}</td>
              <td style="padding: 10px 12px; font-size: 12px; text-align: center;">
                <span style="background: {badge_color}; color: #ffffff; padding: 3px 8px; border-radius: 4px; font-weight: 600;">{st}</span>
              </td>
              <td style="padding: 10px 12px; font-size: 12px; color: #cbd5e1; text-align: right;">{em:,} msgs</td>
              <td style="padding: 10px 12px; font-size: 12px; color: #cbd5e1; text-align: right;">{dr:,} files</td>
            </tr>
            """
            acct_rows_text += f"- {src} -> {tgt} | Status: {st} | Emails: {em} | Files: {dr}\n"

        if len(account_details or []) > 100:
            remaining = len(account_details) - 100
            acct_rows_html += f"""
            <tr>
              <td colspan="5" style="padding: 12px; text-align: center; color: #94a3b8; font-size: 12px; font-style: italic;">
                ... and {remaining} more account(s). View full list in the console.
              </td>
            </tr>
            """

        text_content = f"""Hello {user_name},

🎉 All migration tasks have reached 100% completion!

EXECUTIVE SUMMARY:
- Total Accounts Processed: {total_accts}
- Successful: {completed_accts}
- Skipped: {skipped_accts}
- Failed: {failed_accts}
- Total Items Transferred: {migrated_items:,}
  * Emails: {migrated_emails:,}
  * Google Drive Files: {migrated_files:,}
  * Google Contacts: {migrated_contacts:,}
  * Google Calendar Events: {migrated_calendar:,}
- Total Data Transferred: {migrated_bytes_str}

ACCOUNT STATUS SUMMARY:
{acct_rows_text}

Full Audit Logs & Verification:
Access your Migration Console to download complete CSV reports, verify mailbox contents, or execute MX cutover:
{url}

Congratulations on completing your migration!
Google Workspace Migration Team
"""

        html_content = f"""<!DOCTYPE html>
<html>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #0f172a; margin: 0; padding: 40px 16px;">
  <div style="max-width: 680px; margin: 0 auto; background: #1e293b; border-radius: 12px; border: 1px solid #334155; padding: 36px 32px; box-shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.4); color: #f8fafc;">
    
    <div style="text-align: center; margin-bottom: 24px;">
      <div style="display: inline-block; font-size: 44px; margin-bottom: 8px;">🎉</div>
      <h2 style="margin: 0; font-size: 24px; font-weight: 800; color: #ffffff;">Migration Successfully Completed!</h2>
      <p style="margin: 6px 0 0 0; font-size: 13px; color: #94a3b8;">100% Final Executive Summary & Account Audit</p>
    </div>

    <!-- Celebration Banner -->
    <div style="background: linear-gradient(135deg, #065f46, #059669); border-radius: 10px; padding: 22px; text-align: center; margin-bottom: 28px;">
      <div style="font-size: 12px; text-transform: uppercase; letter-spacing: 1.5px; color: #a7f3d0; font-weight: 700;">Final Status</div>
      <div style="font-size: 46px; font-weight: 800; color: #ffffff; margin: 4px 0;">100% COMPLETE</div>
      <div style="font-size: 14px; color: #d1fae5;">{completed_accts + skipped_accts} of {total_accts} Accounts Successfully Processed</div>
    </div>

    <p style="font-size: 14px; color: #cbd5e1; line-height: 1.6;">Hello <strong>{user_name}</strong>,</p>
    <p style="font-size: 14px; color: #94a3b8; line-height: 1.6;">
      All migration workloads for your assigned Google Workspace accounts have concluded. Every email message, Drive file, contact, and calendar event has been processed and audited against target mailboxes.
    </p>

    <!-- Key Metrics Grid -->
    <table style="width: 100%; border-collapse: separate; border-spacing: 8px; margin: 24px 0;">
      <tr>
        <td style="background: #0f172a; padding: 16px; border-radius: 8px; border: 1px solid #334155; width: 50%;">
          <div style="font-size: 11px; color: #94a3b8; text-transform: uppercase; font-weight: 600;">📧 Total Emails Migrated</div>
          <div style="font-size: 24px; font-weight: 800; color: #38bdf8; margin-top: 4px;">{migrated_emails:,}</div>
        </td>
        <td style="background: #0f172a; padding: 16px; border-radius: 8px; border: 1px solid #334155; width: 50%;">
          <div style="font-size: 11px; color: #94a3b8; text-transform: uppercase; font-weight: 600;">📁 Total Drive Files</div>
          <div style="font-size: 24px; font-weight: 800; color: #34d399; margin-top: 4px;">{migrated_files:,}</div>
        </td>
      </tr>
      <tr>
        <td style="background: #0f172a; padding: 16px; border-radius: 8px; border: 1px solid #334155;">
          <div style="font-size: 11px; color: #94a3b8; text-transform: uppercase; font-weight: 600;">👥 Contacts Migrated</div>
          <div style="font-size: 24px; font-weight: 800; color: #fbbf24; margin-top: 4px;">{migrated_contacts:,}</div>
        </td>
        <td style="background: #0f172a; padding: 16px; border-radius: 8px; border: 1px solid #334155;">
          <div style="font-size: 11px; color: #94a3b8; text-transform: uppercase; font-weight: 600;">📅 Calendar Events</div>
          <div style="font-size: 24px; font-weight: 800; color: #c084fc; margin-top: 4px;">{migrated_calendar:,}</div>
        </td>
      </tr>
      <tr>
        <td colspan="2" style="background: #0f172a; padding: 16px; border-radius: 8px; border: 1px solid #334155;">
          <div style="font-size: 11px; color: #94a3b8; text-transform: uppercase; font-weight: 600;">💾 Total Data Transferred</div>
          <div style="font-size: 24px; font-weight: 800; color: #ffffff; margin-top: 4px;">{migrated_bytes_str} <span style="font-size: 13px; font-weight: 400; color: #94a3b8;">({migrated_items:,} total records)</span></div>
        </td>
      </tr>
    </table>

    <!-- Detailed Account Breakdown -->
    <div style="margin-top: 28px;">
      <h3 style="font-size: 16px; font-weight: 700; color: #ffffff; margin-bottom: 12px;">Account Migration Breakdown</h3>
      <div style="overflow-x: auto; border: 1px solid #334155; border-radius: 8px;">
        <table style="width: 100%; border-collapse: collapse; text-align: left; background: #0f172a;">
          <thead>
            <tr style="border-bottom: 2px solid #334155; background: #1e293b;">
              <th style="padding: 10px 12px; font-size: 11px; color: #94a3b8; text-transform: uppercase;">Source Account</th>
              <th style="padding: 10px 12px; font-size: 11px; color: #94a3b8; text-transform: uppercase;">Target Account</th>
              <th style="padding: 10px 12px; font-size: 11px; color: #94a3b8; text-transform: uppercase; text-align: center;">Status</th>
              <th style="padding: 10px 12px; font-size: 11px; color: #94a3b8; text-transform: uppercase; text-align: right;">Emails</th>
              <th style="padding: 10px 12px; font-size: 11px; color: #94a3b8; text-transform: uppercase; text-align: right;">Drive</th>
            </tr>
          </thead>
          <tbody>
            {acct_rows_html}
          </tbody>
        </table>
      </div>
    </div>

    <!-- Actions & Console Link -->
    <div style="text-align: center; margin: 34px 0 14px 0;">
      <a href="{url}" style="background-color: #10b981; color: #ffffff; padding: 14px 36px; text-decoration: none; font-size: 15px; font-weight: 700; border-radius: 8px; display: inline-block; box-shadow: 0 4px 15px rgba(16, 185, 129, 0.4);">
        Open Migration Console & Verify Data →
      </a>
    </div>

    <div style="margin-top: 32px; padding-top: 20px; border-top: 1px solid #334155; font-size: 11px; color: #64748b; text-align: center; line-height: 1.5;">
      Migration managed by Google Workspace Cross-Tenant Enterprise Console.<br/>
      If you need assistance with DNS Cutover, SPF/DKIM verification, or delta sync, visit the Operator Console.
    </div>
  </div>
</body>
</html>
"""
        msg.attach(MIMEText(text_content, "plain"))
        msg.attach(MIMEText(html_content, "html"))

        if cfg["port"] == 465:
            server = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=10)
        else:
            server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=10)
            if cfg["tls"]:
                server.starttls()

        if cfg["user"] and smtp_pass:
            server.login(cfg["user"], smtp_pass)

        server.sendmail(from_addr, [to_email], msg.as_string())
        server.quit()
        return {"sent": True, "percent": 100, "recipient": to_email}
    except Exception as e:
        return {"sent": False, "reason": str(e), "percent": 100, "recipient": to_email}

