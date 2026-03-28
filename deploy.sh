#!/bin/bash
# deploy.sh — Deploy SlumlordWatch to Firebase Hosting + Cloud Run
# Run from the project root: ./deploy.sh

set -e

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-your-project-id}"
REGION="us-central1"
SERVICE_NAME="slumlordwatch"

echo "=== SlumlordWatch Deploy ==="
echo "Project: $PROJECT_ID"
echo "Region:  $REGION"
echo ""

# --- 1. Build and push container to Cloud Run ---
echo "→ Building and deploying backend to Cloud Run..."
gcloud run deploy "$SERVICE_NAME" \
  --source . \
  --project "$PROJECT_ID" \
  --region "$REGION" \
  --allow-unauthenticated \
  --set-env-vars "GOOGLE_API_KEY=${GOOGLE_API_KEY}" \
  --memory 512Mi \
  --cpu 1 \
  --timeout 600 \
  --concurrency 10 \
  --min-instances 0 \
  --max-instances 3

# Get the Cloud Run URL
BACKEND_URL=$(gcloud run services describe "$SERVICE_NAME" \
  --project "$PROJECT_ID" \
  --region "$REGION" \
  --format 'value(status.url)')

echo ""
echo "→ Backend URL: $BACKEND_URL"

# --- 2. Update frontend WS URL for production ---
WS_URL="${BACKEND_URL/https/wss}/ws"
echo "→ WebSocket URL: $WS_URL"

# Inject production WS URL into app.js
sed -i.bak "s|const host = location.hostname === 'localhost' ? 'localhost:8080' : location.host;|const host = '${BACKEND_URL#https://}';|g" frontend/app.js

# --- 3. Deploy frontend to Firebase Hosting ---
echo ""
echo "→ Deploying frontend to Firebase Hosting..."
firebase deploy --only hosting --project "$PROJECT_ID"

# Restore app.js for local dev
mv frontend/app.js.bak frontend/app.js

echo ""
echo "✓ Deployment complete!"
echo "  Frontend: https://${PROJECT_ID}.web.app"
echo "  Backend:  $BACKEND_URL"
