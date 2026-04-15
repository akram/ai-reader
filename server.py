"""
AI-Powered Ebook Reader - Backend Server

FastAPI application that serves as the backend for an AI-augmented ebook reader.
Handles book uploads (EPUB/PDF), parsing, chapter/chunk extraction, and provides
REST endpoints for the frontend. AI features (summaries, chat) support multiple
providers: Anthropic (Vertex AI or direct API), OpenAI-compatible APIs, and Ollama.

Listens on 0.0.0.0:8899.
"""

import os
import uuid
import asyncio
import base64
import logging
import secrets
from pathlib import Path
from contextlib import asynccontextmanager
import json
from typing import AsyncIterator

import aiosqlite
import uvicorn
from fastapi import FastAPI, UploadFile, File, HTTPException, Depends, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from dotenv import load_dotenv
from anthropic import AnthropicVertex, AsyncAnthropicVertex, AsyncAnthropic
from openai import AsyncOpenAI

import ebooklib
from ebooklib import epub
from bs4 import BeautifulSoup
import fitz  # PyMuPDF

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

load_dotenv()

# AI Provider selection: "anthropic-vertex", "anthropic", or "openai"
AI_PROVIDER = os.getenv("AI_PROVIDER", "anthropic-vertex")

# Anthropic Vertex AI configuration
VERTEX_PROJECT_ID = os.getenv("ANTHROPIC_VERTEX_PROJECT_ID", "")
VERTEX_REGION = os.getenv("CLOUD_ML_REGION", "")

# Anthropic direct API configuration
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")

# OpenAI-compatible API configuration (includes Ollama)
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "not-needed")  # Ollama doesn't require a key
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "http://localhost:11434/v1")  # Default to Ollama
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "llama3.2")  # Default model for OpenAI-compatible APIs

# Model to use for Anthropic providers
AI_MODEL = os.getenv("AI_MODEL", "claude-opus-4-6")

# Paths - all relative to the application root
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
BOOKS_DIR = DATA_DIR / "books"
DB_PATH = DATA_DIR / "reader.db"
FRONTEND_DIR = BASE_DIR / "frontend"

# Ensure directories exist
BOOKS_DIR.mkdir(parents=True, exist_ok=True)
FRONTEND_DIR.mkdir(parents=True, exist_ok=True)

# Logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# HTTP Basic Auth credentials from environment variables.
# If AUTH_PASSWORD is not set, auth is disabled entirely.
AUTH_USERNAME = os.getenv("AUTH_USERNAME", "")
AUTH_PASSWORD = os.getenv("AUTH_PASSWORD", "")

# Maximum number of concurrent API calls for summary generation.
# Keeps throughput high without hitting rate limits.
SUMMARY_CONCURRENCY = 5


# ---------------------------------------------------------------------------
# Unified AI Client Wrapper
# ---------------------------------------------------------------------------


class UnifiedAIClient:
    """
    Unified wrapper for multiple AI providers: Anthropic (Vertex/direct) and OpenAI-compatible.

    Abstracts the differences between provider APIs to provide a consistent streaming
    interface for summaries and chat. Handles message format conversion and multimodal
    content (images) appropriately for each provider.
    """

    def __init__(self, provider: str):
        self.provider = provider.lower()

        if self.provider == "anthropic-vertex":
            if not VERTEX_PROJECT_ID:
                raise ValueError("ANTHROPIC_VERTEX_PROJECT_ID must be set for provider 'anthropic-vertex'")
            self.client = AsyncAnthropicVertex(
                project_id=VERTEX_PROJECT_ID,
                region=VERTEX_REGION,
            )
            self.model = AI_MODEL
            logger.info("Initialized Anthropic Vertex AI client (model: %s, region: %s)", self.model, VERTEX_REGION)

        elif self.provider == "anthropic":
            if not ANTHROPIC_API_KEY:
                raise ValueError("ANTHROPIC_API_KEY must be set for provider 'anthropic'")
            self.client = AsyncAnthropic(api_key=ANTHROPIC_API_KEY)
            self.model = AI_MODEL
            logger.info("Initialized Anthropic direct API client (model: %s)", self.model)

        elif self.provider == "openai":
            self.client = AsyncOpenAI(
                api_key=OPENAI_API_KEY,
                base_url=OPENAI_BASE_URL,
            )
            self.model = OPENAI_MODEL
            logger.info("Initialized OpenAI-compatible client (base_url: %s, model: %s)", OPENAI_BASE_URL, self.model)

        else:
            raise ValueError(f"Unknown AI_PROVIDER: {provider}. Must be 'anthropic-vertex', 'anthropic', or 'openai'")

    def _prepare_anthropic_content(self, text: str, images: list[dict] | None) -> str | list[dict]:
        """Prepare content for Anthropic API (supports multimodal)."""
        if images:
            return [{"type": "text", "text": text}] + images
        return text

    def _prepare_openai_content(self, text: str, images: list[dict] | None) -> str | list[dict]:
        """
        Prepare content for OpenAI API (supports multimodal via vision models).

        Converts Anthropic's base64 image format to OpenAI's format.
        If images are present but the model doesn't support vision, skips them.
        """
        if not images:
            return text

        # Convert Anthropic image format to OpenAI format
        content = [{"type": "text", "text": text}]
        for img in images:
            if img["type"] == "image":
                # OpenAI format: image_url with base64 data URL
                media_type = img["source"]["media_type"]
                b64_data = img["source"]["data"]
                content.append({
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{media_type};base64,{b64_data}"
                    }
                })
        return content

    async def stream_completion(
        self,
        system_prompt: str,
        user_message: str,
        images: list[dict] | None = None,
        messages: list[dict] | None = None,
    ) -> AsyncIterator[str]:
        """
        Stream a completion from the AI provider.

        Args:
            system_prompt: System instructions for the AI
            user_message: User's message (for single-turn) or None if using messages
            images: Optional list of images in Anthropic format (for multimodal)
            messages: Optional full conversation history (for chat)

        Yields:
            Text chunks as they arrive from the provider
        """
        if self.provider in ("anthropic-vertex", "anthropic"):
            # Anthropic API supports very large max_tokens
            if messages:
                # Chat mode: use provided messages
                msgs = messages
            else:
                # Summary mode: single user message with optional images
                content = self._prepare_anthropic_content(user_message, images)
                msgs = [{"role": "user", "content": content}]

            async with self.client.messages.stream(
                model=self.model,
                max_tokens=128000,
                system=system_prompt,
                messages=msgs,
            ) as stream:
                async for text in stream.text_stream:
                    yield text

        elif self.provider == "openai":
            # OpenAI-compatible API (including Ollama)
            if messages:
                # Chat mode: convert messages and prepend system message
                msgs = [{"role": "system", "content": system_prompt}]
                for msg in messages:
                    # OpenAI expects "system", "user", or "assistant" roles
                    msgs.append({"role": msg["role"], "content": msg["content"]})
            else:
                # Summary mode: system + user with optional images
                content = self._prepare_openai_content(user_message, images)
                msgs = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": content}
                ]

            # Stream the completion. Use a reasonable max_tokens that works
            # with most OpenAI-compatible models. Ollama typically ignores this.
            # For longer outputs, newer models (gpt-4-turbo, etc.) support more.
            stream = await self.client.chat.completions.create(
                model=self.model,
                messages=msgs,
                max_tokens=4096,
                stream=True,
            )

            async for chunk in stream:
                if chunk.choices and chunk.choices[0].delta.content:
                    yield chunk.choices[0].delta.content


# Initialize the unified AI client based on the configured provider
async_ai_client = UnifiedAIClient(AI_PROVIDER)

# System prompt for generating chunk-level summaries
SUMMARY_SYSTEM_PROMPT = (
    "You are a technical reading assistant. Your job is to produce summaries "
    "of passages from technical books (computer science, systems programming, machine "
    "learning, mathematics).\n\n"
    "Rules:\n"
    "- Summarize ONLY what is in the passage. Do not add external knowledge, context, "
    "or information not present in the text.\n"
    "- Preserve technical precision. Do not simplify jargon; the reader is an expert.\n"
    "- Retain all key concepts, definitions, formulas, and technical details. Do not "
    "drop important information to be brief.\n"
    "- Let the content dictate the summary length. A passage with one simple idea "
    "gets one sentence. A dense passage with many concepts gets a longer summary.\n"
    "- If the passage introduces a new concept or definition, state it clearly.\n"
    "- If the passage contains or references images, figures, or diagrams, note their "
    "presence and describe what they illustrate based on surrounding text and captions.\n"
    "- If the passage contains code, describe what the code does and why, not line by line.\n"
    "- If the passage covers multiple distinct ideas, use a short bulleted list.\n"
    "- If the passage is mostly filler, transitions, or front matter, say: "
    "\"Transitional -- [one sentence gist]\"\n"
    "- Never start with \"This passage discusses...\" or \"The author explains...\" "
    "-- just state the content directly.\n"
    "- Output plain text. The only formatting allowed is backticks around code, "
    "function names, variable names, commands, and file paths (e.g. `malloc()`, "
    "`x86_64`, `/dev/null`). No other markdown."
)

