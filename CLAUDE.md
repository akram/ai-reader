# AI Ebook Reader - Technical Guide

This document describes the architecture, design decisions, and implementation
details of the AI Ebook Reader. It is intended for contributors and AI coding
assistants working on the codebase.

## Project Structure

```
server.py              # FastAPI backend: parsing, AI, database, REST API
frontend/app.js        # Single-page frontend: all UI and interaction logic
frontend/index.html    # HTML structure (library view, reader view, modals)
frontend/styles.css    # All styles, responsive layout
frontend/pdf.min.js    # pdf.js library (bundled locally)
frontend/pdf.worker.min.js
Containerfile          # Container image definition
run.sh                 # Launch script with bind mounts and env setup
requirements.txt       # Python dependencies
```

The app is deliberately kept to two main code files (server.py and app.js).
No build step, no bundler, no frontend framework.

## Tech Stack

- **Backend**: FastAPI, aiosqlite (async SQLite), uvicorn
- **Book parsing**: ebooklib (EPUB), PyMuPDF/fitz (PDF), BeautifulSoup (HTML extraction)
- **AI**: Multi-provider support via unified client wrapper
  - Anthropic Claude (Vertex AI or direct API)
  - OpenAI-compatible APIs (OpenAI, Azure OpenAI, etc.)
  - Ollama (local models)
- **Frontend**: Vanilla JavaScript, pdf.js for PDF rendering
- **Container**: Podman (or Docker), Fedora base image with Python venv
- **Auth**: HTTP Basic Auth with timing-safe comparison

## Database

SQLite database at `data/reader.db`. Schema defined in `SCHEMA_SQL` constant,
migrations applied in `init_db()` using `PRAGMA table_info()` to detect
missing columns.

### Tables

**books**: Book metadata (title, author, format, filepath, chapter/page counts).
Columns `summary_prompt` and `chat_prompt` (both nullable) store per-book
prompt additions. NULL means "use global default."

**chapters**: One row per chapter. Stores `chapter_index` (0-based),
`content_html` (raw XHTML for EPUB), and `content_text` (plain text).

**chunks**: Granular content units within chapters. For EPUB, each chunk is a
paragraph (`chunk_type='paragraph'`). For PDF, each chunk is a page
(`chunk_type='page'`). The `page_number` column stores the 1-based global page
number for PDFs. `content_html` holds structured text (with heading detection)
for PDFs, raw HTML for EPUBs.

**settings**: Key-value store for global prompts (`summary_prompt`,
`chat_prompt`). Seeded with defaults on first run via `INSERT OR IGNORE`.

**summaries**: Cached AI summaries keyed by `(book_id, chapter_index,
chunk_index)` with a UNIQUE constraint. Uses `INSERT OR REPLACE` so
regeneration overwrites existing entries.

**reading_position**: One row per book. Stores `chapter_index` and
`scroll_position` (percentage 0-100).

**chat_history**: Messages scoped to `(book_id, chapter_index)`. Each row has
`role` (user/assistant) and `content`.

### Migration Pattern

```python
cursor = await db.execute("PRAGMA table_info(table_name)")
columns = {row[1] for row in await cursor.fetchall()}
if "new_column" not in columns:
    await db.execute("ALTER TABLE table_name ADD COLUMN new_column TYPE DEFAULT ...")
```

Always use this pattern when adding columns. Tables use `CREATE TABLE IF NOT EXISTS`.

## Backend Architecture (server.py)

### Startup Sequence

1. Load `.env` via python-dotenv
2. Create `data/books/` directories
3. Initialize unified AI client based on `AI_PROVIDER` environment variable
4. FastAPI app created with async lifespan manager
5. Lifespan opens SQLite connection, runs `init_db()`, yields, closes on shutdown
6. Auth middleware registered if `AUTH_PASSWORD` is set
7. Static files mounted at `/static`
8. uvicorn serves on `0.0.0.0:8899`

### AI Client

The `UnifiedAIClient` wrapper provides a consistent interface across three
provider types:

