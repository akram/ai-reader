# AI Ebook Reader

A self-hosted, AI-powered ebook reader that provides per-page summaries and an interactive chat companion for your books. Runs in a container with flexible AI provider support: Anthropic Claude (Vertex AI or direct API), OpenAI-compatible APIs, or local models via Ollama.

Supports EPUB and PDF formats.

## Features

- **Per-page AI summaries** with multimodal support (extracts and sends images/diagrams from PDF pages to Claude for richer summaries)
- **Interactive chat** about the current chapter, grounded in the actual book text
- **Editable prompts** with CLAUDE.md-style layering: a global prompt that applies to all books, plus per-book additions that are appended automatically
- **Continuous chapter scrolling** for PDFs with automatic adjacent chapter loading
- **Bidirectional scroll sync** between book and summary panes on desktop
- **Keyboard navigation** for both book and summary panes (arrow keys, Page Up/Down, Home/End)
- **Mobile responsive** with tab-based navigation (Book, AI, Chat)
- **Reading position persistence** across sessions and devices
- **HTTP basic auth** for access control

## Requirements

- [Podman](https://podman.io/) (or Docker)
- One of the following AI providers:
  - **Anthropic Vertex AI**: A Google Cloud project with Claude API access
  - **Anthropic Direct**: An Anthropic API key
  - **OpenAI**: An OpenAI API key
  - **Ollama**: Local installation (no API key needed)
  - **Other OpenAI-compatible APIs**: Azure OpenAI, etc.

## Quick Start

### Super Quick (Local with Ollama)

```bash
# Install Ollama from https://ollama.ai/ then:
make local
```

That's it! The app will:
- ✅ Auto-install Python dependencies
- ✅ Check if the model exists
- ✅ Offer to download it if not found
- ✅ Start the server at `http://localhost:8899`

**Recommended models:**
- `qwen2.5:14b` - Best quality for text (16GB RAM)
- `qwen2.5:7b` - Good balance (8GB RAM)
- `llava-llama3` - Best with PDF diagrams/images (vision support)
- `llama3.2:3b` - Fastest (4GB RAM)

**Example with specific model:**
```bash
OLLAMA_MODEL=llava-llama3 make local
# If not installed, you'll be prompted to download it
```

---

### Standard Setup (Container or Custom Config)

### 1. Clone and configure

```bash
git clone <repo-url> && cd ai-reader
cp .env.example .env
# Edit .env with your AI provider settings
```

### 2. Set up AI credentials

Choose one provider configuration:

**Option A: Ollama (local, no API key needed)**

```bash
# Install Ollama: https://ollama.ai/
ollama pull llama3.2  # or llava for vision support
export AI_PROVIDER=openai
export OPENAI_MODEL=llama3.2

# On Linux with Podman/Docker:
export OPENAI_BASE_URL=http://localhost:11434/v1

# On macOS/Windows with Docker Desktop:
export OPENAI_BASE_URL=http://host.docker.internal:11434/v1
```

> **Note**: When running in a container, the app needs to access Ollama on your host machine. On Linux, `localhost` works. On macOS/Windows with Docker Desktop, use `host.docker.internal` instead. Alternatively, run the server directly with `python server.py` without the container.

**Option B: Anthropic API key**

```bash
export AI_PROVIDER=anthropic
export ANTHROPIC_API_KEY=sk-ant-...
```

**Option C: Anthropic Vertex AI**

```bash
gcloud auth application-default login
export AI_PROVIDER=anthropic-vertex
export ANTHROPIC_VERTEX_PROJECT_ID=your-project-id
export CLOUD_ML_REGION=us-east5
```

**Option D: OpenAI**

```bash
export AI_PROVIDER=openai
export OPENAI_API_KEY=sk-...
export OPENAI_BASE_URL=https://api.openai.com/v1
export OPENAI_MODEL=gpt-4o
```

### 3. Run

```bash
AUTH_USERNAME=myuser AUTH_PASSWORD=mypass ./run.sh --build
```

The app will be available at `http://localhost:8899`.

See `.env.example` for all configuration options.

### Quick Commands (Makefile)

The `Makefile` provides convenient shortcuts:

```bash
# Run locally with Ollama (auto-installs dependencies)
make local

# Use a different model
OLLAMA_MODEL=llava-llama3 make local

# With authentication
AUTH_PASSWORD=mysecret make local

# See all available commands
make help

# Clean up virtual environment
make clean
```

The `make local` command:
- Creates a Python virtual environment if needed
- Installs dependencies automatically
- Configures Ollama with sensible defaults
- Runs the server directly (no container)

## Architecture

The entire app is two files:

| File | Description |
|------|-------------|
| `server.py` | FastAPI backend: book parsing, AI summarization/chat, SQLite database, REST API |
| `frontend/app.js` | Single-page frontend: rendering, scroll sync, prompt editor, all UI logic |

Supporting files:

| File | Description |
|------|-------------|
| `frontend/index.html` | HTML structure (library view, reader view, prompt modal) |
| `frontend/styles.css` | All styles, mobile responsive layout |
| `frontend/pdf.min.js` | pdf.js library bundled locally for mobile compatibility |
| `Containerfile` | Container image definition (Fedora base) |
| `run.sh` | Launch script with bind mounts and environment setup |
| `requirements.txt` | Python dependencies |

## How It Works

1. **Upload** an EPUB or PDF through the library view
2. **Open** a book; the first chapter loads and summaries auto-generate
3. **Scroll** through pages; summaries sync bidirectionally on desktop
4. **Chat** about the chapter using the chat drawer (desktop) or Chat tab (mobile)
5. **Edit prompts** via the Prompt button; changes apply on next generation

### Prompt System

Prompts follow a layered model:

- **Global prompt**: Applies to all books. Editable from the library Settings button or the in-reader Prompt button.
- **Per-book additions**: Appended to the global prompt. Set via the Prompt button while reading a book.

Both summary and chat prompts are independently configurable. Changing prompts does not affect existing summaries; use "Regenerate" to re-generate with the new prompt.

## Troubleshooting

### Checking logs

```bash
podman logs -f ai-reader
```

Look for the startup lines showing which AI provider and model are being used:
```
INFO:     AI Provider: openai
INFO:     Model: llama3.2
```

### Common issues

**"AI service error" when generating summaries**

- **Ollama**: Make sure Ollama is running (`ollama list` to verify)
  - Check the base URL is correct for your platform (see Option A above)
  - Try running without the container: `python server.py` directly

- **Anthropic API**: Verify your API key is valid
  - Test with: `curl https://api.anthropic.com/v1/messages -H "x-api-key: $ANTHROPIC_API_KEY" -H "anthropic-version: 2023-06-01"`

- **Vertex AI**: Ensure credentials are set up
  - Run: `gcloud auth application-default print-access-token` to verify
  - Check project ID and region are correct

**Ollama connection refused from container**

On macOS/Windows, you need to use `host.docker.internal` instead of `localhost`:
```bash
export OPENAI_BASE_URL=http://host.docker.internal:11434/v1
```

On Linux with Podman, you may need to use `--network=host` (edit `run.sh`).

**Images in PDF summaries not working**

- For Anthropic: Images are supported automatically
- For OpenAI: Use a vision model like `gpt-4o` or `gpt-4-vision-preview`
- For Ollama: Use a vision model like `llava` or `bakllava`
  ```bash
  ollama pull llava
  export OPENAI_MODEL=llava
  ```

### Running without Docker

If you prefer to run directly on your host:

```bash
# Install dependencies
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# Set environment variables (see .env.example)
export AI_PROVIDER=openai
export OPENAI_BASE_URL=http://localhost:11434/v1
export OPENAI_MODEL=llama3.2

# Run
python server.py
```

The app will be available at `http://localhost:8899`.