# Editable part of the chat system prompt (rules/instructions).
# The book's TOC and chapter text are always appended by the system at runtime.
CHAT_SYSTEM_PROMPT = (
    "You are a technical reading companion. The user is reading a technical book. "
    "You have the full text of the chapter they are currently viewing, plus the "
    "table of contents for the entire book.\n\n"
    "Rules:\n"
    "- Answer based on the chapter content when the question is about the current chapter. "
    "If you add context from general knowledge, mark it with [General knowledge].\n"
    "- If the user asks about a different chapter or a topic not in the current chapter, "
    "answer directly from general knowledge. Briefly note that the answer is not from the "
    "current chapter, but do not ask the user to rephrase or re-ask. Just answer.\n"
    "- Be concise but thorough. The user is a senior engineer; don't over-explain "
    "basics, but do clarify nuanced points.\n"
    "- If the user highlights specific text and asks about it, focus on that text in "
    "the context of the surrounding material.\n"
    "- You can reference the table of contents to orient the user to where a topic "
    "might be covered in the book."
)


# ---------------------------------------------------------------------------
# Request Models
# ---------------------------------------------------------------------------


class PositionUpdate(BaseModel):
    """Request body for saving reading position."""
    chapter_index: int
    scroll_position: float = 0.0


class ChatMessage(BaseModel):
    """Request body for sending a chat message."""
    chapter_index: int
    message: str


# ---------------------------------------------------------------------------
# Database Schema
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
-- Books metadata
CREATE TABLE IF NOT EXISTS books (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    author TEXT DEFAULT '',
    format TEXT NOT NULL,
    filename TEXT NOT NULL,
    filepath TEXT NOT NULL,
    total_chapters INTEGER DEFAULT 0,
    total_pages INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Parsed chapter/section content
CREATE TABLE IF NOT EXISTS chapters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id INTEGER NOT NULL,
    chapter_index INTEGER NOT NULL,
    title TEXT DEFAULT '',
    content_html TEXT,
    content_text TEXT,
    FOREIGN KEY (book_id) REFERENCES books(id),
    UNIQUE(book_id, chapter_index)
);

-- Paragraphs (EPUB) or pages (PDF) extracted from chapters
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id INTEGER NOT NULL,
    chapter_index INTEGER NOT NULL,
    chunk_index INTEGER NOT NULL,
    chunk_type TEXT DEFAULT 'paragraph',
    content_text TEXT NOT NULL,
    content_html TEXT,
    page_number INTEGER,
    FOREIGN KEY (book_id) REFERENCES books(id),
    UNIQUE(book_id, chapter_index, chunk_index)
);

-- Global settings (e.g. the default summary prompt).
-- Simple key-value store.
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Cached AI summaries
CREATE TABLE IF NOT EXISTS summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id INTEGER NOT NULL,
    chapter_index INTEGER NOT NULL,
    chunk_index INTEGER NOT NULL,
    summary_text TEXT NOT NULL,
    model_used TEXT DEFAULT 'claude-opus-4-6',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (book_id) REFERENCES books(id),
    UNIQUE(book_id, chapter_index, chunk_index)
);

-- Reading position (syncs across devices)
CREATE TABLE IF NOT EXISTS reading_position (
    book_id INTEGER PRIMARY KEY,
    chapter_index INTEGER DEFAULT 0,
    scroll_position FLOAT DEFAULT 0.0,
    last_read_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (book_id) REFERENCES books(id)
);

-- Chat history per book
CREATE TABLE IF NOT EXISTS chat_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id INTEGER NOT NULL,
    chapter_index INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (book_id) REFERENCES books(id)
);
"""

# ---------------------------------------------------------------------------
# Database Helpers
# ---------------------------------------------------------------------------


async def get_db(app: FastAPI) -> aiosqlite.Connection:
    """Retrieve the database connection stored on the app instance."""
    return app.state.db


async def init_db(db: aiosqlite.Connection):
    """Create all tables if they don't already exist, and apply migrations."""
    await db.executescript(SCHEMA_SQL)

    # Migration: add page_number column to chunks if it doesn't exist yet.
    # This column stores the 1-based global page number for PDF chunks so
    # the frontend can tell pdf.js which page to render.
    cursor = await db.execute("PRAGMA table_info(chunks)")
    columns = {row[1] for row in await cursor.fetchall()}
    if "page_number" not in columns:
        await db.execute("ALTER TABLE chunks ADD COLUMN page_number INTEGER")
        logger.info("Migrated chunks table: added page_number column")

    # Migration: add prompt columns to books for per-book prompt additions.
    # NULL means no book-specific additions (only global prompt is used).
    cursor = await db.execute("PRAGMA table_info(books)")
    book_columns = {row[1] for row in await cursor.fetchall()}
    if "summary_prompt" not in book_columns:
        await db.execute("ALTER TABLE books ADD COLUMN summary_prompt TEXT DEFAULT NULL")
        logger.info("Migrated books table: added summary_prompt column")
    if "chat_prompt" not in book_columns:
        await db.execute("ALTER TABLE books ADD COLUMN chat_prompt TEXT DEFAULT NULL")
        logger.info("Migrated books table: added chat_prompt column")

    # Seed the global default prompts if not already present
    await db.execute(
        "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
        ("summary_prompt", SUMMARY_SYSTEM_PROMPT),
    )
    await db.execute(
        "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
        ("chat_prompt", CHAT_SYSTEM_PROMPT),
    )

    await db.commit()
    logger.info("Database initialized at %s", DB_PATH)


# ---------------------------------------------------------------------------
# EPUB Parsing
# ---------------------------------------------------------------------------


def _flatten_epub_toc(toc, depth=0) -> list[tuple[int, str, str]]:
    """
    Recursively flatten an ebooklib TOC into a list of (depth, title, href).
    The TOC can contain epub.Link objects or (Section, [children]) tuples.
    """
    results = []
    for entry in toc:
        if isinstance(entry, tuple):
            section, children = entry
            results.append((depth, section.title, section.href))
            results.extend(_flatten_epub_toc(children, depth + 1))
        elif isinstance(entry, epub.Link):
            results.append((depth, entry.title, entry.href))
    return results


