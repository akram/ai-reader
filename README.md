# AI Ebook Reader

A self-hosted, AI-powered ebook reader that provides per-page summaries and an interactive chat companion for your books. Runs in a container, uses Claude via Google Cloud Vertex AI (or a direct Anthropic API key).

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
- One of the following for AI features:
  - **Vertex AI**: A Google Cloud project with Claude API access via Vertex AI
  - **Direct API**: An Anthropic API key

## Quick Start

### 1. Clone and configure

```bash
git clone <repo-url> && cd ai-reader
```

### 2. Set up AI credentials

**Option A: Anthropic API key (simplest)**

```bash
export ANTHROPIC_API_KEY=...
```

**Option B: Google Cloud Vertex AI**

```bash
gcloud auth application-default login
export ANTHROPIC_VERTEX_PROJECT_ID=
export CLOUD_ML_REGION=
```

### 3. Run

```bash
AUTH_USERNAME=myuser AUTH_PASSWORD=mypass ./run.sh --build
```

The app will be available at `http://localhost:8899`.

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

