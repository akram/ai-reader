# AI Ebook Reader - Container Image
#
# Builds a self-contained Python application image with all dependencies
# for the AI-augmented ebook reader backend.
#
# Build:  podman build -t ai-reader .
# Run:    see run.sh

FROM registry.fedoraproject.org/fedora:41

# Install Python and system dependencies required by PyMuPDF and ebooklib/lxml
RUN dnf install -y --setopt=install_weak_deps=False \
        python3 \
        python3-pip \
        gcc \
        python3-devel \
        freetype \
        harfbuzz \
        libjpeg-turbo \
        openjpeg2 \
    && dnf clean all

# Application directory
WORKDIR /opt/ai-reader

# Install Python dependencies first (layer caching: deps change less often than code)
# Use a venv to avoid Fedora's externally-managed-environment restriction on system pip
COPY requirements.txt .
RUN python3 -m venv /opt/ai-reader/venv \
    && /opt/ai-reader/venv/bin/pip install --no-cache-dir -r requirements.txt

# Put the venv Python on PATH so uvicorn and the app use it
ENV PATH="/opt/ai-reader/venv/bin:$PATH"

# Copy application code
COPY server.py .

# Create directories that will be overridden by bind mounts at runtime,
# but need to exist for the static file mount to work during startup
RUN mkdir -p data/books frontend

EXPOSE 8899

# Run uvicorn directly (no reload in production)
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8899", "--log-level", "info"]