def parse_epub(filepath: str) -> tuple[str, str, list[dict]]:
    """
    Parse an EPUB file and extract structured content.

    Uses the EPUB's Table of Contents to determine logical chapter boundaries,
    then collects all spine items (including figure wrappers, image alt-text, etc.)
    belonging to each chapter and merges them together.

    Returns (title, author, chapters) where each chapter is a dict with:
      - title: chapter heading text
      - content_html: raw XHTML content of the chapter
      - content_text: plain text of the full chapter
      - paragraphs: list of dicts with 'text' and 'html' keys
    """
    book = epub.read_epub(filepath)

    # Extract metadata, falling back to 'Unknown' if missing
    raw_title = book.get_metadata("DC", "title")
    title = raw_title[0][0] if raw_title else "Unknown"

    raw_author = book.get_metadata("DC", "creator")
    author = raw_author[0][0] if raw_author else "Unknown"

    # Build an ordered list of spine filenames for positional lookups
    spine_files = []
    spine_items_by_file = {}
    for item_id, _linear in book.spine:
        item = book.get_item_with_id(item_id)
        if item is None:
            continue
        fname = item.get_name()
        spine_files.append(fname)
        spine_items_by_file[fname] = item

    # Build chapter boundaries from the TOC. We use depth <= 1 entries that
    # point to distinct base filenames. Each TOC entry marks where a new chapter
    # starts in the spine; all spine items between two consecutive TOC entries
    # belong to the first entry's chapter.
    flat_toc = _flatten_epub_toc(book.toc)

    # Collect unique chapter start points in spine order, preserving TOC titles.
    # Multiple TOC entries can point to the same file (e.g. subsections within
    # a chapter). We only want the first occurrence as a chapter boundary.
    seen_files = set()
    chapter_starts = []  # list of (title, base_filename)
    for _depth, toc_title, href in flat_toc:
        # Use every TOC entry that points to a distinct XHTML file as a chapter
        # boundary, regardless of nesting depth. This handles books with flat
        # chapters (depth 0), books with Parts > Chapters (depths 0 and 1),
        # and any other nesting structure the publisher chose. Multiple TOC
        # entries pointing to the same file (e.g. subsections via #fragment)
        # are deduplicated so only the first becomes the chapter title.
        base_file = href.split("#")[0] if href else ""
        if not base_file or base_file in seen_files:
            continue
        # Only include files that are actually in the spine
        if base_file not in spine_items_by_file:
            continue
        seen_files.add(base_file)
        chapter_starts.append((toc_title, base_file))

    # Map each spine file to the chapter index it belongs to.
    # Walk the spine in order; when we hit a file that starts a new chapter,
    # advance the chapter index. All files between two chapter starts belong
    # to the earlier chapter.
    file_to_chapter_idx = {}
    chapter_idx = -1
    chapter_start_files = {f for _, f in chapter_starts}
    for fname in spine_files:
        if fname in chapter_start_files:
            chapter_idx += 1
        if chapter_idx >= 0:
            file_to_chapter_idx[fname] = chapter_idx

    # Now collect content for each chapter by merging all spine items that
    # map to the same chapter index. Figure wrappers, alt-text descriptions,
    # and other supplementary files get folded into their parent chapter.
    chapter_data = []
    for ch_title, _ in chapter_starts:
        chapter_data.append({
            "title": ch_title,
            "content_html": "",
            "content_text": "",
            "paragraphs": [],
        })

    for fname in spine_files:
        if fname not in file_to_chapter_idx:
            continue

        idx = file_to_chapter_idx[fname]
        item = spine_items_by_file[fname]
        content = item.get_content().decode("utf-8", errors="replace")
        soup = BeautifulSoup(content, "html.parser")

        # Extract all meaningful content blocks: text paragraphs, code,
        # figures (with images/diagrams), and tables.
        # Elements with images are always included regardless of text length,
        # since a figure with a short caption is still valuable content.
        paragraphs = []
        seen_ids = set()
        for el in soup.find_all(["p", "pre", "blockquote", "li", "figure", "table"]):
            # Avoid duplicates when a figure is nested inside another
            # extracted element (e.g. a <figure> inside a <li>)
            el_id = id(el)
            if el_id in seen_ids:
                continue
            # Mark this element and all its extracted-tag descendants as seen
            for desc in el.find_all(["p", "pre", "blockquote", "li", "figure", "table"]):
                seen_ids.add(id(desc))
            seen_ids.add(el_id)

            text = el.get_text(strip=True)
            has_image = bool(el.find("img"))
            # Include any element that has text content or an image
            if text or has_image:
                paragraphs.append({"text": text, "html": str(el)})

        ch = chapter_data[idx]
        ch["content_html"] += content + "\n"
        ch["paragraphs"].extend(paragraphs)

    # Build the final content_text from collected paragraphs, and filter out
    # chapters that ended up with no text content at all
    chapters = []
    for ch in chapter_data:
        if not ch["paragraphs"]:
            continue
        ch["content_text"] = "\n\n".join(p["text"] for p in ch["paragraphs"])
        chapters.append(ch)

    return title, author, chapters


# ---------------------------------------------------------------------------
# PDF Parsing
# ---------------------------------------------------------------------------


def _extract_page_text(page) -> tuple[str, str]:
    """
    Extract both plain text and structured markdown-like text from a PDF page.

    Uses PyMuPDF's dict extraction to detect headings (by font size) and
    produce structured text that gives the AI better context for summarization.

    Returns (plain_text, structured_text). The structured text uses markdown
    heading markers for text that is significantly larger than the body font.
    """
    # Get structured block data with font info
    page_dict = page.get_text("dict", sort=True)
    blocks = page_dict.get("blocks", [])

    # First pass: determine the most common (body) font size
    size_counts: dict[float, int] = {}
    for block in blocks:
        if block["type"] != 0:  # skip image blocks
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                sz = round(span["size"], 1)
                size_counts[sz] = size_counts.get(sz, 0) + len(span["text"])

    body_size = max(size_counts, key=size_counts.get) if size_counts else 10.0

    # Second pass: build structured text with heading markers
    structured_parts = []
    for block in blocks:
        if block["type"] == 1:
            # Image block: note its presence so the AI can reference it
            structured_parts.append("[Image/Figure present on this page]")
            continue
        if block["type"] != 0:
            continue
        for line in block.get("lines", []):
            line_text = ""
            is_heading = False
            for span in line.get("spans", []):
                text = span["text"]
                if not text.strip():
                    continue
                # Text significantly larger than body is a heading
                if span["size"] > body_size * 1.2:
                    is_heading = True
                line_text += text
            if line_text.strip():
                prefix = "## " if is_heading else ""
                structured_parts.append(prefix + line_text.strip())

    structured_text = "\n".join(structured_parts)

    # Plain text via the simpler sort=True extraction (used as fallback and
    # for content_text storage where structure is less important)
    plain_text = page.get_text(sort=True).strip()

    return plain_text, structured_text


def _extract_page_images(doc, page_number: int, min_size: int = 50) -> list[dict]:
    """
    Extract images from a PDF page and return them as base64-encoded PNG dicts
    suitable for the Anthropic messages API image content blocks.

    Skips images smaller than min_size pixels in either dimension (icons,
    bullets, decorative elements). Converts CMYK and alpha-channel images
    to RGB before encoding as PNG.

    Args:
        doc: An open fitz.Document instance.
        page_number: 1-based page number.
        min_size: Minimum width/height in pixels to include an image.

    Returns:
        List of dicts with keys: type, source (type, media_type, data).
    """
    page = doc[page_number - 1]
    image_list = page.get_images(full=True)
    results = []

    for img_info in image_list:
        xref = img_info[0]
        try:
            pix = fitz.Pixmap(doc, xref)

            # Skip tiny images (icons, bullets, spacers)
            if pix.width < min_size or pix.height < min_size:
                pix = None
                continue

            # Convert CMYK or images with alpha to RGB PNG
            if pix.alpha or pix.n > 3:
                pix = fitz.Pixmap(fitz.csRGB, pix)

            png_bytes = pix.tobytes("png")
            b64 = base64.standard_b64encode(png_bytes).decode("ascii")

            results.append({
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/png",
                    "data": b64,
                },
            })
            pix = None
        except Exception as e:
            logger.warning("Failed to extract image xref=%d from page %d: %s", xref, page_number, e)

    return results


def _select_toc_level(toc: list, total_pages: int) -> list[tuple[int, str, int]]:
    """
    Adaptively select which TOC levels to use for chapter boundaries.

    Instead of hardcoding a level cutoff, this function picks the deepest
    level that produces a reasonable number of chapters (between 5 and 80).
    When multiple TOC entries point to the same page, the deeper-level
    (more specific) title is kept.
    """
    if not toc:
        return []

    max_level = max(entry[0] for entry in toc)

    # Try progressively deeper levels until we get a good chapter count
    best_entries = []
    for cutoff in range(1, max_level + 1):
        candidates = [(lvl, t, pg) for lvl, t, pg in toc if lvl <= cutoff]

        # Merge same-page entries: keep the deeper-level (more specific) title
        page_map: dict[int, tuple[int, str, int]] = {}
        for lvl, t, pg in candidates:
            if pg not in page_map or lvl > page_map[pg][0]:
                page_map[pg] = (lvl, t, pg)

        merged = sorted(page_map.values(), key=lambda e: e[2])
        best_entries = merged

        # Stop if we have a reasonable number of chapters
        if len(merged) >= 5:
            break

    # If even all levels give fewer than 5 entries, use whatever we have
    logger.info(
        "PDF TOC: %d raw entries, selected %d chapters (max level used: %d)",
        len(toc), len(best_entries),
        max(e[0] for e in best_entries) if best_entries else 0,
    )
    return best_entries


