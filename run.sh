#!/usr/bin/env bash
#
# Run the AI Ebook Reader container.
#
# Bind mounts:
#   ./data       -> persists the SQLite database and uploaded books
#   ./frontend   -> serves frontend files (editable without rebuild)
#   GCP creds    -> read-only mount (only when AI_PROVIDER=anthropic-vertex)
#
# Port binding:
#   0.0.0.0:8899 -> container port 8899
#
# Environment variables:
#   AI_PROVIDER          -> "anthropic-vertex", "anthropic", or "openai"
#   Plus provider-specific vars (see .env.example)
#
# Usage:
#   ./run.sh          Start the container (detached)
#   ./run.sh --build  Rebuild the image first, then start
#
# Examples:
#   # Ollama (local)
#   AI_PROVIDER=openai OPENAI_BASE_URL=http://localhost:11434/v1 OPENAI_MODEL=llama3.2 ./run.sh
#
#   # Anthropic direct API
#   AI_PROVIDER=anthropic ANTHROPIC_API_KEY=sk-ant-... ./run.sh
#
#   # Vertex AI (default)
#   ANTHROPIC_VERTEX_PROJECT_ID=my-project CLOUD_ML_REGION=us-east5 ./run.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE_NAME="ai-reader"
CONTAINER_NAME="ai-reader"

# Rebuild if requested
if [[ "${1:-}" == "--build" ]]; then
    echo "Building image..."
    podman build -t "${IMAGE_NAME}" "${SCRIPT_DIR}"
fi

# Stop and remove existing container if running
if podman container exists "${CONTAINER_NAME}" 2>/dev/null; then
    echo "Stopping existing container..."
    podman stop "${CONTAINER_NAME}" 2>/dev/null || true
    podman rm "${CONTAINER_NAME}" 2>/dev/null || true
fi

# Ensure host directories exist
mkdir -p "${SCRIPT_DIR}/data/books"
mkdir -p "${SCRIPT_DIR}/frontend"

# GCP Application Default Credentials file for Vertex AI authentication.
# Only this single file is mounted (read-only), not the entire gcloud config dir.
# The file contains a refresh token so the SDK can renew access automatically.
# Only needed when AI_PROVIDER=anthropic-vertex.
ADC_FILE="${HOME}/.config/gcloud/application_default_credentials.json"

# Build credential mount arguments only when the ADC file actually exists.
# Without this guard the container would crash on a missing bind-mount source.
ADC_ARGS=()
if [[ -f "${ADC_FILE}" ]] && [[ "${AI_PROVIDER:-anthropic-vertex}" == "anthropic-vertex" ]]; then
    ADC_ARGS+=(
        -v "${ADC_FILE}:/opt/ai-reader/adc.json:ro,Z"
        -e GOOGLE_APPLICATION_CREDENTIALS=/opt/ai-reader/adc.json
    )
    echo "Mounting GCP credentials for Vertex AI"
elif [[ "${AI_PROVIDER:-anthropic-vertex}" == "anthropic-vertex" ]] && [[ ! -f "${ADC_FILE}" ]]; then
    echo "WARNING: GCP credentials not found at ${ADC_FILE}"
    echo "Run 'gcloud auth application-default login' to set up credentials."
    echo "AI summary and chat features will not work without credentials."
fi

echo "Starting AI Ebook Reader..."
echo "AI Provider: ${AI_PROVIDER:-anthropic-vertex}"
podman run -d \
    --name "${CONTAINER_NAME}" \
    --restart unless-stopped \
    --userns=keep-id \
    -p 0.0.0.0:8899:8899 \
    -v "${SCRIPT_DIR}/data:/opt/ai-reader/data:Z" \
    -v "${SCRIPT_DIR}/frontend:/opt/ai-reader/frontend:Z" \
    "${ADC_ARGS[@]}" \
    -e AI_PROVIDER="${AI_PROVIDER:-}" \
    -e AI_MODEL="${AI_MODEL:-}" \
    -e ANTHROPIC_VERTEX_PROJECT_ID="${ANTHROPIC_VERTEX_PROJECT_ID:-}" \
    -e CLOUD_ML_REGION="${CLOUD_ML_REGION:-}" \
    -e ANTHROPIC_API_KEY="${ANTHROPIC_API_KEY:-}" \
    -e OPENAI_API_KEY="${OPENAI_API_KEY:-}" \
    -e OPENAI_BASE_URL="${OPENAI_BASE_URL:-}" \
    -e OPENAI_MODEL="${OPENAI_MODEL:-}" \
    -e AUTH_USERNAME="${AUTH_USERNAME:-}" \
    -e AUTH_PASSWORD="${AUTH_PASSWORD:-}" \
    "${IMAGE_NAME}"

echo ""
echo "Container started. Access at: http://0.0.0.0:8899"
if [[ -n "${AUTH_PASSWORD:-}" ]]; then
    echo "Auth enabled (username: ${AUTH_USERNAME})"
else
    echo "Auth disabled. Set AUTH_PASSWORD to enable: AUTH_PASSWORD=yourpass ./run.sh"
fi
echo ""
echo "Useful commands:"
echo "  podman logs -f ${CONTAINER_NAME}    # follow logs"
echo "  podman stop ${CONTAINER_NAME}       # stop"
echo "  podman rm ${CONTAINER_NAME}         # remove"
