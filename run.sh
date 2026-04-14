#!/usr/bin/env bash
#
# Run the AI Ebook Reader container.
#
# Bind mounts:
#   ./data       -> persists the SQLite database and uploaded books
#   ./frontend   -> serves frontend files (editable without rebuild)
#   GCP creds    -> read-only mount for Vertex AI authentication
#
# Port binding:
#   0.0.0.0:8899 -> container port 8899
#
# Usage:
#   ./run.sh          Start the container (detached)
#   ./run.sh --build  Rebuild the image first, then start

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
ADC_FILE="${HOME}/.config/gcloud/application_default_credentials.json"

if [[ ! -f "${ADC_FILE}" ]]; then
    echo "WARNING: GCP credentials not found at ${ADC_FILE}"
    echo "Run 'gcloud auth application-default login' to set up credentials."
    echo "AI summary and chat features will not work without credentials."
fi

# Build credential mount arguments only when the ADC file actually exists.
# Without this guard the container would crash on a missing bind-mount source.
ADC_ARGS=()
if [[ -f "${ADC_FILE}" ]]; then
    ADC_ARGS+=(
        -v "${ADC_FILE}:/opt/ai-reader/adc.json:ro,Z"
        -e GOOGLE_APPLICATION_CREDENTIALS=/opt/ai-reader/adc.json
    )
fi

echo "Starting AI Ebook Reader..."
podman run -d \
    --name "${CONTAINER_NAME}" \
    --restart unless-stopped \
    --userns=keep-id \
    -p 0.0.0.0:8899:8899 \
    -v "${SCRIPT_DIR}/data:/opt/ai-reader/data:Z" \
    -v "${SCRIPT_DIR}/frontend:/opt/ai-reader/frontend:Z" \
    "${ADC_ARGS[@]}" \
    -e ANTHROPIC_VERTEX_PROJECT_ID \
    -e CLOUD_ML_REGION \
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
