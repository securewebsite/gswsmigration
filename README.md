# Google Workspace Cross-Domain Enterprise Migration Suite

An open-source, self-hosted, resilient, and idempotent migration engine and Web Console for transferring **Gmail**, **Google Drive**, **Google Contacts**, **Google Calendar**, **Google Chat (Import Mode Spaces & History)**, and **Third-Party IMAP Mailboxes (`imapsync`)** between tenants.

---

## Key Features

- **Zero-Password Domain-Wide Delegation (DWD)**: Impersonates source and destination Workspace users automatically via Google Cloud Service Accounts.
- **Gmail Migration (RFC822 Direct Import)**: Preserves original received/sent timestamps, labels, and threads, plus **Universal IMAP Sync** (`imapsync` + XOAUTH2 Service Account target auth for cPanel, M365, Zoho, Titan, GoDaddy, Yahoo, Fastmail).
- **Google Drive Migration**: Recreates recursive folder trees, converts Docs/Sheets/Slides bidirectionally, and streams large binary files with resumable chunked uploads.
- **Google Contacts & Calendar**: Migrates personal contacts, Other Contacts, contact groups, recurring events, and reminders (`sendUpdates=none` to avoid invite spam).
- **Google Chat Historical Import (`chat.import`)**:
  - Creates Import Mode Spaces (`SPACE` & `GROUP_CHAT`), preserves original timestamps, thread keys, attachments, reactions, and historical/active memberships, and finalizes via `completeImport`.
  - Supports both Google-to-Google Workspace Chat migration and direct JSON injection (custom / Slack / Takeout JSON).
- **100% Idempotent & Resumable Checkpointing**: Supports both **PostgreSQL** (`DATABASE_URL`) and **SQLite** (`migration_state.db`), allowing safe pause/resume and failure retries without duplicating items.
- **Web Console & Automation**:
  - Role-based access (Administrator & Operator) with passwordless Magic Links, Email OTP, and TOTP 2FA.
  - Interactive 3-step User Discovery & Service Mapping Wizard + Pilot 1-User Sandbox + Live Queue.
  - Automated email notifications every **10% progress** and a full executive audit summary at **100% completion**.
  - 8-Stage Domain Release & Tenant Swap tooling (`provision`, `rename-users`, `audit-domain`).

---

## Directory Structure

```text
gws-migration-suite/
├── cli.py                        # CLI runner (preflight, discover, migrate, imap, serve, report)
├── config.yaml                   # Service, concurrency, and domain configuration
├── .env.example                  # Environment variables template (copy to .env)
├── mapping.csv.example           # Example account mapping CSV (copy to mapping.csv)
├── requirements.txt              # Pinned Python dependencies
├── deploy.sh                     # Automated Ubuntu/Debian VPS installer (Nginx + systemd)
├── create_service_account.sh     # gcloud helper to provision SA keys & enable GCP APIs
├── docker-compose.yml            # Docker deployment definition
├── setup_guide.md                # Detailed Google Cloud & Admin Console setup walkthrough
├── VPS_DEPLOYMENT_GUIDE.md       # Production Linux VPS, Nginx, Basic Auth & SSL guide
├── credentials/                  # Service account JSON keys (git-ignored)
├── core/
│   ├── auth.py                   # Service Account & DWD scope manager
│   ├── config.py                 # AppConfig dataclasses & YAML/env loader
│   ├── db.py                     # Dual PostgreSQL / SQLite state engine
│   ├── logger.py                 # Rich console + persistent audit logging
│   ├── pause_manager.py          # Cooperative per-user / global pause controller
│   └── rate_limiter.py           # Exponential backoff with jitter for quota limits
├── migrators/
│   ├── mail_migrator.py          # Gmail RFC822 import engine
│   ├── drive_migrator.py         # Google Drive hierarchy & chunked uploader
│   ├── contacts_migrator.py      # People API contacts & groups migrator
│   ├── calendar_migrator.py      # Calendar API v3 event & recurrence migrator
│   ├── chat_migrator.py          # Google Chat Import Mode Spaces & messages engine
│   └── imapsync_migrator.py      # Universal IMAP sync engine via imapsync
├── utils/
│   ├── discovery.py              # Directory API source user discovery
│   ├── domain_swap.py            # Holding-domain rename, alias strip & release audit
│   ├── get_google_token.py       # OAuth2 XOAUTH2 token helper for imapsync
│   ├── mailer.py                 # SMTP email notifications (OTP, Magic Links, 10%/100% reports)
│   ├── progress_notifier.py      # Milestone tracker & notification dispatcher
│   ├── report.py                 # Markdown & terminal executive audit reporter
│   ├── source_inspector.py       # Pre-migration source data sizing scanner
│   ├── totp.py                   # RFC 6238 Authenticator 2FA & OTP utilities
│   ├── user_provisioner.py       # Automated destination account cloning
│   └── validator.py              # Pre-flight credentials & DWD checker
└── web/
    ├── server.py                 # FastAPI backend & REST API
    └── static/                   # Web Console frontend (HTML / CSS / JS)
```

---

## Complete Setup Guide

### Step 1: Clone & Configure Environment

```bash
git clone https://github.com/YOUR_USERNAME/gws-migration-suite.git
cd gws-migration-suite

cp .env.example .env
cp mapping.csv.example mapping.csv
```

