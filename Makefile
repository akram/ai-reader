.PHONY: help local install run container clean

# Default target shows help
help:
	@echo "AI Ebook Reader - Make targets"
	@echo ""
	@echo "  make local       Run locally with Ollama (one-liner setup)"
	@echo "                   • Auto-installs dependencies"
	@echo "                   • Checks if model exists"
	@echo "                   • Offers to download missing models"
	@echo "  make install     Create venv and install dependencies"
	@echo "  make run         Run server (assumes venv exists)"
	@echo "  make container   Build and run in container"
	@echo "  make clean       Remove venv and cached files"
	@echo ""
	@echo "Environment variables (set before running):"
	@echo "  OLLAMA_MODEL     Model to use (default: qwen2.5:14b)"
	@echo "  AUTH_USERNAME    HTTP basic auth username (optional)"
	@echo "  AUTH_PASSWORD    HTTP basic auth password (optional)"
	@echo ""
	@echo "Examples:"
	@echo "  make local                              # Use default model"
	@echo "  OLLAMA_MODEL=llava-llama3 make local    # Use vision model"
	@echo "  AUTH_PASSWORD=secret make local         # Enable auth"
	@echo ""
	@echo "To see your installed Ollama models:"
	@echo "  ollama list"

# Run locally with Ollama (auto-install if needed)
local: venv/bin/activate
	@MODEL=$${OLLAMA_MODEL:-qwen2.5:14b}; \
	echo "Starting AI Ebook Reader with Ollama..."; \
	echo "Model: $$MODEL"; \
	echo "Auth: $${AUTH_PASSWORD:+enabled}$${AUTH_PASSWORD:-disabled}"; \
	echo ""; \
	if ! curl -s http://localhost:11434/api/tags >/dev/null 2>&1; then \
		echo "❌ Error: Ollama doesn't seem to be running at http://localhost:11434"; \
		echo "   Start it with: ollama serve"; \
		echo "   Or install from: https://ollama.ai/"; \
		echo ""; \
		exit 1; \
	fi; \
	if ! ollama list | grep -q "^$$MODEL"; then \
		echo "⚠️  Model '$$MODEL' not found locally."; \
		echo ""; \
		echo "Available models:"; \
		ollama list | tail -n +2 | awk '{print "  - " $$1}'; \
		echo ""; \
		read -p "Download $$MODEL now? [y/N] " -n 1 -r; \
		echo ""; \
		if [[ $$REPLY =~ ^[Yy]$$ ]]; then \
			echo "Downloading $$MODEL..."; \
			ollama pull $$MODEL || exit 1; \
			echo "✓ Download complete"; \
			echo ""; \
		else \
			echo ""; \
			echo "To use a different model, run:"; \
			echo "  OLLAMA_MODEL=<model-name> make local"; \
			echo ""; \
			exit 1; \
		fi; \
	fi; \
	echo "Starting server at http://localhost:8899"; \
	echo "Press Ctrl+C to stop"; \
	echo ""; \
	. venv/bin/activate && \
		AI_PROVIDER=openai \
		OPENAI_API_KEY=not-needed \
		OPENAI_BASE_URL=http://localhost:11434/v1 \
		OPENAI_MODEL=$$MODEL \
		AUTH_USERNAME=$${AUTH_USERNAME:-} \
		AUTH_PASSWORD=$${AUTH_PASSWORD:-} \
		python server.py

# Create venv and install dependencies
install: venv/bin/activate

venv/bin/activate: requirements.txt
	@echo "Creating virtual environment..."
	@test -d venv || python3 -m venv venv
	@echo "Installing dependencies..."
	@. venv/bin/activate && pip install --upgrade pip && pip install -r requirements.txt
	@touch venv/bin/activate
	@echo ""
	@echo "✓ Installation complete"
	@echo ""

# Run server (assumes venv exists and env vars are set)
run: venv/bin/activate
	@. venv/bin/activate && python server.py

# Build and run container
container:
	@echo "Building and running container..."
	@./run.sh --build

# Clean up
clean:
	@echo "Cleaning up..."
	@rm -rf venv
	@find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	@find . -type f -name "*.pyc" -delete 2>/dev/null || true
	@echo "✓ Cleaned"
