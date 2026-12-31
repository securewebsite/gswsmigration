# Google Workspace Cross-Domain Migration & Tenant Swap Guide

This guide details the complete 8-stage enterprise workflow for **Domain Release and Tenant Swap** across Google Workspace accounts, along with automated data migration for **Email, Drive, Contacts, and Calendar**.

---

## The 8-Stage Domain Swap Workflow

| Stage | Action | Automation Command / Web UI |
|---|---|---|
| **1. Domain & API Pairing** | Authorize Service Accounts with DWD in both tenants. | `python cli.py preflight` |
| **2. Clone & Provision Users** | Create matching users in `justanydomain.com` with same display name as `primarydomain.com`. | `python cli.py provision --target-domain justanydomain.com` |
| **3. Automated Data Migration** | Migrate full history of Emails, Drive, Contacts, and Calendars with idempotency. | `python cli.py migrate` |
| **4. Add Holding Domain** | Add `thirddomain.com` to source tenant as secondary domain. | Manual in Google Admin Console |
| **5. Rename Source Users & Strip Aliases** | Rename `primarydomain.com` users to `thirddomain.com`, delete aliases to unattach domain, check Google Groups. | `python cli.py rename-users --tenant source --from-domain primarydomain.com --to-domain thirddomain.com` |
| **6. Audit & Release Domain** | Verify 0 accounts or aliases are attached, then delete `primarydomain.com` from source tenant. | `python cli.py audit-domain --tenant source --domain primarydomain.com` |
| **7. Add Primary Domain to Destination** | Add and verify `primarydomain.com` as secondary domain in `justanydomain.com` tenant. | Manual in Destination Admin Console |
| **8. Rename Destination Users to Primary Domain** | Switch users from `justanydomain.com` to `primarydomain.com`. | `python cli.py rename-users --tenant dest --from-domain justanydomain.com --to-domain primarydomain.com --keep-alias` |

---

## Web UI for Remote Operators & Users

