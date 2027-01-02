# VPS Deployment Guide: Public IP & Nginx Front End

This guide walks you through deploying the **Google Workspace Migration Web Console** onto any Linux VPS (Ubuntu / Debian / AWS EC2 / DigitalOcean / Linode / Hetzner) with a public IP address and **Nginx** as the front-end reverse proxy.

---

## Architecture on VPS

```mermaid
flowchart LR
    RemoteUser["Remote Users / Operators<br/>(Web Browser)"]
    Firewall["UFW / Cloud Firewall<br/>(Ports 80 & 443)"]
    Nginx["Nginx Reverse Proxy<br/>(:80 / :443 HTTPS)"]
    App["FastAPI Migration App<br/>(127.0.0.1:8080)"]
    GoogleAPI["Google Workspace APIs<br/>(Gmail, Drive, Contacts, Calendar)"]

    RemoteUser -->|HTTP / HTTPS| Firewall
    Firewall --> Nginx
    Nginx -->|Proxy Pass| App
    App -->|Domain-Wide Delegation| GoogleAPI
```

---

## Method 1: Automated 1-Command Deployment (Recommended)

### Step 1: Clone or Copy Project Files to Your VPS
From your VPS, clone the repository:
```bash
git clone https://github.com/YOUR_USERNAME/gws-migration-suite.git /opt/gws-migration
```

*Or copy from your local machine:*
```bash
# Replace YOUR_VPS_IP with your actual VPS IP address
rsync -avz --exclude '.venv' --exclude '.env' --exclude 'credentials/*.json' ./ root@YOUR_VPS_IP:/opt/gws-migration/
```

---

### Step 2: Run the Deployment Script
SSH into your VPS and run `deploy.sh`:
```bash
ssh root@YOUR_VPS_IP
cd /opt/gws-migration
chmod +x deploy.sh
./deploy.sh
```

The script will automatically:
1. Install Python 3, pip, venv, Nginx, and UFW firewall.
2. Build the Python virtual environment and install all dependencies.
3. Create and activate the `gws-migration.service` systemd background service (auto-starts on boot).
4. Configure Nginx reverse proxy on port 80.
5. Open firewall ports and print your ready URL (`http://YOUR_VPS_IP/`).

---

## Securing Your Public IP

Because your VPS has a public IP address accessible from the internet, you should secure access so only authorized administrators and users can view and run migrations.

### Option A: Add HTTP Basic Authentication (Username & Password)

1. On your VPS, create a password file with a user (e.g. `admin`):
   ```bash
   apt-get install -y apache2-utils
   htpasswd -c /etc/nginx/.htpasswd admin
   ```
   *(Enter a secure password when prompted)*

2. Open `/etc/nginx/sites-available/gws-migration`:
   ```bash
   nano /etc/nginx/sites-available/gws-migration
   ```

3. Uncomment the two authentication lines:
   ```nginx
   auth_basic "Google Workspace Migration Console";
   auth_basic_user_file /etc/nginx/.htpasswd;
   ```

4. Reload Nginx:
   ```bash
   nginx -t && systemctl reload nginx
   ```
Now, whenever anyone visits `http://YOUR_VPS_IP/`, their browser will prompt for the username and password before granting access.

---

### Option B: Add Free SSL / HTTPS (Let's Encrypt)

If you point a domain name or subdomain (e.g. `migration.company.com`) to your VPS Public IP (via DNS A-Record):

1. Install Certbot:
   ```bash
   apt-get install -y certbot python3-certbot-nginx
   ```

2. Request and automatically configure your SSL certificate:
   ```bash
   certbot --nginx -d migration.company.com
   ```

Certbot will automatically modify your Nginx configuration to force HTTPS with auto-renewal!

---

## Service Management Commands

| Action | Command |
|---|---|
| **View Live Web App Logs** | `journalctl -u gws-migration -f` |
| **Check App Service Status** | `systemctl status gws-migration` |
| **Restart App Service** | `systemctl restart gws-migration` |
| **Stop App Service** | `systemctl stop gws-migration` |
| **Check Nginx Status** | `systemctl status nginx` |
| **Test Nginx Config** | `nginx -t` |
| **Reload Nginx** | `systemctl reload nginx` |

---

## Verifying Google Cloud Service Account Keys on VPS

Remember to place your Google Cloud Service Account JSON keys in the `credentials/` folder on your VPS:
- `/opt/gws-migration/credentials/source_service_account.json`
- `/opt/gws-migration/credentials/dest_service_account.json`

Verify file permissions on VPS:
```bash
chmod 600 /opt/gws-migration/credentials/*.json
```

---

## SMTP Email Setup & Single-Use Login Links

When SMTP is not configured yet (or outgoing mail fails), the login page will not expose passcodes or tokens on screen. Use one of these administrator workflows instead:

### First-Time Admin Sign-In / Bootstrap (No SMTP Required)
1. **Using `ADMIN_TOKEN` from `.env`:** Switch to the **🔑 Token** tab on the Sign In screen and paste your `ADMIN_TOKEN`.
2. **Via CLI on the server (if `ADMIN_TOKEN` was auto-generated or forgotten):**
   ```bash
   # Generate a single-use 24-hour login link (?ml=...)
   .venv/bin/python cli.py create-invite --email admin@example.com

   # Or rotate and print a fresh personal access token once
   .venv/bin/python cli.py rotate-token --email admin@example.com
   ```
3. **Inviting Operators without SMTP:** In the Admin Console (**👥 Users & Migration Progress** -> **Operator & Admin Access Management**), create the user or click **🔗 1-Time Invite** to copy a single-use `/?ml=...` link.

### Configuring Outgoing SMTP (Recommended)
- Navigate to the Admin Console (`🔑 Service Account & DWD` tab).
- Scroll to **✉️ SMTP Email Service Setup**.
- Enter your SMTP credentials (e.g. Gmail App Password, Zoho, SendGrid, Amazon SES, or local Postfix) and click **💾 Save SMTP Settings**.
- Click **🧪 Send Test Email** to verify outgoing delivery. Once verified, Email OTP sign-in and automated milestone notifications will send directly by email.

