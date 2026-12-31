#!/usr/bin/env bash
# ==============================================================================
# Automated VPS Deployment Script for Google Workspace Migration Console
# Tested on Ubuntu 20.04 / 22.04 / 24.04 LTS & Debian 11 / 12
# ==============================================================================

set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

echo -e "${BLUE}==================================================================${NC}"
echo -e "${BLUE}  Google Workspace Migration Console - Automated VPS Deployment  ${NC}"
echo -e "${BLUE}==================================================================${NC}"

# Check for root/sudo
if [[ $EUID -ne 0 ]]; then
   echo -e "${RED}[ERROR] This script must be run as root or with sudo.${NC}" 
   exit 1
fi

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="${INSTALL_DIR:-/opt/gws-migration}"

echo -e "\n${YELLOW}Step 1: Installing system packages (Python, Nginx, UFW, Git, imapsync)...${NC}"
apt-get update -y
apt-get install -y python3 python3-pip python3-venv nginx curl git apache2-utils ufw imapsync || \
  apt-get install -y python3 python3-pip python3-venv nginx curl git apache2-utils ufw

echo -e "\n${YELLOW}Step 2: Preparing application directory at ${INSTALL_DIR}...${NC}"
if [ "$APP_DIR" != "$INSTALL_DIR" ]; then
    mkdir -p "$INSTALL_DIR"
    cp -r "$APP_DIR"/* "$INSTALL_DIR"/
    cd "$INSTALL_DIR"
else
    cd "$APP_DIR"
fi

# Ensure necessary runtime directories exist
mkdir -p credentials logs reports

# Ensure .env exists with a strong random ADMIN_TOKEN
if [ ! -f ".env" ] && [ -f ".env.example" ]; then
    echo "Creating .env from .env.example..."
    cp .env.example .env
    RAND_TOKEN="adm_$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
    sed -i "s|^ADMIN_TOKEN=.*|ADMIN_TOKEN=${RAND_TOKEN}|" .env || true
    echo -e "${GREEN}Generated secure random ADMIN_TOKEN in ${INSTALL_DIR}/.env${NC}"
fi

echo -e "\n${YELLOW}Step 3: Setting up Python virtual environment & dependencies...${NC}"
if [ ! -d ".venv" ]; then
    python3 -m venv .venv
fi
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

echo -e "\n${YELLOW}Step 4: Configuring systemd service...${NC}"
cat <<EOF > /etc/systemd/system/gws-migration.service
[Unit]
Description=Google Workspace Migration Console Web Service
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=${INSTALL_DIR}
Environment="PATH=${INSTALL_DIR}/.venv/bin:/usr/local/bin:/usr/bin:/bin"
ExecStart=${INSTALL_DIR}/.venv/bin/python cli.py serve --host 127.0.0.1 --port 8080
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal
LimitNOFILE=65535

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable gws-migration.service
systemctl restart gws-migration.service

echo -e "\n${YELLOW}Step 5: Configuring Nginx reverse proxy...${NC}"
cp nginx.conf /etc/nginx/sites-available/gws-migration
ln -sf /etc/nginx/sites-available/gws-migration /etc/nginx/sites-enabled/gws-migration

# Remove default site if present
if [ -f /etc/nginx/sites-enabled/default ]; then
    rm -f /etc/nginx/sites-enabled/default
fi

# Test Nginx configuration
nginx -t
systemctl reload nginx

echo -e "\n${YELLOW}Step 6: Configuring Firewall (UFW)...${NC}"
if ufw status | grep -q "Status: active"; then
    ufw allow 'Nginx Full' || (ufw allow 80/tcp && ufw allow 443/tcp)
    echo -e "${GREEN}Firewall ports 80 and 443 opened.${NC}"
else
    echo -e "${BLUE}UFW is inactive. If you enable it, run: ufw allow 'Nginx Full'${NC}"
fi

# Get Public IP
PUBLIC_IP=$(curl -s -4 https://ifconfig.me || curl -s -4 https://api.ipify.org || echo "YOUR_VPS_PUBLIC_IP")

echo -e "\n${GREEN}==================================================================${NC}"
echo -e "${GREEN}  DEPLOYMENT SUCCESSFUL!                                          ${NC}"
echo -e "${GREEN}==================================================================${NC}"
echo -e "Your Web Console is now live and running behind Nginx at:"
echo -e "👉  ${BLUE}http://${PUBLIC_IP}/${NC}"
echo -e ""
echo -e "Useful management commands on VPS:"
echo -e "  - Check Web Service Status: ${YELLOW}systemctl status gws-migration${NC}"
echo -e "  - View Live Application Logs: ${YELLOW}journalctl -u gws-migration -f${NC}"
echo -e "  - Restart Web Service: ${YELLOW}systemctl restart gws-migration${NC}"
echo -e "  - Reload Nginx: ${YELLOW}systemctl reload nginx${NC}"
echo -e ""
echo -e "To secure with Free SSL (HTTPS), run:"
echo -e "  ${YELLOW}apt-get install -y certbot python3-certbot-nginx${NC}"
echo -e "  ${YELLOW}certbot --nginx -d yourdomain.com${NC}"
echo -e "${GREEN}==================================================================${NC}"
