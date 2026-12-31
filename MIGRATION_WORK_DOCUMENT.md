# Standard Operating Procedure (SOP) & Work Document
## Google Workspace Cross-Domain Tenant Migration & Domain Swap

**Document Version:** 2.0  
**Target Audience:** Google Workspace Super Administrators, Migration Engineers, Project Managers  
**Classification:** Confidential / Internal Operations  

---

## 1. Executive Summary & Objective

This document defines the standard operating procedure for executing a zero-downtime cross-domain tenant migration between two independent Google Workspace accounts with different domains and administrators.

The procedure migrates **Gmail (with original dates & labels)**, **Google Drive (hierarchies & docs)**, **Google Contacts**, and **Google Calendar** using Google Cloud Service Accounts with **Domain-Wide Delegation (DWD)**, followed by a coordinated domain release and swap.

```
┌─────────────────────────────────┐         ┌─────────────────────────────────┐
│     Source Google Workspace     │         │   Destination Google Workspace  │
│   Primary: primarydomain.com    │         │     Target: justanydomain.com   │
│   Holding: thirddomain.com      │         │     Final: primarydomain.com    │
└────────────────┬────────────────┘         └────────────────┬────────────────┘
                 │                                           │
                 │            Google REST APIs               │
                 └────────► [ Migration Web Console ] ◄──────┘
                            • Domain-Wide Delegation (DWD)
                            • PostgreSQL Production Database & Item Audit Logging (SQLite fallback)
                            • Pilot Sandbox Test Mode
```

---

## 2. Prerequisites & Access Requirements

| Requirement | Description | Verified (Yes/No) |
|---|---|---|
| **Source Tenant Admin** | Super Admin access to Source Google Workspace (`admin.google.com`) | [  ] |
| **Destination Tenant Admin** | Super Admin access to Destination Google Workspace (`admin.google.com`) | [  ] |
| **DNS Management Access** | Access to DNS management for `thirddomain.com` and `primarydomain.com` | [  ] |
| **Web Console Access** | URL to Migration Web Console: `http://YOUR_SERVER_IP/` | [  ] |
| **Service Account Key** | Google Cloud Service Account JSON file with DWD enabled | [  ] |

---

## 2.1 Passwordless Web Console Authentication & User Roles

The Migration Web Console features a **clean white corporate interface** with **100% passwordless authentication**:

- **No Passwords**: Authentication is handled via secure personal **Access Tokens** or direct **Magic Links** (`/?token=...`).
- **Two Initial Actions**:
  1. **Sign In**: Enter your Access Token or registered email to immediately access your session.
  2. **Sign Up**: Enter your Name and Email, choose your role, and receive an instant token and magic link.

### User Roles & Console Layout

| Role | Console Capabilities | Configuration |
|---|---|---|
| **System Administrator** | **Service Account & DWD**, **Users & Progress**, **IMAP Sync**, and **Chat Import**: Upload/paste SA key, copy Client ID & scopes, manage operators, SMTP settings, and global monitoring. | Configured via `.env` (`ADMIN_EMAIL` & auto-generated/custom `ADMIN_TOKEN`). |
| **Remote Operator / User** | **Interactive 3-Step Migration Wizard:**<br>1. **Find Source Users:** Discover accounts from source domain.<br>2. **Destination Check:** Fetch destination accounts or auto-create them.<br>3. **Service Selection & Mapping:** Select specific services (`Mail`, `Drive`, `Contacts`, `Calendar`) per user and launch migration. | Self-service signup via **Sign Up** tab |

---

## 3. The 8-Stage Migration & Domain Swap Runbook

