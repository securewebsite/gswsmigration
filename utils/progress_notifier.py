"""
Progress Notification Engine for Google Workspace Migration Console.
Monitors migration milestones (every 10%: 10%, 20%, 30%, ..., 100%) and dispatches
automatic email notifications to registered account owners, concluding with a full
100% executive audit and completion report.
"""

from datetime import datetime
import logging
import os
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from core.db import MigrationDB
from utils.mailer import send_migration_progress_email, send_migration_completion_email

logger = logging.getLogger("migration.notifier")

# Minimum interval between progress evaluations in the supervisor loop (seconds)
_LAST_CHECK_TIME: float = 0.0
_CHECK_COOLDOWN_SECONDS: float = 8.0


def get_progress_summary(db: MigrationDB, filter_user: Optional[str] = None) -> Dict[str, Any]:
    """
    Computes accurate migration progress, milestone percentages, item counts,
    and individual account statuses for a given creator/operator or globally.
    """
    conn = db._get_connection()
    fu = filter_user.strip().lower() if filter_user else None

    # Determine if filter_user is an administrator
    is_admin = False
    if fu:
        admin_row = conn.execute(
            "SELECT 1 FROM app_users WHERE LOWER(email) = ? AND role = 'ADMIN'",
            (fu,),
        ).fetchone()
        is_admin = admin_row is not None

    if not fu:
        rows = conn.execute("SELECT * FROM migration_users ORDER BY source_user ASC").fetchall()
    elif is_admin:
        # Administrators oversee accounts created by them or legacy/unassigned accounts
        rows = conn.execute("""
            SELECT * FROM migration_users
            WHERE LOWER(source_user) = ?
               OR LOWER(target_user) = ?
               OR LOWER(COALESCE(created_by, '')) = ?
               OR created_by IS NULL
               OR TRIM(created_by) = ''
            ORDER BY source_user ASC
        """, (fu, fu, fu)).fetchall()
    else:
        rows = conn.execute("""
            SELECT * FROM migration_users
            WHERE LOWER(source_user) = ?
               OR LOWER(target_user) = ?
               OR LOWER(COALESCE(created_by, '')) = ?
            ORDER BY source_user ASC
        """, (fu, fu, fu)).fetchall()

    user_rows = [dict(r) for r in rows]
    total_accounts = len(user_rows)

    if total_accounts == 0:
        return {
            "percent": 0,
            "total_accounts": 0,
            "completed_accounts": 0,
            "failed_accounts": 0,
            "skipped_accounts": 0,
            "in_progress_accounts": 0,
            "pending_accounts": 0,
            "migrated_items": 0,
            "migrated_emails": 0,
            "migrated_files": 0,
            "migrated_contacts": 0,
            "migrated_calendar": 0,
            "migrated_bytes": 0,
            "total_disc_items": 0,
            "source_bytes": 0,
            "accounts": [],
        }

    completed_accounts = sum(1 for u in user_rows if u.get("overall_status") in ("COMPLETED", "SUCCESS"))
    skipped_accounts = sum(1 for u in user_rows if u.get("overall_status") == "SKIPPED")
    failed_accounts = sum(1 for u in user_rows if u.get("overall_status") == "FAILED")
    in_progress_accounts = sum(1 for u in user_rows if u.get("overall_status") == "IN_PROGRESS")
    pending_accounts = sum(1 for u in user_rows if u.get("overall_status") in ("PENDING", "PAUSED"))

    disc_files = sum(int(u.get("total_drive_files") or 0) for u in user_rows)
    disc_bytes = sum(int(u.get("total_drive_bytes") or 0) for u in user_rows)
    disc_contacts = sum(int(u.get("total_contacts") or 0) for u in user_rows)
    disc_calendar = sum(int(u.get("total_calendar_events") or 0) for u in user_rows)
    disc_emails = sum(int(u.get("total_emails") or 0) for u in user_rows)
    disc_email_bytes = sum(int(u.get("total_email_bytes") or 0) for u in user_rows)
    disc_chat_msgs = sum(int(u.get("total_chat_messages") or 0) for u in user_rows)

    total_disc_items = disc_files + disc_contacts + disc_calendar + disc_emails + disc_chat_msgs
    total_disc_bytes = disc_bytes + disc_email_bytes

    # Query item-level migration records
    src_set = {u["source_user"].strip().lower() for u in user_rows if u.get("source_user")}

    # Get migrated counts
    migrated_emails = 0
    migrated_files = 0
    migrated_contacts = 0
    migrated_calendar = 0
    migrated_chat_msgs = 0
    migrated_drive_bytes = 0

    if not fu:
        em_row = conn.execute("SELECT COUNT(*) FROM migrated_emails WHERE status = 'SUCCESS'").fetchone()
        migrated_emails = int(em_row[0] or 0) if em_row else 0

        df_row = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(size_bytes), 0) FROM migrated_drive_files WHERE status = 'SUCCESS'"
        ).fetchone()
        if df_row:
            migrated_files = int(df_row[0] or 0)
            migrated_drive_bytes = int(df_row[1] or 0)

        ct_row = conn.execute("SELECT COUNT(*) FROM migrated_contacts WHERE status = 'SUCCESS'").fetchone()
        migrated_contacts = int(ct_row[0] or 0) if ct_row else 0

        cl_row = conn.execute("SELECT COUNT(*) FROM migrated_calendar_events WHERE status = 'SUCCESS'").fetchone()
        migrated_calendar = int(cl_row[0] or 0) if cl_row else 0

        ch_row = conn.execute("SELECT COUNT(*) FROM migrated_chat_messages WHERE status = 'SUCCESS'").fetchone()
        migrated_chat_msgs = int(ch_row[0] or 0) if ch_row else 0
    else:
        # Per-user query using IN or subquery
        if db._is_postgres:
            em_row = conn.execute("""
                SELECT COUNT(*) FROM migrated_emails e
                JOIN migration_users u ON LOWER(e.source_user) = LOWER(u.source_user)
                WHERE (LOWER(COALESCE(u.created_by, '')) = %s OR %s)
                  AND e.status = 'SUCCESS'
            """, (fu, is_admin)).fetchone()
            migrated_emails = int(em_row[0] or 0) if em_row else 0

            df_row = conn.execute("""
                SELECT COUNT(*), COALESCE(SUM(f.size_bytes), 0) FROM migrated_drive_files f
                JOIN migration_users u ON LOWER(f.source_user) = LOWER(u.source_user)
                WHERE (LOWER(COALESCE(u.created_by, '')) = %s OR %s)
                  AND f.status = 'SUCCESS'
            """, (fu, is_admin)).fetchone()
            if df_row:
                migrated_files = int(df_row[0] or 0)
                migrated_drive_bytes = int(df_row[1] or 0)

            ct_row = conn.execute("""
                SELECT COUNT(*) FROM migrated_contacts c
                JOIN migration_users u ON LOWER(c.source_user) = LOWER(u.source_user)
                WHERE (LOWER(COALESCE(u.created_by, '')) = %s OR %s)
                  AND c.status = 'SUCCESS'
            """, (fu, is_admin)).fetchone()
            migrated_contacts = int(ct_row[0] or 0) if ct_row else 0

            cl_row = conn.execute("""
                SELECT COUNT(*) FROM migrated_calendar_events ce
                JOIN migration_users u ON LOWER(ce.source_user) = LOWER(u.source_user)
                WHERE (LOWER(COALESCE(u.created_by, '')) = %s OR %s)
                  AND ce.status = 'SUCCESS'
            """, (fu, is_admin)).fetchone()
            migrated_calendar = int(cl_row[0] or 0) if cl_row else 0
        else:
            em_row = conn.execute("""
                SELECT COUNT(*) FROM migrated_emails e
                JOIN migration_users u ON LOWER(e.source_user) = LOWER(u.source_user)
                WHERE (LOWER(COALESCE(u.created_by, '')) = ? OR ?)
                  AND e.status = 'SUCCESS'
            """, (fu, 1 if is_admin else 0)).fetchone()
            migrated_emails = int(em_row[0] or 0) if em_row else 0

            df_row = conn.execute("""
                SELECT COUNT(*), COALESCE(SUM(f.size_bytes), 0) FROM migrated_drive_files f
                JOIN migration_users u ON LOWER(f.source_user) = LOWER(u.source_user)
                WHERE (LOWER(COALESCE(u.created_by, '')) = ? OR ?)
                  AND f.status = 'SUCCESS'
            """, (fu, 1 if is_admin else 0)).fetchone()
            if df_row:
                migrated_files = int(df_row[0] or 0)
                migrated_drive_bytes = int(df_row[1] or 0)

            ct_row = conn.execute("""
                SELECT COUNT(*) FROM migrated_contacts c
                JOIN migration_users u ON LOWER(c.source_user) = LOWER(u.source_user)
                WHERE (LOWER(COALESCE(u.created_by, '')) = ? OR ?)
                  AND c.status = 'SUCCESS'
            """, (fu, 1 if is_admin else 0)).fetchone()
            migrated_contacts = int(ct_row[0] or 0) if ct_row else 0

            cl_row = conn.execute("""
                SELECT COUNT(*) FROM migrated_calendar_events ce
                JOIN migration_users u ON LOWER(ce.source_user) = LOWER(u.source_user)
                WHERE (LOWER(COALESCE(u.created_by, '')) = ? OR ?)
                  AND ce.status = 'SUCCESS'
            """, (fu, 1 if is_admin else 0)).fetchone()
            migrated_calendar = int(cl_row[0] or 0) if cl_row else 0

    total_migrated_items = migrated_emails + migrated_files + migrated_contacts + migrated_calendar + migrated_chat_msgs
    migrated_bytes = migrated_drive_bytes
    source_bytes = max(total_disc_bytes, migrated_bytes)

    # Account-level percentage
    account_pct = ((completed_accounts + skipped_accounts) / total_accounts * 100.0) if total_accounts > 0 else 0.0

    # Item-level percentage
    item_pct = (total_migrated_items / total_disc_items * 100.0) if total_disc_items > 0 else 0.0

    # Calculate effective progression percentage
    if total_disc_items > 0:
        calc_pct = max(account_pct, item_pct)
    else:
        calc_pct = account_pct

    # Determine 100% completion
    is_all_finished = (
        total_accounts > 0
        and in_progress_accounts == 0
        and (completed_accounts + failed_accounts + skipped_accounts) >= total_accounts
    )

    if is_all_finished:
        percent = 100
    else:
        percent = min(int(calc_pct), 99)

    # Build account summary detail list for 100% report
    account_details: List[Dict[str, Any]] = []
    for u in user_rows:
        src = u.get("source_user", "")
        tgt = u.get("target_user", "")
        st = u.get("overall_status", "PENDING")
        account_details.append({
            "source_user": src,
            "target_user": tgt,
            "overall_status": st,
            "migrated_emails": int(u.get("total_emails") or 0),
            "migrated_drive_files": int(u.get("total_drive_files") or 0),
            "migrated_contacts": int(u.get("total_contacts") or 0),
            "migrated_calendar": int(u.get("total_calendar_events") or 0),
        })

    return {
        "percent": percent,
        "total_accounts": total_accounts,
        "completed_accounts": completed_accounts,
        "failed_accounts": failed_accounts,
        "skipped_accounts": skipped_accounts,
        "in_progress_accounts": in_progress_accounts,
        "pending_accounts": pending_accounts,
        "migrated_items": total_migrated_items,
        "migrated_emails": migrated_emails,
        "migrated_files": migrated_files,
        "migrated_contacts": migrated_contacts,
        "migrated_calendar": migrated_calendar,
        "migrated_bytes": migrated_bytes,
        "total_disc_items": total_disc_items,
        "source_bytes": source_bytes,
        "accounts": account_details,
    }