Edit `.env` with your own values:
- `ADMIN_EMAIL` / `ADMIN_NAME`: Primary administrator email and display name.
- `ADMIN_TOKEN`: Leave blank to auto-generate a secure random token on first startup (or generate one with `python3 -c "import secrets; print('adm_' + secrets.token_urlsafe(24))"`).
- `SOURCE_DOMAIN` / `DEST_DOMAIN` / `HOLDING_DOMAIN`: Your organization domains.
- `DATABASE_URL` *(optional)*: PostgreSQL connection string (`postgresql://user:pass@localhost:5432/gws_migration`). Leave commented to use local SQLite (`migration_state.db`).
- `SMTP_*` *(optional)*: Outgoing SMTP credentials for Magic Links, OTPs, and 10% / 100% migration progress emails.
- `CONSOLE_URL` *(optional)*: Public URL of your console (e.g. `https://migrate.yourdomain.com`) used in email links.

---

### Step 2: Google Cloud Console & API Permissions

1. Open [Google Cloud Console](https://console.cloud.google.com/) and create or select a project.
2. Enable these APIs under **APIs & Services $\to$ Library**:
   - **Gmail API** (`gmail.googleapis.com`)
   - **Google Drive API** (`drive.googleapis.com`)
   - **People API** (`people.googleapis.com`)
   - **Google Calendar API** (`calendar-json.googleapis.com`)
   - **Google Chat API** (`chat.googleapis.com`)
   - **Admin SDK API** (`admin.googleapis.com`)
3. *(Required if migrating Google Chat)* Open **Google Chat API $\to$ Configuration**, enter an **App name**, **Avatar URL**, and **Description**, and click **Save**.
4. Create a **Service Account** (**IAM & Admin $\to$ Service Accounts**), generate a **JSON Key**, and save it to `credentials/service_account.json` (or separate `source_service_account.json` / `dest_service_account.json` referenced in `config.yaml`).
   - *Shortcut*: If you have the `gcloud` CLI installed, run `chmod +x create_service_account.sh && ./create_service_account.sh`.
5. Copy the Service Account's 21-digit numeric **Client ID**.

> See [setup_guide.md](setup_guide.md) for the full visual walkthrough.

---

### Step 3: Authorize Domain-Wide Delegation (Google Workspace Admin Console)

In **BOTH** the Source and Destination Google Workspace Admin Consoles (`https://admin.google.com`):

1. Go to **Security $\to$ Access and data control $\to$ API controls $\to$ Manage Domain-wide Delegation**.
2. Click **Add new**, enter the Service Account **Client ID**, and authorize the required comma-separated OAuth scopes:

```text
https://mail.google.com/,https://www.googleapis.com/auth/drive,https://www.googleapis.com/auth/contacts,https://www.googleapis.com/auth/contacts.other.readonly,https://www.googleapis.com/auth/calendar,https://www.googleapis.com/auth/chat.import,https://www.googleapis.com/auth/chat.spaces.readonly,https://www.googleapis.com/auth/chat.messages.readonly,https://www.googleapis.com/auth/chat.memberships.readonly,https://www.googleapis.com/auth/chat.memberships,https://www.googleapis.com/auth/admin.directory.user,https://www.googleapis.com/auth/admin.directory.group
```

---

### Step 4: Run the Application

#### Option A: Local / Development (Python 3.10+)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Verify Google API connectivity
python cli.py preflight

# Start the Web Console (binds to 127.0.0.1:8080 by default; put behind HTTPS nginx.conf for remote access)
python cli.py serve --host 127.0.0.1 --port 8080

# Generate a single-use invite link or rotate a personal access token
python cli.py create-invite --email admin@example.com
python cli.py rotate-token --email admin@example.com
```
Open `http://localhost:8080` in your browser.

#### Option B: Docker Compose

```bash
docker compose up -d --build
```

#### Option C: Production Linux VPS (Ubuntu / Debian + Nginx + systemd)

```bash
sudo chmod +x deploy.sh
sudo ./deploy.sh
```
See [VPS_DEPLOYMENT_GUIDE.md](VPS_DEPLOYMENT_GUIDE.md) for Nginx Basic Auth, PostgreSQL tuning, and Let's Encrypt HTTPS (`certbot`).

---

## CLI Quick Reference

```bash
# Discover users from source tenant into mapping.csv
python cli.py discover --target-domain dest-domain.com

# Verify service account & DWD scopes
python cli.py preflight

# Migrate single test account or all accounts in mapping.csv
python cli.py migrate --user alice@source-domain.com
python cli.py migrate

# View status dashboard & retry failed items
python cli.py status
python cli.py retry

# Run IMAP sync via imapsync
python cli.py imap --src-host imap.example.com --src-user alice@old.com --dst-host imap.gmail.com --dst-user alice@new.com --target-auth-mech XOAUTH2

# Generate Markdown audit report
python cli.py report
```

---

## Security Notes

- Never commit `.env`, `credentials/*.json`, `*.db`, `mapping.csv`, or SSH keys. All sensitive runtime paths are excluded in `.gitignore`.
- Always set `ADMIN_TOKEN` (or use the auto-generated random token) and enable HTTPS + Nginx access controls when hosting on a public VPS.

---

## License

Released under the [MIT License](LICENSE).