```mermaid
flowchart TD
    S1["Stage 1: Connect Service Account & Authorize DWD"] --> S2["Stage 2: Run Pilot Test (1 Sandbox User)"]
    S2 --> S3["Stage 3: Auto-Provision Users in Destination"]
    S3 --> S4["Stage 4: Execute Full Organization Migration"]
    S4 --> S5["Stage 5: Add Holding Domain in Source Tenant"]
    S5 --> S6["Stage 6: Rename Source Users & Strip Aliases"]
    S6 --> S7["Stage 7: Audit & Release Primary Domain"]
    S7 --> S8["Stage 8: Add Primary to Destination & Final Rename"]
```

---

### Stage 1: Connect Service Account & Authorize Domain-Wide Delegation

> [!IMPORTANT]
> A single Service Account Client ID is authorized in **BOTH** tenants. This eliminates the need to collect passwords or prompt users for 2FA.

1. Open the **Migration Web Console** in your browser.
2. In the **Tenant & Domain Setup** card, enter:
   - **Old Primary Domain:** e.g. `source-domain.com`
   - **New Tenant Domain:** e.g. `dest-domain.com`
   - **Holding Domain:** e.g. `holding-domain.com`
   - Click **Save & Apply Domains**.
3. In the **Connect Google Service Account** card, upload your Service Account JSON file (or drag & drop).
4. Click **[📋 Copy Client ID]** and **[📋 Copy Scopes]**.
5. Log into **Source Tenant Google Admin Console** (`admin.google.com`):
   - Navigate to: **Security > Access and data control > API controls > Manage Domain-wide Delegation**.
   - Click **Add new**.
   - **Client ID:** Paste the copied Client ID.
   - **OAuth Scopes:** Paste the copied scopes:
     ```text
     https://mail.google.com/,https://www.googleapis.com/auth/drive,https://www.googleapis.com/auth/contacts,https://www.googleapis.com/auth/contacts.other.readonly,https://www.googleapis.com/auth/calendar,https://www.googleapis.com/auth/admin.directory.user,https://www.googleapis.com/auth/admin.directory.group
     ```
   - Click **Authorize**.
6. Repeat Step 5 in the **Destination Tenant Google Admin Console**.
7. In the Web Console, click **⚡ Test Connection** to verify green checkmarks.

---

### Stage 2: Pilot Test Verification (1 User Sandbox)

> [!TIP]
> Always verify data fidelity on 1 test account before migrating the entire organization.

1. In the Web Console, navigate to the green **🧪 Pilot Test with 1 User First** box.
2. Enter:
   - **Source test user:** `testuser@primarydomain.com`
   - **Destination test user:** `testuser@justanydomain.com`
3. Click **🚀 Run Pilot Test**.
4. Log into `testuser@justanydomain.com` to verify:
   - [ ] **Gmail:** Emails transferred with correct sent/received timestamps and labels intact.
   - [ ] **Google Drive:** Folder structures and Google Docs/Sheets/Slides open cleanly.
   - [ ] **Google Contacts:** Contacts, phone numbers, and addresses appear in address book.
   - [ ] **Google Calendar:** Meetings, recurrence rules, and reminders appear without attendee invite spam.

---

### Stage 3: Auto-Provision Destination Users

1. In Phase 1 of the Web Console, click **⚡ Auto-Provision Users**.
2. The system reads all active users from `primarydomain.com` and creates matching accounts in `justanydomain.com` with:
   - Identical Display Name, Given Name, and Family Name.
   - Temporary initial password.
   - Password reset requirement on next login.
3. Review the summary of provisioned accounts.

---

### Stage 4: Execute Full Organization Data Migration

1. In Phase 2 of the Web Console, click **🔍 Auto-Discover All Users** to populate the migration queue.
2. Click **🚀 Start Full Migration**.
3. **Monitoring:**
   - Watch the live progress ribbon (Emails, Drive files, Contacts, Calendar events).
   - Review individual user statuses in the **Accounts Queue** tab.
4. **Retry Handling:** If any items pause due to Google API daily quotas, click **🔄 Retry Failures** (resumes safely without creating duplicate items).

---

### Stage 5: Add Temporary Holding Domain to Source Tenant