def check_and_notify_progress(
    db: MigrationDB,
    console_url: Optional[str] = None,
    force_final: bool = False,
    force_check: bool = False,
) -> List[Dict[str, Any]]:
    """
    Evaluates current migration progress against 10% milestones (10, 20, 30, ..., 100%).
    Dispatches rich email notifications to the signed-up users owning the migration accounts.
    Deduplicates milestones via the progress_notifications table.
    """
    global _LAST_CHECK_TIME
    now = time.time()
    if not force_check and not force_final and (now - _LAST_CHECK_TIME) < _CHECK_COOLDOWN_SECONDS:
        return []
    _LAST_CHECK_TIME = now

    run_id = db.get_active_run_id()
    creators = db.get_distinct_migration_creators()
    milestones = [10, 20, 30, 40, 50, 60, 70, 80, 90, 100]
    results: List[Dict[str, Any]] = []

    for creator_email in creators:
        if not creator_email or not creator_email.strip():
            continue

        app_user = db.get_app_user_by_email(creator_email)
        user_name = app_user.get("name", "") if app_user else creator_email.split("@")[0]

        summary = get_progress_summary(db, filter_user=creator_email)
        if summary["total_accounts"] == 0:
            continue

        current_pct = summary["percent"]

        for milestone in milestones:
            if current_pct >= milestone:
                if not db.is_milestone_notified(run_id, creator_email, milestone):
                    if milestone < 100:
                        logger.info(
                            f"📢 Triggering {milestone}% progress email notification to {creator_email} (Run ID: {run_id})."
                        )
                        mail_res = send_migration_progress_email(
                            to_email=creator_email,
                            user_name=user_name,
                            percent=milestone,
                            stats=summary,
                            console_url=console_url,
                        )
                        status = "SENT" if mail_res.get("sent") else "QUEUED"
                        reason = mail_res.get("reason", "")
                        db.record_milestone_notified(
                            run_id=run_id,
                            recipient_email=creator_email,
                            milestone=milestone,
                            status=status,
                            details=reason,
                        )
                        results.append({
                            "recipient": creator_email,
                            "milestone": milestone,
                            "sent": mail_res.get("sent", False),
                            "reason": reason,
                        })
                    else:
                        # 100% Final Executive Completion Report
                        logger.info(
                            f"🎉 Triggering 100% COMPLETION email report to {creator_email} (Run ID: {run_id})."
                        )
                        mail_res = send_migration_completion_email(
                            to_email=creator_email,
                            user_name=user_name,
                            stats=summary,
                            account_details=summary.get("accounts"),
                            console_url=console_url,
                        )
                        status = "SENT" if mail_res.get("sent") else "QUEUED"
                        reason = mail_res.get("reason", "")
                        db.record_milestone_notified(
                            run_id=run_id,
                            recipient_email=creator_email,
                            milestone=100,
                            status=status,
                            details=reason,
                        )
                        results.append({
                            "recipient": creator_email,
                            "milestone": 100,
                            "sent": mail_res.get("sent", False),
                            "reason": reason,
                        })

    return results
