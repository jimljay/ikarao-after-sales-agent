#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
PROJECT_ID="${PROJECT_ID:?Please set PROJECT_ID}"
REGION="${REGION:-asia-east1}"
SERVICE_NAME="${SERVICE_NAME:-ikarao-after-sales-agent}"
# Durable workers require Firestore and CPU outside request handling.
# A minimum instance has ongoing cost; this script is never run automatically.
"${PYTHON:-python3}" scripts/check_firestore_indexes.py --project "${PROJECT_ID}"
"${PYTHON:-python3}" scripts/stage_structured_kb.py
gcloud run deploy "${SERVICE_NAME}" \
  --project "${PROJECT_ID}" --region "${REGION}" --source . \
  --no-allow-unauthenticated --no-cpu-throttling \
  --memory 1Gi --timeout 300 --min-instances 1 --max-instances 3 \
  --set-env-vars "SUPPORT_EMAIL=support@ikarao.com,LLM_PROVIDER=${LLM_PROVIDER:-deepseek},LLM_MODEL=${LLM_MODEL:-deepseek-chat},LLM_BASE_URL=${LLM_BASE_URL:-https://api.deepseek.com},LINGXING_MCP_AUTH_HEADER=X-Mcp-Key,LINGXING_MCP_READONLY_GUARD=true,STATE_BACKEND=firestore,WORKER_ENABLED=true,PUBSUB_AUDIENCE=${PUBSUB_AUDIENCE:-},PUBSUB_SERVICE_ACCOUNT=${PUBSUB_SERVICE_ACCOUNT:-},PUBSUB_SUBSCRIPTION=${PUBSUB_SUBSCRIPTION:-}" \
  --set-secrets "LLM_API_KEY=LLM_API_KEY:latest,GMAIL_CLIENT_ID=GMAIL_CLIENT_ID:latest,GMAIL_CLIENT_SECRET=GMAIL_CLIENT_SECRET:latest,GMAIL_REFRESH_TOKEN=GMAIL_REFRESH_TOKEN:latest,LINGXING_MCP_URL=LINGXING_MCP_URL:latest,LINGXING_MCP_KEY=LINGXING_MCP_KEY:latest,CRON_SHARED_SECRET=CRON_SHARED_SECRET:latest"
echo 'Deployment complete. Configure Scheduler with POST body {"dry_run":false,"max_threads":5} and X-Cron-Secret.'