**Anthropic Vertex AI** (`AI_PROVIDER=anthropic-vertex`, default):
- Requires: `ANTHROPIC_VERTEX_PROJECT_ID`, `CLOUD_ML_REGION`
- Uses `AsyncAnthropicVertex` client
- Model specified via `AI_MODEL` (default: `claude-opus-4-6`)

**Anthropic Direct API** (`AI_PROVIDER=anthropic`):
- Requires: `ANTHROPIC_API_KEY`
- Uses `AsyncAnthropic` client
- Model specified via `AI_MODEL` (default: `claude-opus-4-6`)

**OpenAI-compatible APIs** (`AI_PROVIDER=openai`):
- Includes: OpenAI, Azure OpenAI, Ollama, and other compatible endpoints
- Requires: `OPENAI_BASE_URL`, `OPENAI_MODEL`
- Optional: `OPENAI_API_KEY` (not needed for Ollama)
- Default base URL: `http://localhost:11434/v1` (Ollama)
- Default model: `llama3.2`

All providers support async streaming via `stream_completion()`. Multimodal
content (images extracted from PDFs) is automatically converted to the
appropriate format for each provider. For OpenAI-compatible APIs, image support
depends on whether the model has vision capabilities (e.g., `llava` for Ollama,
`gpt-4o` for OpenAI).

### Book Parsing

**EPUB** (`parse_epub()`):
- Flattens TOC entries via `_flatten_epub_toc()`
- Maps TOC entries to spine files to determine chapter boundaries
- Merges consecutive spine items between TOC entries into single chapters
- Extracts content blocks via BeautifulSoup: `<p>`, `<pre>`, `<blockquote>`,
  `<li>`, `<figure>`, `<table>`
- Each block becomes a chunk (paragraph-level granularity)

**PDF** (`parse_pdf()`):
- Reads TOC via PyMuPDF `doc.get_toc()`
- Adaptive TOC level selection (`_select_toc_level()`): picks the deepest
  heading level that yields 5-80 chapters
- Each chapter spans pages from one TOC entry to the next
- Fallback: if no TOC, the entire PDF is one chapter
- Text extraction includes heading detection (text >1.2x body font size gets
  `## ` prefix in structured text)
- Each page becomes a chunk (page-level granularity)

### Summary System

**Concurrency**: `SUMMARY_CONCURRENCY = 5` controls max parallel API calls via
`asyncio.Semaphore`.

**Multimodal image extraction** (`_extract_page_images()`): For PDF pages,
extracts embedded images via PyMuPDF, converts to RGB PNG, base64-encodes them,
and sends as Anthropic multimodal content blocks alongside the text. Images
smaller than 50px are skipped. CMYK and alpha images are converted to RGB.

**Three summarization endpoints**:
1. `POST .../summarize` - Batch generation, returns all at once
2. `GET .../summarize/stream` - SSE streaming, one chunk at a time
3. `GET .../summarize-all/stream` - SSE streaming across ALL chapters

All three resolve the effective prompt (global + per-book additions), open the
PDF once if needed for image extraction, and use `INSERT OR REPLACE` for caching.

**SSE event format**: `data: {JSON}\n\n` with fields like `chunk_index`,
`summary_text`, `from_cache`, `overall_completed`, `overall_total`. Final
event is `{"done": true}`.

### Prompt System

**Resolution** (`_resolve_prompt()`):
1. Load global prompt from `settings` table (fall back to hardcoded constant)
2. Load per-book additions from `books.summary_prompt` or `books.chat_prompt`
3. If per-book additions exist, append them to global prompt with `\n\n`
4. Return the combined prompt

Both summary and chat prompts follow this layered model independently.

### Chat System

- System prompt includes: chat rules (global + per-book), full book TOC
  (all chapter titles), and the current chapter's full text
- Conversation history scoped to `(book_id, chapter_index)`
- All prior messages loaded and sent as context
- Both user and assistant messages stored after each exchange

### Auth