def parse_pdf(filepath: str) -> tuple[str, str, int, list[dict]]:
    """
    Parse a PDF file and extract structured content.

    Returns (title, author, total_pages, chapters) where each chapter is a dict with:
      - title: chapter/section title
      - content_text: concatenated plain text of all pages in the chapter
      - pages: list of dicts with 'page_number', 'text', and 'structured_text' keys
    """
    doc = fitz.open(filepath)

    title = doc.metadata.get("title", "") or "Unknown"
    author = doc.metadata.get("author", "") or "Unknown"
    total_pages = len(doc)

    toc = doc.get_toc()
    filtered_toc = _select_toc_level(toc, total_pages)

    chapters = []
    if filtered_toc:
        for i, entry in enumerate(filtered_toc):
            _level, chapter_title, page_num = entry
            start_page = page_num - 1  # fitz uses 0-based indexing

            # Pages run from this entry's start up to (not including) the
            # next entry's start page, or to the end of the document.
            if i + 1 < len(filtered_toc):
                next_start = filtered_toc[i + 1][2] - 1
            else:
                next_start = total_pages

            pages = []
            for pg in range(start_page, next_start):
                if pg < 0 or pg >= total_pages:
                    continue
                page = doc[pg]
                plain_text, structured_text = _extract_page_text(page)
                # Include every page (even image-only ones with no text)
                # so there are no gaps when scrolling through the reader
                pages.append({
                    "page_number": pg + 1,
                    "text": plain_text,
                    "structured_text": structured_text,
                })

            if pages:
                full_text = "\n\n".join(p["text"] for p in pages if p["text"])
                chapters.append(
                    {
                        "title": chapter_title,
                        "content_text": full_text,
                        "pages": pages,
                    }
                )
    else:
        # No TOC available: treat the entire PDF as one chapter, one page per chunk
        pages = []
        for pg in range(total_pages):
            page = doc[pg]
            plain_text, structured_text = _extract_page_text(page)
            pages.append({
                "page_number": pg + 1,
                "text": plain_text,
                "structured_text": structured_text,
            })

        if pages:
            full_text = "\n\n".join(p["text"] for p in pages if p["text"])
            chapters.append(
                {"title": title, "content_text": full_text, "pages": pages}
            )

    doc.close()
    return title, author, total_pages, chapters


# ---------------------------------------------------------------------------
# Application Lifespan (startup / shutdown)
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Manage the application lifecycle.
    Opens the SQLite database on startup, creates tables, and closes on shutdown.
    """
    db = await aiosqlite.connect(str(DB_PATH))

    # Return rows as sqlite3.Row so we can access columns by name
    db.row_factory = aiosqlite.Row
    app.state.db = db
    await init_db(db)
    logger.info("Server starting on 0.0.0.0:8899")
    logger.info("AI Provider: %s", AI_PROVIDER)
    logger.info("Model: %s", async_ai_client.model)

    yield

    await db.close()
    logger.info("Database connection closed")


# ---------------------------------------------------------------------------
# FastAPI Application
# ---------------------------------------------------------------------------

app = FastAPI(title="AI Ebook Reader", lifespan=lifespan)


# ---------------------------------------------------------------------------
# Authentication Middleware
# ---------------------------------------------------------------------------

if AUTH_PASSWORD:
    import base64

    @app.middleware("http")
    async def basic_auth_middleware(request: Request, call_next):
        """
        Enforce HTTP Basic Auth on every request when AUTH_PASSWORD is set.
        The browser caches credentials after the first prompt, so the user
        only sees the login dialog once per session.
        """
        auth_header = request.headers.get("authorization", "")
        if auth_header.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth_header[6:]).decode("utf-8")
                username, password = decoded.split(":", 1)
                if secrets.compare_digest(username, AUTH_USERNAME) and \
                   secrets.compare_digest(password, AUTH_PASSWORD):
                    return await call_next(request)
            except Exception:
                pass

        return Response(
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="AI Reader"'},
            content="Unauthorized",
        )

    logger.info("HTTP Basic Auth enabled (username: %s)", AUTH_USERNAME)
else:
    logger.info("HTTP Basic Auth disabled (AUTH_PASSWORD not set)")


# Serve the frontend directory as static files
app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.get("/")
async def root():
    """Serve the frontend index.html (stub until Phase 2)."""
    index_path = FRONTEND_DIR / "index.html"
    if index_path.exists():
        return FileResponse(str(index_path))
    return JSONResponse({"message": "AI Ebook Reader API is running. Frontend not yet built."})


@app.post("/api/books/upload")
async def upload_book(file: UploadFile = File(...)):
    """
    Upload an EPUB or PDF file.

    The file is saved to data/books/ with a UUID prefix to prevent collisions,
    then parsed to extract metadata, chapters, and chunks. All data is stored
    in the SQLite database.
    """
    # Validate file type
    if not file.filename:
        raise HTTPException(status_code=400, detail="No filename provided")

    extension = Path(file.filename).suffix.lower()
    if extension not in (".epub", ".pdf"):
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type: {extension}. Only .epub and .pdf are accepted.",
        )

    # Save the uploaded file with a UUID prefix to avoid name collisions
    file_id = uuid.uuid4().hex[:12]
    safe_filename = f"{file_id}_{file.filename}"
    filepath = BOOKS_DIR / safe_filename

    content = await file.read()
    filepath.write_bytes(content)
    logger.info("Saved uploaded file: %s (%d bytes)", safe_filename, len(content))

    db = await get_db(app)

    try:
        if extension == ".epub":
            # Run EPUB parsing in a thread pool (ebooklib is synchronous)
            loop = asyncio.get_event_loop()
            title, author, chapters = await loop.run_in_executor(
                None, parse_epub, str(filepath)
            )
            book_format = "epub"
            total_pages = 0
            total_chapters = len(chapters)

        else:  # .pdf
            # Run PDF parsing in a thread pool (PyMuPDF is synchronous)
            loop = asyncio.get_event_loop()
            title, author, total_pages, chapters = await loop.run_in_executor(
                None, parse_pdf, str(filepath)
            )
            book_format = "pdf"
            total_chapters = len(chapters)

        # Store a relative path so the database is portable across environments
        relative_filepath = filepath.relative_to(BASE_DIR)

        # Insert the book record
        cursor = await db.execute(
            """
            INSERT INTO books (title, author, format, filename, filepath, total_chapters, total_pages)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (title, author, book_format, file.filename, str(relative_filepath), total_chapters, total_pages),
        )
        book_id = cursor.lastrowid

        # Insert chapters and their chunks
        for ch_idx, chapter in enumerate(chapters):
            chapter_title = chapter.get("title", "")
            content_html = chapter.get("content_html", "")
            content_text = chapter.get("content_text", "")

            await db.execute(
                """
                INSERT INTO chapters (book_id, chapter_index, title, content_html, content_text)
                VALUES (?, ?, ?, ?, ?)
                """,
                (book_id, ch_idx, chapter_title, content_html, content_text),
            )

            # Insert chunks: paragraphs for EPUB, pages for PDF
            if book_format == "epub":
                for p_idx, para in enumerate(chapter.get("paragraphs", [])):
                    await db.execute(
                        """
                        INSERT INTO chunks (book_id, chapter_index, chunk_index, chunk_type, content_text, content_html)
                        VALUES (?, ?, ?, 'paragraph', ?, ?)
                        """,
                        (book_id, ch_idx, p_idx, para["text"], para["html"]),
                    )
            else:  # pdf
                for p_idx, page in enumerate(chapter.get("pages", [])):
                    await db.execute(
                        """
                        INSERT INTO chunks (book_id, chapter_index, chunk_index, chunk_type, content_text, content_html, page_number)
                        VALUES (?, ?, ?, 'page', ?, ?, ?)
                        """,
                        (book_id, ch_idx, p_idx, page["text"],
                         page.get("structured_text") or None, page["page_number"]),
                    )

        await db.commit()
        logger.info("Processed book: '%s' by %s (%d chapters)", title, author, total_chapters)

        return {
            "id": book_id,
            "title": title,
            "author": author,
            "format": book_format,
            "filename": file.filename,
            "total_chapters": total_chapters,
            "total_pages": total_pages,
        }

    except Exception as e:
        # Clean up the saved file if parsing/DB insertion fails
        if filepath.exists():
            filepath.unlink()
        logger.error("Failed to process upload: %s", e)
        raise HTTPException(status_code=500, detail=f"Failed to process file: {e}")


@app.get("/api/books")
async def list_books():
    """List all uploaded books with their metadata."""
    db = await get_db(app)
    cursor = await db.execute(
        "SELECT id, title, author, format, filename, total_chapters, total_pages, created_at FROM books ORDER BY created_at DESC"
    )
    rows = await cursor.fetchall()

    books = []
    for row in rows:
        books.append(
            {
                "id": row["id"],
                "title": row["title"],
                "author": row["author"],
                "format": row["format"],
                "filename": row["filename"],
                "total_chapters": row["total_chapters"],
                "total_pages": row["total_pages"],
                "created_at": row["created_at"],
            }
        )

    return {"books": books}