You can launch a full interactive web console that allows remote operators and users to log in, run steps, and monitor progress:
```bash
python cli.py serve --host 127.0.0.1 --port 8080
```
Open in browser: `http://127.0.0.1:8080` locally (or configure [nginx.conf](file:///Users/om/Desktop/webmitragws/nginx.conf) with HTTPS TLS for remote operator access).

Features included in the Web UI:
- **8-Stage Pipeline Visualizer**: Interactive triggers for user provisioning, data migration, and domain renaming.
- **Live Migration Operations**: Real-time counter metrics, progress bars, and account search.
- **Remote User Self-Service Portal**: Users can enter their email, view their transferred data status, and trigger an on-demand sync.
- **Preflight & Scopes Auditor**: Instant visual health check for service account credentials.

---

```mermaid
flowchart LR
    subgraph SourceTenant["Source Google Workspace (Tenant A)"]
        SrcAdmin["Super Admin Console"]
        SrcUsers["Source Users (100+ Accounts)"]
        SrcData["Emails | Drive Files | Contacts"]
    end

    subgraph GCP["Google Cloud Service Account"]
        SA["Service Account with DWD"]
        Key["JSON Credentials Key"]
    end

    subgraph ScriptRunner["Automated Migration Engine (Local / Server)"]
        CLI["cli.py (ThreadPool Workers)"]
        DB[(SQLite Checkpoint DB)]
    end

    subgraph DestTenant["Destination Google Workspace (Tenant B)"]
        DstAdmin["Super Admin Console"]
        DstUsers["Target Users (100+ Accounts)"]
        DstData["Migrated Mailboxes | Drive | Contacts"]
    end

    SA -->|Read via DWD| SrcData
    CLI -->|Orchestrates| SA
    DB -->|Tracks Idempotency| CLI
    SA -->|Write via DWD| DstData
```

---

## Phase 1: Google Cloud Console Setup

You can either create a dedicated Google Cloud project in each tenant or use a single Google Cloud project whose Service Account is authorized in both Google Workspace Admin Consoles.

### 1. Create GCP Project
1. Log in to [Google Cloud Console](https://console.cloud.google.com/).
2. Click the project dropdown at the top and select **New Project**.
3. Name it `gws-migration-suite` and click **Create**.

### 2. Enable Required Google APIs
Navigate to **APIs & Services** > **Library** and enable the following 6 APIs:
1. **Gmail API** (`gmail.googleapis.com`)
2. **Google Drive API** (`drive.googleapis.com`)
3. **People API** (`people.googleapis.com`)
4. **Google Calendar API** (`calendar-json.googleapis.com`)
5. **Google Chat API** (`chat.googleapis.com`) *(Note: also fill out the Chat App **Configuration** tab — App name, Avatar URL, Description — and save)*
6. **Admin SDK API** (`admin.googleapis.com`)

### 3. Create Service Account
1. Navigate to **APIs & Services** > **Credentials**.
2. Click **Create Credentials** > **Service Account**.
3. **Service Account Details**:
   - Name: `gws-migrator-sa`
   - Description: `Service account for cross-tenant migration automation`
4. Click **Create and Continue**, then click **Done**.

### 4. Enable Domain-Wide Delegation & Get Client ID
1. Go to **IAM & Admin** > **Service Accounts**.
2. Click on the newly created Service Account (`gws-migrator-sa`).
3. Click **Show Advanced Settings** or the **Details** tab.
4. Under **Domain-wide Delegation**, ensure it is enabled.
5. Copy the **Client ID** (a ~21-digit number like `109283746501928374650`). You will need this for Phase 2.

### 5. Generate and Download JSON Key
1. In the Service Account details, switch to the **Keys** tab.
2. Click **Add Key** > **Create new key**.
3. Select **JSON** and click **Create**.
4. Save the downloaded file into the `credentials/` directory:
   - For Source domain: `credentials/source_service_account.json`
   - For Destination domain: `credentials/dest_service_account.json`
   *(If using one unified service account, copy the file to both paths or point `config.yaml` to the same file).*

---

## Phase 2: Google Workspace Admin Console Authorization

Perform these steps in **both** Google Workspace Admin Consoles using Super Admin credentials.

### In Source Admin Console (`admin.google.com` - Tenant A):
1. Navigate to **Security** > **Access and data control** > **API controls**.
2. Scroll to the bottom and click **Manage Domain-Wide Delegation**.
3. Click **Add new**.
4. In **Client ID**, paste the Service Account Client ID obtained in Phase 1.
5. In **OAuth Scopes (comma-delimited)**, enter:
   ```text
   https://mail.google.com/,https://www.googleapis.com/auth/drive.readonly,https://www.googleapis.com/auth/contacts.readonly,https://www.googleapis.com/auth/contacts.other.readonly,https://www.googleapis.com/auth/calendar.readonly,https://www.googleapis.com/auth/chat.spaces.readonly,https://www.googleapis.com/auth/chat.messages.readonly,https://www.googleapis.com/auth/chat.memberships.readonly,https://www.googleapis.com/auth/admin.directory.user.readonly
   ```
6. Click **Authorize**.

---

### In Destination Admin Console (`admin.google.com` - Tenant B):
1. Navigate to **Security** > **Access and data control** > **API controls**.
2. Scroll to the bottom and click **Manage Domain-Wide Delegation**.
3. Click **Add new**.
4. In **Client ID**, paste the Service Account Client ID.
5. In **OAuth Scopes (comma-delimited)**, enter:
   ```text
   https://mail.google.com/,https://www.googleapis.com/auth/drive,https://www.googleapis.com/auth/contacts,https://www.googleapis.com/auth/calendar,https://www.googleapis.com/auth/chat.import,https://www.googleapis.com/auth/chat.memberships,https://www.googleapis.com/auth/admin.directory.user,https://www.googleapis.com/auth/admin.directory.group
   ```
6. Click **Authorize**.

> [!NOTE]
> It typically takes 1 to 5 minutes for Google Workspace to propagate new Domain-Wide Delegation permissions globally.

---

## Phase 3: Configuration & Execution

### 1. Update `config.yaml`
Edit `config.yaml` with your admin emails:
```yaml
credentials:
  source_service_account_path: "credentials/source_service_account.json"
  dest_service_account_path: "credentials/dest_service_account.json"
  source_admin_email: "superadmin@sourcedomain.com"
  dest_admin_email: "superadmin@destdomain.com"
```

### 2. Run Pre-flight Verification
Test credentials, network connectivity, and API permissions:
```bash
source .venv/bin/activate
python cli.py preflight
```
Ensure all verification checks return `PASSED`.

### 3. Auto-Discover 100+ Users
Automatically query Tenant A's Directory and generate `mapping.csv`:
```bash
python cli.py discover --target-domain newdomain.com
```
This inspects all active users in the source domain and produces a structured CSV:
```csv
source_email,target_email,migrate_mail,migrate_drive,migrate_contacts
user1@sourcedomain.com,user1@newdomain.com,true,true,true
user2@sourcedomain.com,user2@newdomain.com,true,true,true
...
```

### 4. Execute Full Migration
Run multi-user concurrent automated migration:
```bash
python cli.py migrate
```

To migrate a single test user first:
```bash
python cli.py migrate --user testuser@sourcedomain.com
```

### 5. Monitor Live Status
In another terminal tab, run:
```bash
python cli.py status
```

### 6. Retry Transient Failures
If any network glitches or quota hiccups occurred on large files/messages:
```bash
python cli.py retry
```
This safely retries only the failed items, without duplicating or re-uploading already migrated data.

### 7. Export Audit Report
```bash
python cli.py report
```
Generates executive Markdown reports under `reports/`.