- Enabled when `AUTH_PASSWORD` environment variable is set
- Middleware checks `Authorization: Basic ...` header
- Uses `secrets.compare_digest()` for timing-safe comparison of both
  username and password
- Returns 401 with `WWW-Authenticate` header on failure

### API Endpoints

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/` | Serve index.html |
| POST | `/api/books/upload` | Upload and parse EPUB/PDF |
| GET | `/api/books` | List all books |
| GET | `/api/books/{id}` | Book metadata |
| DELETE | `/api/books/{id}` | Delete book and file |
| GET | `/api/books/{id}/file` | Serve raw book file (for pdf.js) |
| GET | `/api/books/{id}/resource/{path}` | Serve EPUB internal resource (images, CSS) |
| GET | `/api/books/{id}/chapters` | List chapter titles |
| GET | `/api/books/{id}/chapters/{idx}/content` | Chapter HTML/text content |
| GET | `/api/books/{id}/chapters/{idx}/chunks` | Chapter chunks with metadata |
| GET | `/api/books/{id}/chapters/{idx}/summaries` | Cached summaries |
| POST | `/api/books/{id}/chapters/{idx}/summarize` | Generate summaries (batch) |
| GET | `/api/books/{id}/chapters/{idx}/summarize/stream` | Generate summaries (SSE) |
| DELETE | `/api/books/{id}/chapters/{idx}/summaries` | Delete chapter summaries |
| DELETE | `/api/books/{id}/summaries` | Delete all book summaries |
| GET | `/api/books/{id}/summary-status` | Per-chapter summary progress |
| GET | `/api/books/{id}/summarize-all/stream` | Generate all summaries (SSE) |
| GET | `/api/settings/prompts` | Get global prompts |
| PUT | `/api/settings/prompts` | Update global prompts |
| GET | `/api/books/{id}/prompts` | Get book-specific prompts |
| PUT | `/api/books/{id}/prompts` | Update book-specific prompts |
| GET | `/api/books/{id}/position` | Get reading position |
| PUT | `/api/books/{id}/position` | Save reading position |
| POST | `/api/books/{id}/chat` | Send chat message |
| GET | `/api/books/{id}/chat/{idx}` | Get chat history for chapter |

## Frontend Architecture (app.js)

### State Management

Single `state` object holds all application state:

- `currentBook`, `currentChapter`: active book and chapter
- `chapters`, `chunks`, `summaries`: data for current view
- `pdfDoc`: cached pdf.js document instance
- `activeChunkIndices`: Set of chunk indices currently visible in viewport
- `loadedChapters`: Set of chapter indices with content in the DOM
- `isLoadingNextChapter`, `isLoadingPrevChapter`: concurrency guards
- `scrollSentinelObserver`: IntersectionObserver for auto-loading
- `chapterSwitchId`: monotonic counter for race condition prevention
- `chapterEvtSource`: active EventSource for per-chapter summary generation
- `isGeneratingAll`, `generateAllEvtSource`: generate-all state

All DOM references cached in a `dom` object at initialization.

### Book Opening Flow

`openBook()` -> `loadChapter()` -> `renderPdfChapter()` or `renderEpubChapter()`

1. Store book metadata, switch to reader view, lock body scroll
2. Fetch chapter list, populate dropdown
3. Restore saved reading position
4. `loadChapter()`: fetch chunks, render content, load cached summaries
   (auto-generate if none exist), load chat history, setup scroll sync
5. For PDFs, proactively load the next chapter after 300ms

### PDF Rendering

- Uses pdf.js (`pdfjsLib.getDocument()`) to load the PDF file
- Document cached in `state.pdfDoc` with a `_bookId` tag for cache invalidation
- `createPdfPageElement()`: shared helper that builds the DOM for a single page
  (container div, page number badge, canvas, page label, click handler).
  Used by `renderPdfChapter()`, `prependPrevPdfChapter()`, and
  `appendNextPdfChapter()` to avoid code duplication.
- Canvas rendering scales to device pixel ratio for sharp text on high-DPI
  displays. Internal resolution is `viewport * dpr`, CSS size is logical
  viewport size.

### EPUB Rendering

- Chunks rendered as divs with injected HTML content
- Image `src` attributes rewritten to point to the
  `/api/books/{id}/resource/{path}` endpoint for serving EPUB-internal resources

### Continuous Chapter Scrolling (PDF)

**Sentinels**: Invisible 1px divs placed at top and bottom of content.
An IntersectionObserver with `rootMargin: '500px'` watches them. When a
sentinel enters the viewport margin, the adjacent chapter loads.

**Appending** (`appendNextPdfChapter()`): Straightforward DOM append. New pages
added to the end, sentinel moved to new bottom.

**Prepending** (`prependPrevPdfChapter()`): Uses anchor-based scroll
restoration to prevent the viewport from jumping:
1. Record `getBoundingClientRect().top` of the first existing chunk
2. Prepend new content to DOM
3. Wait for all canvases to render via `Promise.all()`
4. Measure the new offset of the anchor element
5. Adjust `scrollTop` by the difference

This approach is immune to concurrent DOM changes (unlike `scrollHeight`
difference calculations) because it measures a specific element's position.

**Concurrency guards**: `isLoadingNextChapter` and `isLoadingPrevChapter`
booleans prevent overlapping loads. Both wrapped in try/catch/finally to
ensure flags reset on error.

### Chapter Detection and Race Condition Handling

**`detectVisibleChapter()`**: Probes the DOM at a fixed Y offset to find
which chunk (and therefore which chapter) is visible. If it differs from
`state.currentChapter`, debounces 300ms then calls `switchToChapterSoft()`.

**`switchToChapterSoft()` vs `loadChapter()`**:
- `switchToChapterSoft()`: Soft switch during continuous scrolling. Does NOT
  clear the DOM. Loads chunks and summaries for the new chapter in the
  background, updates the dropdown and chat history.
- `loadChapter()`: Hard switch via dropdown selection. Clears DOM completely,
  resets all state, re-renders from scratch.

**`chapterSwitchId` pattern**: A monotonic counter incremented at the start of
every chapter switch (both soft and hard). Each async operation captures the
current value and checks it after every `await`. If the value has changed,
the operation was superseded and returns early. This prevents stale API
responses from overwriting newer chapter data.

**`chapterEvtSource`**: Tracks the active EventSource for per-chapter summary
generation. Closed and nulled on every chapter switch to prevent summaries
from a previous chapter leaking into the current view.

### Summary Generation

**`generateSummaries()`**:
1. Optionally DELETE cached summaries (for regeneration)
2. Open SSE EventSource to the streaming endpoint
3. Store reference in `state.chapterEvtSource`
4. On each message: check staleness, store summary, append card, update progress
5. On `done` event: close EventSource, reset UI

**`generateAllChapters()`**: Similar pattern but uses the summarize-all
endpoint. Shows a persistent progress bar that remains visible across chapter
switches.

### Bidirectional Scroll Sync

**`activeScrollPane`**: Tracks which pane ('book' or 'summary') the user last
interacted with (via mouseenter and click events). This prevents infinite
scroll loops.

**Book -> Summary**: IntersectionObserver watches all `.chunk` elements.
When chunks enter/exit the viewport, `activeChunkIndices` is updated and
`highlightActiveSummaries()` scrolls to the matching summary card, but only
if `activeScrollPane !== 'summary'`.

**Summary -> Book**: Scroll listener on the summary pane uses
`document.elementFromPoint()` to find the centered summary card, then scrolls
the book pane to the corresponding chunk, but only if
`activeScrollPane === 'summary'`.

### Keyboard Navigation

Arrow keys, Page Up/Down, Home/End scroll the active pane (whichever the user
last clicked or hovered). The scroll amount is 85% of the pane's viewport
height. The passive pane syncs automatically via existing scroll listeners.
Input fields, textareas, and selects are excluded from key capture.

### Mobile Layout

**Tab-based navigation**: Book, AI (summaries), and Chat tabs. Only one pane
visible at a time via `.mobile-active` class.

**Tab sync**: When switching tabs, the app probes the current pane for the
visible chunk index and scrolls the target pane to the same chunk using
`requestAnimationFrame()`.

**Touch events**: `touchmove` and `touchend` listeners supplement the scroll
event for auto-loading chapters, since scroll events can be deferred during
momentum scrolling on some mobile browsers. Multiple timeouts on `touchend`
(200ms, 600ms, 1200ms, 2000ms) check as momentum settles.

**Body scroll lock**: `body.reader-open` class sets `overflow: hidden` to
prevent dual scroll containers. The IntersectionObserver uses `dom.bookPane`
as the root (not the document) so it works correctly in this mode.

### Position Persistence

Scroll position saved as a percentage (0-100) of total scroll height, debounced
at 2 seconds. Triggered by chunk visibility changes and navigation back to
library. Restored on book open via `requestAnimationFrame()` after content
renders.

### Prompt Editor

Modal with two modes:
- **Book mode**: Shows both global and per-book textareas for summary and chat
- **Global mode**: Shows only global textareas (opened from library settings)

Saving always updates global prompts. In book mode, also saves per-book
additions.

### Chat

Messages displayed in a drawer (desktop) or full tab (mobile). User messages
sent via POST with the current chapter index. Typing indicator shown while
waiting. Both messages stored in `state.chatHistory` and rendered immediately.
Chat history is per-chapter and loaded fresh on each chapter switch.

## CSS Architecture (styles.css)

**Custom properties**: 23 design tokens in `:root` for colors, shadows, spacing.
Warm light palette optimized for reading comfort.

**Responsive breakpoint**: Single breakpoint at 900px.
- Desktop (>900px): CSS Grid two-column layout (`1fr 1fr`), both panes visible
- Mobile (<=900px): Single column, tab-based switching, `100dvh` for correct
  viewport height on mobile browsers

**Key conventions**:
- `.chunk`: individual content block (paragraph or page)
- `.summary-card`: individual summary block
- `.pane`: scrollable content panel
- `.mobile-active`: mobile-visible state for panes
- `.reader-open`: body class that locks scroll on mobile

## Container and Deployment (Containerfile, run.sh)

**Bind mounts**:
- `./data` -> `/opt/ai-reader/data`: SQLite database and uploaded books (persisted)
- `./frontend` -> `/opt/ai-reader/frontend`: Static files (editable without rebuild)
- GCP credentials file -> `/opt/ai-reader/adc.json`: Read-only, single file,
  only mounted if it exists

**Environment variables passed through**: `ANTHROPIC_VERTEX_PROJECT_ID`,
`CLOUD_ML_REGION`, `AUTH_USERNAME`, `AUTH_PASSWORD`,
`GOOGLE_APPLICATION_CREDENTIALS`. For direct API usage: `ANTHROPIC_API_KEY`.

**Container options**: Detached mode, auto-restart, rootless user namespace
(`--userns=keep-id`), SELinux labeling (`:Z` flag on mounts).

## Conventions

- **No framework**: Vanilla JS with direct DOM manipulation. Keep it that way.
- **Two main files**: Avoid splitting into modules. server.py is the backend,
  app.js is the frontend.
- **Comments**: Explain the "why", not the "what". Every function and complex
  block should have a purpose comment.
- **Race conditions**: Use the `chapterSwitchId` counter pattern for any new
  async operation that could be superseded by a chapter switch.
- **EventSource lifecycle**: Always track active EventSource references in
  state and close them on chapter switch.
- **Scroll restoration**: When prepending DOM content, use anchor-based
  restoration (measure a reference element before and after), not
  `scrollHeight` difference.
- **PDF page helper**: Use `createPdfPageElement()` for building PDF page DOM
  elements. Do not duplicate that logic.
- **Summaries use INSERT OR REPLACE**: This allows regeneration to work without
  a separate DELETE step, though DELETE endpoints exist for explicit clearing.
- **No personal data**: Do not hardcode regions, project IDs, usernames, paths,
  or any environment-specific values. Use environment variables with empty
  string defaults.
