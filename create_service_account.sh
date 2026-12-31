#!/usr/bin/env bash
# ==============================================================================
# Google Cloud Service Account Auto-Provisioning & Key Downloader
# Creates a GCP project (or uses existing), enables required Workspace APIs,
# creates a service account, generates credentials/service_account.json,
# and outputs the exact Client ID and Scopes for Domain-Wide Delegation.
# ==============================================================================

set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
NC='\033[0m'

echo -e "${BLUE}==================================================================${NC}"
echo -e "${BLUE}  Google Cloud Service Account Auto-Downloader for Migration      ${NC}"
echo -e "${BLUE}==================================================================${NC}"

# Check for gcloud CLI
if ! command -v gcloud &> /dev/null; then
    echo -e "${RED}[ERROR] 'gcloud' CLI is not found.${NC}"
    echo -e "Please install gcloud CLI or upload an existing Service Account JSON in the Web UI."
    exit 1
fi

# Ensure logged in
echo -e "${YELLOW}Checking Google Cloud authentication...${NC}"
if ! gcloud auth print-access-token &> /dev/null; then
    echo -e "${YELLOW}Please log in to Google Cloud:${NC}"
    gcloud auth login
fi

# Prompt or generate Project ID
RANDOM_SUFFIX=$((1000 + RANDOM % 9000))
DEFAULT_PROJECT_ID="gws-migration-${RANDOM_SUFFIX}"

read -r -p "Enter GCP Project ID to create/use [Default: ${DEFAULT_PROJECT_ID}]: " PROJECT_ID
PROJECT_ID=${PROJECT_ID:-$DEFAULT_PROJECT_ID}

echo -e "\n${YELLOW}Setting project ${PROJECT_ID}...${NC}"
if ! gcloud projects describe "$PROJECT_ID" &> /dev/null; then
    echo -e "Creating new Google Cloud project: ${PROJECT_ID}..."
    gcloud projects create "$PROJECT_ID" --name="GWS Migration Suite"
fi
gcloud config set project "$PROJECT_ID"

echo -e "\n${YELLOW}Enabling required Google Workspace APIs...${NC}"
gcloud services enable \
    gmail.googleapis.com \
    drive.googleapis.com \
    people.googleapis.com \
    calendar-json.googleapis.com \
    chat.googleapis.com \
    admin.googleapis.com

SA_NAME="gws-migrator-sa"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

echo -e "\n${YELLOW}Checking Service Account: ${SA_EMAIL}...${NC}"
if ! gcloud iam service-accounts describe "$SA_EMAIL" &> /dev/null; then
    echo -e "Creating service account ${SA_NAME}..."
    gcloud iam service-accounts create "$SA_NAME" \
        --description="Service account for Google Workspace cross-domain migration" \
        --display-name="GWS Migrator SA"
fi

# Create directory
mkdir -p credentials

KEY_FILE="credentials/service_account.json"
echo -e "\n${YELLOW}Generating and downloading Service Account Key to ${KEY_FILE}...${NC}"
gcloud iam service-accounts keys create "$KEY_FILE" \
    --iam-account="$SA_EMAIL"

# Retrieve Client ID (Numeric ID)
CLIENT_ID=$(gcloud iam service-accounts describe "$SA_EMAIL" --format='value(uniqueId)')

# Scopes string
SCOPES="https://mail.google.com/,https://www.googleapis.com/auth/drive,https://www.googleapis.com/auth/contacts,https://www.googleapis.com/auth/contacts.other.readonly,https://www.googleapis.com/auth/calendar,https://www.googleapis.com/auth/chat.import,https://www.googleapis.com/auth/chat.spaces.readonly,https://www.googleapis.com/auth/chat.messages.readonly,https://www.googleapis.com/auth/chat.memberships.readonly,https://www.googleapis.com/auth/chat.memberships,https://www.googleapis.com/auth/admin.directory.user,https://www.googleapis.com/auth/admin.directory.group"

# Update config.yaml
if command -v python3 &> /dev/null; then
    python3 -c "
import yaml
with open('config.yaml', 'r') as f:
    cfg = yaml.safe_load(f) or {}
cfg.setdefault('credentials', {})['source_service_account_path'] = 'credentials/service_account.json'
cfg['credentials']['dest_service_account_path'] = 'credentials/service_account.json'
with open('config.yaml', 'w') as f:
    yaml.safe_dump(cfg, f, default_flow_style=False, sort_keys=False)
"
fi

echo -e "\n${GREEN}==================================================================${NC}"
echo -e "${GREEN}  SERVICE ACCOUNT KEY DOWNLOADED SUCCESSFULLY!                    ${NC}"
echo -e "${GREEN}==================================================================${NC}"
echo -e "Key saved to: ${BLUE}${KEY_FILE}${NC}"
echo -e ""
echo -e "👉  ${YELLOW}CLIENT ID (Numeric ID):${NC}  ${GREEN}${CLIENT_ID}${NC}"
echo -e "👉  ${YELLOW}OAUTH SCOPES:${NC}"
echo -e "    ${BLUE}${SCOPES}${NC}"
echo -e ""
echo -e "Next Step (Takes 60 seconds):"
echo -e "1. Open Google Admin Console (admin.google.com) for BOTH tenants."
echo -e "2. Go to: Security > Access and data control > API controls > Manage Domain-wide Delegation"
echo -e "3. Click 'Add new' and paste the CLIENT ID and SCOPES above."
echo -e "4. Open your Web UI and start the migration!"
echo -e "${GREEN}==================================================================${NC}"