@app.get("/api/books/{book_id}")
async def get_book(book_id: int):
    """Get metadata for a single book."""
    db = await get_db(app)
    cursor = await db.execute(
        "SELECT id, title, author, format, filename, total_chapters, total_pages, created_at FROM books WHERE id = ?",
        (book_id,),
    )
    row = await cursor.fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="Book not found")

    return {
        "id": row["id"],
        "title": row["title"],
        "author": row["author"],
        "format": row["format"],
        "filename": row["filename"],
        "total_chapters": row["total_chapters"],
        "total_pages": row["total_pages"],
        "created_at": row["created_at"],
    }


@app.delete("/api/books/{book_id}")
async def delete_book(book_id: int):
    """
    Delete a book and all associated data.

    Removes the book record, chapters, chunks, summaries, reading position,
    chat history, and the uploaded file from disk.
    """
    db = await get_db(app)

    # Fetch the filepath so we can delete the file from disk
    cursor = await db.execute("SELECT filepath FROM books WHERE id = ?", (book_id,))
    row = await cursor.fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="Book not found")

    # Resolve relative path stored in DB back to an absolute path
    filepath = BASE_DIR / row["filepath"]

    # Delete all associated records in dependency order
    await db.execute("DELETE FROM chat_history WHERE book_id = ?", (book_id,))
    await db.execute("DELETE FROM reading_position WHERE book_id = ?", (book_id,))
    await db.execute("DELETE FROM summaries WHERE book_id = ?", (book_id,))
    await db.execute("DELETE FROM chunks WHERE book_id = ?", (book_id,))
    await db.execute("DELETE FROM chapters WHERE book_id = ?", (book_id,))
    await db.execute("DELETE FROM books WHERE id = ?", (book_id,))
    await db.commit()

    # Remove the file from disk
    if filepath.exists():
        filepath.unlink()
        logger.info("Deleted file: %s", filepath)

    logger.info("Deleted book id=%d and all associated data", book_id)
    return {"message": f"Book {book_id} deleted"}


@app.get("/api/books/{book_id}/file")
async def serve_book_file(book_id: int):
    """
    Serve the raw uploaded file.
    Needed for pdf.js to render PDF pages directly in the browser.
    """
    db = await get_db(app)
    cursor = await db.execute(
        "SELECT filepath, format, filename FROM books WHERE id = ?", (book_id,)
    )
    row = await cursor.fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="Book not found")

    # Resolve relative path stored in DB back to an absolute path
    filepath = BASE_DIR / row["filepath"]
    if not filepath.exists():
        raise HTTPException(status_code=404, detail="File not found on disk")

    # Set the appropriate content type
    media_type = "application/epub+zip" if row["format"] == "epub" else "application/pdf"

    return FileResponse(
        str(filepath),
        media_type=media_type,
        filename=row["filename"],
    )


# Map of common file extensions to MIME types for EPUB resources
_EPUB_MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
    ".css": "text/css",
    ".xhtml": "application/xhtml+xml",
    ".html": "text/html",
}


@app.get("/api/books/{book_id}/resource/{resource_path:path}")
async def serve_epub_resource(book_id: int, resource_path: str):
    """
    Serve a resource (image, CSS, etc.) from inside an EPUB archive.

    EPUB files are ZIP archives containing images and other assets at internal
    paths. This endpoint opens the EPUB and extracts the requested resource
    by its internal href so the browser can render <img> tags whose src
    attributes have been rewritten to point here.
    """
    db = await get_db(app)
    cursor = await db.execute(
        "SELECT filepath, format FROM books WHERE id = ?", (book_id,)
    )
    row = await cursor.fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="Book not found")
    if row["format"] != "epub":
        raise HTTPException(status_code=400, detail="Resource serving is only supported for EPUB files")

    epub_path = BASE_DIR / row["filepath"]
    if not epub_path.exists():
        raise HTTPException(status_code=404, detail="EPUB file not found on disk")

    # Open the EPUB and retrieve the resource by its internal href
    from ebooklib import epub as epub_lib
    book = epub_lib.read_epub(str(epub_path))
    item = book.get_item_with_href(resource_path)

    if not item:
        raise HTTPException(status_code=404, detail=f"Resource not found in EPUB: {resource_path}")

    # Determine content type from the file extension
    ext = Path(resource_path).suffix.lower()
    content_type = _EPUB_MEDIA_TYPES.get(ext, "application/octet-stream")

    return Response(
        content=item.get_content(),
        media_type=content_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )


# ---------------------------------------------------------------------------
# Chapter, Chunk, and Summary Routes
# ---------------------------------------------------------------------------


@app.get("/api/books/{book_id}/chapters")
async def list_chapters(book_id: int):
    """List all chapters for a book with their index and title."""
    db = await get_db(app)

    # Verify book exists
    cursor = await db.execute("SELECT id FROM books WHERE id = ?", (book_id,))
    if not await cursor.fetchone():
        raise HTTPException(status_code=404, detail="Book not found")

    cursor = await db.execute(
        "SELECT chapter_index, title FROM chapters WHERE book_id = ? ORDER BY chapter_index",
        (book_id,),
    )
    rows = await cursor.fetchall()

    return {
        "chapters": [
            {"chapter_index": row["chapter_index"], "title": row["title"]}
            for row in rows
        ]
    }