1. Log into **Source Tenant Google Admin Console** (`admin.google.com`).
2. Navigate to: **Account > Domains > Manage domains**.
3. Click **Add a domain**.
4. Enter `thirddomain.com` as a **Secondary domain** (not an alias).
5. Complete the TXT verification record in your DNS provider.
6. Verify that `thirddomain.com` is active and verified.

---

### Stage 6: Rename Source Users & Strip Aliases

> [!WARNING]
> When Google Workspace renames a user, it automatically leaves the old email as an alias. These aliases MUST be deleted, otherwise `primarydomain.com` cannot be removed.

1. In Phase 3 of the Web Console, click **🔄 Rename Source & Strip Aliases**.
2. Confirm the action in the popup modal.
3. The automated system will:
   - Rename all accounts: `user@primarydomain.com` ➔ `user@thirddomain.com`.
   - Delete the automatically generated alias `user@primarydomain.com`.
   - Update and audit Google Groups.

---

### Stage 7: Audit & Release Primary Domain from Source Tenant

1. In Phase 3 of the Web Console, click **🔍 Verify Release**.
2. The auditor verifies that:
   - Blocking Users: **0**
   - Blocking Aliases: **0**
   - Blocking Groups: **0**
3. Once verified green:
   - Open **Source Tenant Google Admin Console** (`admin.google.com`).
   - Go to: **Account > Domains > Manage domains**.
   - Locate `primarydomain.com` and click **Remove / Delete**.
   - Confirm deletion. The domain is now free!

---

### Stage 8: Add Primary Domain to Destination & Final Rename

1. Log into **Destination Tenant Google Admin Console** (`admin.google.com`).
2. Go to: **Account > Domains > Manage domains**.
3. Click **Add a domain** and enter `primarydomain.com` as a **Secondary domain**.
4. Complete TXT DNS verification to activate it.
5. In Phase 3 of the Web Console, click **✨ Finalize User Rename**.
6. The system switches all destination accounts from `user@justanydomain.com` to `user@primarydomain.com`.
7. **Migration Complete!** Users now log into their new tenant with their original email addresses.

---

## 4. Post-Migration Verification & Sign-Off Checklist

| Verification Item | Owner | Status | Sign-off Date |
|---|---|---|---|
| Service Account DWD authorization verified | Admin | [  ] Complete | ____________ |
| Pilot test user validated across all 4 apps | QA / Operator | [  ] Complete | ____________ |
| 100% user accounts provisioned in new tenant | Operator | [  ] Complete | ____________ |
| Mail, Drive, Contacts, Calendar data transferred | Lead Engineer | [  ] Complete | ____________ |
| Old primary domain released from source tenant | Source Admin | [  ] Complete | ____________ |
| Old primary domain added to destination tenant | Dest Admin | [  ] Complete | ____________ |
| Destination users renamed to original primary domain | Dest Admin | [  ] Complete | ____________ |
| Final audit report exported and archived | Lead Engineer | [  ] Complete | ____________ |

---

## 5. Contingency & Troubleshooting Guidelines

### Q1: What happens if the migration is interrupted?
The system uses a persistent PostgreSQL database (`gws_migration` on port 5432) with automatic SQLite fallback. Every message ID, Drive file ID, contact, and calendar event is recorded in checkpoint tables as well as the new `migration_audit_logs` table. If interrupted, simply click **Start All Migration** or **Retry Failures**. It will skip already migrated items and continue where it left off.

### Q2: Google API Quota limits (HTTP 403 / 429)
The engine has built-in exponential backoff with randomized jitter. Google Drive has a 750 GB / user / day upload limit. If a user exceeds this limit, their account will pause and can be resumed the following day with **Retry Failures**.

### Q3: Domain cannot be deleted in Step 7
Click **🔍 Verify Release** in the Web Console. The system will display the exact user, alias, or Google Group still attached to the domain so you can clear it immediately.

---

**Document Approved By:** ___________________________  
**Date:** ___________________________