@app.get("/api/books/{book_id}/chapters/{chapter_idx}/content")
async def get_chapter_content(book_id: int, chapter_idx: int):
    """
    Return the full content of a chapter.
    Includes content_html (for EPUB rendering in the browser) and content_text,
    plus the book format so the frontend knows how to render it.
    """
    db = await get_db(app)

    # Get the book format
    cursor = await db.execute("SELECT format FROM books WHERE id = ?", (book_id,))
    book_row = await cursor.fetchone()
    if not book_row:
        raise HTTPException(status_code=404, detail="Book not found")

    cursor = await db.execute(
        "SELECT title, content_html, content_text FROM chapters WHERE book_id = ? AND chapter_index = ?",
        (book_id, chapter_idx),
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Chapter not found")

    return {
        "book_format": book_row["format"],
        "chapter_index": chapter_idx,
        "title": row["title"],
        "content_html": row["content_html"],
        "content_text": row["content_text"],
    }


@app.get("/api/books/{book_id}/chapters/{chapter_idx}/chunks")
async def get_chapter_chunks(book_id: int, chapter_idx: int):
    """
    Return all parsed chunks (paragraphs for EPUB, pages for PDF) in a chapter.
    Each chunk has an index, type, text content, and optional HTML content.
    """
    db = await get_db(app)

    cursor = await db.execute(
        """
        SELECT chunk_index, chunk_type, content_text, content_html, page_number
        FROM chunks
        WHERE book_id = ? AND chapter_index = ?
        ORDER BY chunk_index
        """,
        (book_id, chapter_idx),
    )
    rows = await cursor.fetchall()

    return {
        "chunks": [
            {
                "chunk_index": row["chunk_index"],
                "chunk_type": row["chunk_type"],
                "content_text": row["content_text"],
                "content_html": row["content_html"],
                "page_number": row["page_number"],
            }
            for row in rows
        ]
    }


@app.get("/api/books/{book_id}/chapters/{chapter_idx}/summaries")
async def get_chapter_summaries(book_id: int, chapter_idx: int):
    """Return all cached summaries for a chapter."""
    db = await get_db(app)

    cursor = await db.execute(
        """
        SELECT chunk_index, summary_text, model_used, created_at
        FROM summaries
        WHERE book_id = ? AND chapter_index = ?
        ORDER BY chunk_index
        """,
        (book_id, chapter_idx),
    )
    rows = await cursor.fetchall()

    return {
        "summaries": [
            {
                "chunk_index": row["chunk_index"],
                "summary_text": row["summary_text"],
                "model_used": row["model_used"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]
    }


async def _resolve_prompt(
    db: aiosqlite.Connection,
    book_id: int,
    prompt_type: str,
    fallback_constant: str,
) -> str:
    """
    Resolve the effective prompt for a book by concatenating the global
    default with per-book additions (like CLAUDE.md layering).

    The global prompt always applies. If the book has its own additions,
    they are appended after the global prompt.
    """
    # Load global default from settings table
    cursor = await db.execute(
        "SELECT value FROM settings WHERE key = ?", (prompt_type,)
    )
    row = await cursor.fetchone()
    global_prompt = row["value"] if row else fallback_constant

    # Load per-book additions
    col = "summary_prompt" if prompt_type == "summary_prompt" else "chat_prompt"
    cursor = await db.execute(
        f"SELECT {col} FROM books WHERE id = ?", (book_id,)
    )
    row = await cursor.fetchone()
    book_additions = row[col] if row and row[col] else None

    if book_additions:
        return global_prompt + "\n\n" + book_additions
    return global_prompt


async def _resolve_summary_prompt(db: aiosqlite.Connection, book_id: int) -> str:
    """Resolve summary prompt: global + per-book additions."""
    return await _resolve_prompt(db, book_id, "summary_prompt", SUMMARY_SYSTEM_PROMPT)


async def _resolve_chat_prompt(db: aiosqlite.Connection, book_id: int) -> str:
    """Resolve chat prompt: global + per-book additions."""
    return await _resolve_prompt(db, book_id, "chat_prompt", CHAT_SYSTEM_PROMPT)


async def _summarize_single_chunk(
    chunk_text: str,
    semaphore: asyncio.Semaphore,
    system_prompt: str = SUMMARY_SYSTEM_PROMPT,
    images: list[dict] | None = None,
) -> str:
    """
    Call the AI provider to summarize a single chunk of text (and optionally images).

    When images are provided (extracted from a PDF page), they are included
    as image content blocks so the model can describe diagrams, charts, and
    figures in its summary. Image support depends on the provider/model.
    """
    async with semaphore:
        collected = []
        async for text in async_ai_client.stream_completion(
            system_prompt=system_prompt,
            user_message=f"Summarize:\n\n{chunk_text}",
            images=images,
        ):
            collected.append(text)
        return "".join(collected)


@app.post("/api/books/{book_id}/chapters/{chapter_idx}/summarize")
async def summarize_chapter(book_id: int, chapter_idx: int):
    """
    Generate summaries for all chunks in a chapter.

    Checks the cache first and only calls the AI for chunks that haven't been
    summarized yet. Results are stored in the summaries table immediately after
    each generation. Returns all summaries (cached + new) for the chapter.
    """
    db = await get_db(app)

    # Look up the book's format and filepath (needed for PDF image extraction)
    cursor = await db.execute(
        "SELECT format, filepath FROM books WHERE id = ?", (book_id,)
    )
    book_row = await cursor.fetchone()
    if not book_row:
        raise HTTPException(status_code=404, detail="Book not found")
    is_pdf = book_row["format"] == "pdf"

    # Load all chunks for this chapter (include page_number for PDF image lookup)
    cursor = await db.execute(
        "SELECT chunk_index, content_text, content_html, page_number FROM chunks WHERE book_id = ? AND chapter_index = ? ORDER BY chunk_index",
        (book_id, chapter_idx),
    )
    chunks = await cursor.fetchall()
    if not chunks:
        raise HTTPException(status_code=404, detail="No chunks found for this chapter")

    # Load already-cached summaries
    cursor = await db.execute(
        "SELECT chunk_index FROM summaries WHERE book_id = ? AND chapter_index = ?",
        (book_id, chapter_idx),
    )
    cached_indices = {row["chunk_index"] for row in await cursor.fetchall()}

    # Resolve the effective summary prompt for this book
    system_prompt = await _resolve_summary_prompt(db, book_id)

    # Identify chunks that need summarizing. Prefer structured text
    # (content_html) when available, as it preserves heading hierarchy
    # and gives the AI better context for summarization.
    to_summarize = [
        (row["chunk_index"], row["content_html"] or row["content_text"], row["page_number"])
        for row in chunks
        if row["chunk_index"] not in cached_indices
    ]

    # Open the PDF document once for image extraction across all pages
    pdf_doc = None
    if is_pdf and to_summarize:
        try:
            pdf_doc = fitz.open(str(BASE_DIR / book_row["filepath"]))
        except Exception as e:
            logger.warning("Could not open PDF for image extraction: %s", e)

    # Generate summaries in parallel with a concurrency limit
    if to_summarize:
        semaphore = asyncio.Semaphore(SUMMARY_CONCURRENCY)

        async def summarize_and_cache(chunk_index: int, text: str, page_num: int | None):
            # Extract images from the PDF page if available
            images = None
            if pdf_doc and page_num:
                try:
                    images = _extract_page_images(pdf_doc, page_num)
                except Exception as e:
                    logger.warning("Image extraction failed for page %d: %s", page_num, e)

            summary = await _summarize_single_chunk(text, semaphore, system_prompt, images=images)
            # Cache immediately; INSERT OR REPLACE so regeneration overwrites old summaries
            await db.execute(
                """
                INSERT OR REPLACE INTO summaries (book_id, chapter_index, chunk_index, summary_text, model_used)
                VALUES (?, ?, ?, ?, ?)
                """,
                (book_id, chapter_idx, chunk_index, summary, async_ai_client.model),
            )
            await db.commit()
            logger.info(
                "Generated summary for book=%d ch=%d chunk=%d",
                book_id, chapter_idx, chunk_index,
            )
            return chunk_index, summary

        try:
            results = await asyncio.gather(
                *[summarize_and_cache(idx, text, pg) for idx, text, pg in to_summarize],
                return_exceptions=True,
            )
        finally:
            if pdf_doc:
                pdf_doc.close()

        # Log any failures without crashing the whole request
        for r in results:
            if isinstance(r, Exception):
                logger.error("Summary generation failed: %s", r)

    # Return all summaries (cached + newly generated)
    cursor = await db.execute(
        """
        SELECT chunk_index, summary_text, model_used, created_at
        FROM summaries
        WHERE book_id = ? AND chapter_index = ?
        ORDER BY chunk_index
        """,
        (book_id, chapter_idx),
    )
    rows = await cursor.fetchall()

    return {
        "summaries": [
            {
                "chunk_index": row["chunk_index"],
                "summary_text": row["summary_text"],
                "model_used": row["model_used"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]
    }


@app.get("/api/books/{book_id}/chapters/{chapter_idx}/summarize/stream")
async def summarize_chapter_stream(book_id: int, chapter_idx: int):
    """
    SSE endpoint that streams summaries as they are generated.

    Each event is a JSON object with chunk_index, summary_text, and progress info.
    Cached summaries are sent immediately; new ones stream as the AI generates them.
    Sends a final {"done": true} event when all summaries are complete.
    """
    db = await get_db(app)

    # Look up the book's format and filepath (needed for PDF image extraction)
    cursor = await db.execute(
        "SELECT format, filepath FROM books WHERE id = ?", (book_id,)
    )
    book_row = await cursor.fetchone()
    is_pdf = book_row["format"] == "pdf" if book_row else False

    # Resolve the effective summary prompt for this book
    system_prompt = await _resolve_summary_prompt(db, book_id)

    # Load all chunks for this chapter (include page_number for PDF images)
    cursor = await db.execute(
        "SELECT chunk_index, content_text, content_html, page_number FROM chunks WHERE book_id = ? AND chapter_index = ? ORDER BY chunk_index",
        (book_id, chapter_idx),
    )
    chunks = await cursor.fetchall()

    # Load already-cached summaries
    cursor = await db.execute(
        "SELECT chunk_index, summary_text FROM summaries WHERE book_id = ? AND chapter_index = ?",
        (book_id, chapter_idx),
    )
    cached = {row["chunk_index"]: row["summary_text"] for row in await cursor.fetchall()}

    # Count total summarizable chunks (for progress reporting).
    # Prefer structured text (content_html) for better AI context.
    # Include page_number so we can extract images for PDF pages.
    summarizable = [
        (row["chunk_index"], row["content_html"] or row["content_text"], row["page_number"])
        for row in chunks
        if row["content_text"].strip()
    ]
    total_chunks = len(summarizable)

    # Open the PDF once for image extraction; closed when the generator finishes
    pdf_doc = None
    if is_pdf:
        try:
            pdf_doc = fitz.open(str(BASE_DIR / book_row["filepath"]))
        except Exception as e:
            logger.warning("Could not open PDF for image extraction: %s", e)

    async def event_generator():
        completed = 0
        semaphore = asyncio.Semaphore(SUMMARY_CONCURRENCY)

        try:
            for chunk_index, chunk_text, page_num in summarizable:
                # Send cached summaries immediately
                if chunk_index in cached:
                    completed += 1
                    event = {
                        "chunk_index": chunk_index,
                        "summary_text": cached[chunk_index],
                        "completed": completed,
                        "total_chunks": total_chunks,
                        "from_cache": True,
                    }
                    yield f"data: {json.dumps(event)}\n\n"
                    continue

                # Extract images from the PDF page if available
                images = None
                if pdf_doc and page_num:
                    try:
                        images = _extract_page_images(pdf_doc, page_num)
                    except Exception as e:
                        logger.warning("Image extraction failed for page %d: %s", page_num, e)

                # Generate new summary
                try:
                    summary = await _summarize_single_chunk(chunk_text, semaphore, system_prompt, images=images)

                    # Cache it; INSERT OR REPLACE so regeneration overwrites old summaries
                    await db.execute(
                        """
                        INSERT OR REPLACE INTO summaries (book_id, chapter_index, chunk_index, summary_text, model_used)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (book_id, chapter_idx, chunk_index, summary, async_ai_client.model),
                    )
                    await db.commit()

                    completed += 1
                    event = {
                        "chunk_index": chunk_index,
                        "summary_text": summary,
                        "completed": completed,
                        "total_chunks": total_chunks,
                        "from_cache": False,
                    }
                    yield f"data: {json.dumps(event)}\n\n"

                except Exception as e:
                    logger.error(
                        "SSE summary failed for chunk %d: %s", chunk_index, e
                    )
                    completed += 1
                    event = {
                        "chunk_index": chunk_index,
                        "error": str(e),
                        "completed": completed,
                        "total_chunks": total_chunks,
                    }
                    yield f"data: {json.dumps(event)}\n\n"

            # Signal completion (outside the for loop, inside the outer try)
            yield f"data: {json.dumps({'done': True})}\n\n"
        finally:
            if pdf_doc:
                pdf_doc.close()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # prevents nginx/proxy buffering
        },
    )


# ---------------------------------------------------------------------------
# Prompt Management Routes
# ---------------------------------------------------------------------------


@app.get("/api/settings/prompts")
async def get_global_prompts():
    """Return the global default prompts for summary and chat."""
    db = await get_db(app)
    cursor = await db.execute(
        "SELECT key, value FROM settings WHERE key IN ('summary_prompt', 'chat_prompt')"
    )
    rows = {row["key"]: row["value"] for row in await cursor.fetchall()}
    return {
        "summary_prompt": rows.get("summary_prompt", SUMMARY_SYSTEM_PROMPT),
        "chat_prompt": rows.get("chat_prompt", CHAT_SYSTEM_PROMPT),
    }


@app.put("/api/settings/prompts")
async def update_global_prompts(request: Request):
    """Update one or both global default prompts."""
    body = await request.json()
    db = await get_db(app)

    for key in ("summary_prompt", "chat_prompt"):
        if key in body and body[key] is not None:
            val = body[key].strip()
            if not val:
                raise HTTPException(status_code=400, detail=f"{key} cannot be empty")
            await db.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                (key, val),
            )
    await db.commit()
    return {"ok": True}


@app.get("/api/books/{book_id}/prompts")
async def get_book_prompts(book_id: int):
    """
    Return the global prompts and per-book additions for a book.
    The effective prompt sent to the AI is global + per-book additions.
    """
    db = await get_db(app)

    # Global prompts
    cursor = await db.execute(
        "SELECT key, value FROM settings WHERE key IN ('summary_prompt', 'chat_prompt')"
    )
    globals_ = {row["key"]: row["value"] for row in await cursor.fetchall()}

    # Per-book additions
    cursor = await db.execute(
        "SELECT summary_prompt, chat_prompt FROM books WHERE id = ?", (book_id,)
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Book not found")

    return {
        "summary_prompt_global": globals_.get("summary_prompt", SUMMARY_SYSTEM_PROMPT),
        "summary_prompt_book": row["summary_prompt"] or "",
        "chat_prompt_global": globals_.get("chat_prompt", CHAT_SYSTEM_PROMPT),
        "chat_prompt_book": row["chat_prompt"] or "",
    }


@app.put("/api/books/{book_id}/prompts")
async def update_book_prompts(book_id: int, request: Request):
    """
    Update per-book prompt additions for summary and/or chat.
    Empty string or null clears the per-book additions.
    """
    body = await request.json()
    db = await get_db(app)

    updates = {}
    for key in ("summary_prompt", "chat_prompt"):
        if key in body:
            val = body[key]
            # Normalize: empty string or null both mean "no book additions"
            updates[key] = val.strip() if val else None

    if updates:
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        await db.execute(
            f"UPDATE books SET {set_clause} WHERE id = ?",
            (*updates.values(), book_id),
        )
        await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Summary Management Routes (delete, status, generate-all)
# ---------------------------------------------------------------------------


@app.delete("/api/books/{book_id}/chapters/{chapter_idx}/summaries")
async def delete_chapter_summaries(book_id: int, chapter_idx: int):
    """Delete all cached summaries for a single chapter (enables regeneration)."""
    db = await get_db(app)
    cursor = await db.execute(
        "DELETE FROM summaries WHERE book_id = ? AND chapter_index = ?",
        (book_id, chapter_idx),
    )
    await db.commit()
    return {"deleted": cursor.rowcount}


@app.delete("/api/books/{book_id}/summaries")
async def delete_book_summaries(book_id: int):
    """Delete all cached summaries for an entire book."""
    db = await get_db(app)
    cursor = await db.execute(
        "DELETE FROM summaries WHERE book_id = ?", (book_id,)
    )
    await db.commit()
    return {"deleted": cursor.rowcount}


@app.get("/api/books/{book_id}/summary-status")
async def get_summary_status(book_id: int):
    """
    Return per-chapter summary progress: how many chunks exist vs. how many
    have been summarized. Used to power the "Generate All" progress UI.
    """
    db = await get_db(app)

    # Get chapter list
    cursor = await db.execute(
        "SELECT chapter_index, title FROM chapters WHERE book_id = ? ORDER BY chapter_index",
        (book_id,),
    )
    chapters = await cursor.fetchall()

    # Count chunks per chapter
    cursor = await db.execute(
        """
        SELECT chapter_index, COUNT(*) as cnt
        FROM chunks
        WHERE book_id = ? AND content_text != ''
        GROUP BY chapter_index
        """,
        (book_id,),
    )
    chunk_counts = {row["chapter_index"]: row["cnt"] for row in await cursor.fetchall()}

    # Count summaries per chapter
    cursor = await db.execute(
        """
        SELECT chapter_index, COUNT(*) as cnt
        FROM summaries
        WHERE book_id = ?
        GROUP BY chapter_index
        """,
        (book_id,),
    )
    summary_counts = {row["chapter_index"]: row["cnt"] for row in await cursor.fetchall()}

    total_chunks = 0
    total_summarized = 0
    chapter_status = []
    for ch in chapters:
        idx = ch["chapter_index"]
        chunks_n = chunk_counts.get(idx, 0)
        summarized_n = summary_counts.get(idx, 0)
        total_chunks += chunks_n
        total_summarized += summarized_n
        chapter_status.append({
            "chapter_index": idx,
            "title": ch["title"],
            "total_chunks": chunks_n,
            "summarized": summarized_n,
        })

    return {
        "chapters": chapter_status,
        "total_chunks": total_chunks,
        "total_summarized": total_summarized,
    }


@app.get("/api/books/{book_id}/summarize-all/stream")
async def summarize_all_chapters_stream(book_id: int):
    """
    SSE endpoint that generates summaries for ALL chapters in a book.
    Processes chapters sequentially, with SUMMARY_CONCURRENCY concurrent
    chunk summaries within each chapter. Sends progress events for each
    chunk and a final done event.
    """
    db = await get_db(app)

    # Look up the book's format and filepath (needed for PDF image extraction)
    cursor = await db.execute(
        "SELECT format, filepath FROM books WHERE id = ?", (book_id,)
    )
    book_row = await cursor.fetchone()
    is_pdf = book_row["format"] == "pdf" if book_row else False

    # Resolve prompt once for the whole book
    system_prompt = await _resolve_summary_prompt(db, book_id)

    # Load all chapters
    cursor = await db.execute(
        "SELECT chapter_index, title FROM chapters WHERE book_id = ? ORDER BY chapter_index",
        (book_id,),
    )
    chapters = await cursor.fetchall()

    # Load all chunks grouped by chapter (only those with content).
    # Include page_number for PDF image extraction.
    cursor = await db.execute(
        """
        SELECT chapter_index, chunk_index, content_text, content_html, page_number
        FROM chunks
        WHERE book_id = ? AND content_text != ''
        ORDER BY chapter_index, chunk_index
        """,
        (book_id,),
    )
    all_chunks = await cursor.fetchall()

    # Group chunks by chapter
    chunks_by_chapter = {}
    for row in all_chunks:
        ci = row["chapter_index"]
        if ci not in chunks_by_chapter:
            chunks_by_chapter[ci] = []
        chunks_by_chapter[ci].append(row)

    # Load all existing summaries to skip cached ones
    cursor = await db.execute(
        "SELECT chapter_index, chunk_index FROM summaries WHERE book_id = ?",
        (book_id,),
    )
    cached_set = {(row["chapter_index"], row["chunk_index"]) for row in await cursor.fetchall()}

    # Count totals for progress reporting
    total_chunks = len(all_chunks)
    overall_completed = 0

    # Open the PDF once for image extraction across all chapters
    pdf_doc = None
    if is_pdf:
        try:
            pdf_doc = fitz.open(str(BASE_DIR / book_row["filepath"]))
        except Exception as e:
            logger.warning("Could not open PDF for image extraction: %s", e)

    async def event_generator():
        nonlocal overall_completed
        semaphore = asyncio.Semaphore(SUMMARY_CONCURRENCY)

        try:
            for ch in chapters:
                ch_idx = ch["chapter_index"]
                ch_title = ch["title"]
                ch_chunks = chunks_by_chapter.get(ch_idx, [])

                for row in ch_chunks:
                    chunk_index = row["chunk_index"]
                    chunk_text = row["content_html"] or row["content_text"]
                    page_num = row["page_number"]

                    # Skip already-cached summaries
                    if (ch_idx, chunk_index) in cached_set:
                        overall_completed += 1
                        event = {
                            "chapter_index": ch_idx,
                            "chapter_title": ch_title,
                            "chunk_index": chunk_index,
                            "from_cache": True,
                            "overall_completed": overall_completed,
                            "overall_total": total_chunks,
                        }
                        yield f"data: {json.dumps(event)}\n\n"
                        continue

                    # Extract images from the PDF page if available
                    images = None
                    if pdf_doc and page_num:
                        try:
                            images = _extract_page_images(pdf_doc, page_num)
                        except Exception as e:
                            logger.warning("Image extraction failed for page %d: %s", page_num, e)

                    # Generate new summary
                    try:
                        summary = await _summarize_single_chunk(chunk_text, semaphore, system_prompt, images=images)
                        await db.execute(
                            """
                            INSERT OR REPLACE INTO summaries (book_id, chapter_index, chunk_index, summary_text, model_used)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (book_id, ch_idx, chunk_index, summary, async_ai_client.model),
                        )
                        await db.commit()

                        overall_completed += 1
                        event = {
                            "chapter_index": ch_idx,
                            "chapter_title": ch_title,
                            "chunk_index": chunk_index,
                            "summary_text": summary,
                            "from_cache": False,
                            "overall_completed": overall_completed,
                            "overall_total": total_chunks,
                        }
                        yield f"data: {json.dumps(event)}\n\n"

                    except Exception as e:
                        logger.error(
                            "Generate-all failed for book=%d ch=%d chunk=%d: %s",
                            book_id, ch_idx, chunk_index, e,
                        )
                        overall_completed += 1
                        event = {
                            "chapter_index": ch_idx,
                            "chapter_title": ch_title,
                            "chunk_index": chunk_index,
                            "error": str(e),
                            "overall_completed": overall_completed,
                            "overall_total": total_chunks,
                        }
                        yield f"data: {json.dumps(event)}\n\n"

            # Signal completion
            yield f"data: {json.dumps({'done': True})}\n\n"
        finally:
            if pdf_doc:
                pdf_doc.close()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# Reading Position Routes
# ---------------------------------------------------------------------------


@app.get("/api/books/{book_id}/position")
async def get_reading_position(book_id: int):
    """
    Get the saved reading position for a book.
    Returns defaults (chapter 0, scroll 0.0) if no position has been saved yet.
    """
    db = await get_db(app)

    # Verify book exists
    cursor = await db.execute("SELECT id FROM books WHERE id = ?", (book_id,))
    if not await cursor.fetchone():
        raise HTTPException(status_code=404, detail="Book not found")

    cursor = await db.execute(
        "SELECT chapter_index, scroll_position, last_read_at FROM reading_position WHERE book_id = ?",
        (book_id,),
    )
    row = await cursor.fetchone()

    if row:
        return {
            "chapter_index": row["chapter_index"],
            "scroll_position": row["scroll_position"],
            "last_read_at": row["last_read_at"],
        }

    # No saved position yet
    return {
        "chapter_index": 0,
        "scroll_position": 0.0,
        "last_read_at": None,
    }


@app.put("/api/books/{book_id}/position")
async def save_reading_position(book_id: int, body: PositionUpdate):
    """
    Save the current reading position for a book.
    Uses INSERT OR REPLACE so it works for both first save and updates.
    Called by the frontend on scroll (debounced) and chapter navigation.
    """
    db = await get_db(app)

    # Verify book exists
    cursor = await db.execute("SELECT id FROM books WHERE id = ?", (book_id,))
    if not await cursor.fetchone():
        raise HTTPException(status_code=404, detail="Book not found")

    await db.execute(
        """
        INSERT OR REPLACE INTO reading_position (book_id, chapter_index, scroll_position, last_read_at)
        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
        """,
        (book_id, body.chapter_index, body.scroll_position),
    )
    await db.commit()

    return {"status": "saved"}


# ---------------------------------------------------------------------------
# Chat Routes
# ---------------------------------------------------------------------------


@app.post("/api/books/{book_id}/chat")
async def send_chat_message(book_id: int, body: ChatMessage):
    """
    Send a chat message about a specific chapter.

    Loads the full chapter text as context, retrieves chat history for this
    book + chapter, calls Claude with the assembled conversation, stores both
    the user message and assistant response, and returns the response.
    """
    db = await get_db(app)

    # Load chapter text for context
    cursor = await db.execute(
        "SELECT content_text FROM chapters WHERE book_id = ? AND chapter_index = ?",
        (book_id, body.chapter_index),
    )
    chapter_row = await cursor.fetchone()
    if not chapter_row:
        raise HTTPException(status_code=404, detail="Chapter not found")

    chapter_text = chapter_row["content_text"]

    # Load all chapter titles to give the AI the full book structure
    cursor = await db.execute(
        "SELECT chapter_index, title FROM chapters WHERE book_id = ? ORDER BY chapter_index",
        (book_id,),
    )
    toc_rows = await cursor.fetchall()
    toc = "\n".join(
        f"{row['chapter_index'] + 1}. {row['title']}" for row in toc_rows
    )

    # Build the system prompt: editable rules (global + per-book) plus
    # the book's TOC and current chapter text appended by the system
    chat_rules = await _resolve_chat_prompt(db, book_id)
    system_prompt = (
        chat_rules
        + f"\n\nBook table of contents:\n{toc}"
        + f"\n\nCurrent chapter content:\n{chapter_text}"
    )

    # Load existing chat history for this book + chapter
    cursor = await db.execute(
        "SELECT role, content FROM chat_history WHERE book_id = ? AND chapter_index = ? ORDER BY created_at",
        (book_id, body.chapter_index),
    )
    history_rows = await cursor.fetchall()

    # Assemble the messages array: prior history + new user message
    messages = [{"role": row["role"], "content": row["content"]} for row in history_rows]
    messages.append({"role": "user", "content": body.message})

    # Call the AI provider
    try:
        collected = []
        async for text in async_ai_client.stream_completion(
            system_prompt=system_prompt,
            user_message=None,  # Using messages instead
            messages=messages,
        ):
            collected.append(text)
        assistant_reply = "".join(collected)
    except Exception as e:
        logger.error("Chat API call failed: %s", e)
        raise HTTPException(status_code=502, detail=f"AI service error: {e}")

    # Store both the user message and assistant response
    await db.execute(
        "INSERT INTO chat_history (book_id, chapter_index, role, content) VALUES (?, ?, 'user', ?)",
        (book_id, body.chapter_index, body.message),
    )
    await db.execute(
        "INSERT INTO chat_history (book_id, chapter_index, role, content) VALUES (?, ?, 'assistant', ?)",
        (book_id, body.chapter_index, assistant_reply),
    )
    await db.commit()

    return {"response": assistant_reply}


@app.get("/api/books/{book_id}/chat/{chapter_idx}")
async def get_chat_history(book_id: int, chapter_idx: int):
    """Return the full chat history for a specific book + chapter."""
    db = await get_db(app)

    cursor = await db.execute(
        "SELECT role, content, created_at FROM chat_history WHERE book_id = ? AND chapter_index = ? ORDER BY created_at",
        (book_id, chapter_idx),
    )
    rows = await cursor.fetchall()

    return {
        "messages": [
            {
                "role": row["role"],
                "content": row["content"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]
    }


# ---------------------------------------------------------------------------
# Entry Point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # reload=True is useful during development; the container CMD runs uvicorn directly
    uvicorn.run(
        "server:app",
        host="0.0.0.0",
        port=8899,
        log_level="info",
    )
