/* ==========================================================================
   AI Ebook Reader - Frontend Application

   Single-page app with two views:
     1. Library: list uploaded books, upload new ones
     2. Reader: two-pane layout (book content + AI summaries) with chat

   No framework, no build step. Vanilla JS talking to the FastAPI backend.
   ========================================================================== */

// ---------------------------------------------------------------------------
// Application State
// ---------------------------------------------------------------------------

const state = {
    currentBook: null,       // {id, title, author, format, ...}
    currentChapter: null,    // chapter index (int)
    chapters: [],            // [{chapter_index, title}, ...]
    chunks: [],              // [{chunk_index, chunk_type, content_text, content_html}, ...]
    summaries: {},           // {chunk_index: summary_text, ...}
    chatHistory: [],         // [{role, content, created_at}, ...]
    pdfDoc: null,            // pdf.js document instance (for PDF books)
    activeChunkIndices: new Set(), // currently visible chunk indices (current chapter)
    loadedChapters: new Set(),     // chapters whose pages are in the book pane
    isLoadingNextChapter: false,   // guard against concurrent auto-loads
    isLoadingPrevChapter: false,   // guard against concurrent prepend-loads
    scrollSentinelObserver: null,  // IntersectionObserver for auto-loading chapters
    isGeneratingAll: false,        // true while "Generate All" is running
    generateAllEvtSource: null,    // EventSource for generate-all stream
    chapterSwitchId: 0,            // incremented on each chapter switch to discard stale async results
    chapterEvtSource: null,        // EventSource for per-chapter summary generation
};

// Debounce timer for saving reading position
let positionSaveTimer = null;

// IntersectionObserver for scroll sync
let chunkObserver = null;

// ---------------------------------------------------------------------------
// DOM References
// ---------------------------------------------------------------------------

const dom = {
    // Views
    libraryView: document.getElementById('library-view'),
    readerView: document.getElementById('reader-view'),

    // Library
    bookGrid: document.getElementById('book-grid'),
    emptyLibrary: document.getElementById('empty-library'),
    fileInput: document.getElementById('file-input'),
    uploadProgress: document.getElementById('upload-progress'),

    // Nav
    btnLibrary: document.getElementById('btn-library'),
    navBookTitle: document.getElementById('nav-book-title'),
    chapterSelect: document.getElementById('chapter-select'),

    // Reader panes
    bookPane: document.getElementById('book-pane'),
    bookContent: document.getElementById('book-content'),
    summaryPane: document.getElementById('summary-pane'),
    summaryContent: document.getElementById('summary-content'),
    btnGenerateSummaries: document.getElementById('btn-generate-summaries'),
    btnGenerateToggle: document.getElementById('btn-generate-toggle'),
    generateMenu: document.getElementById('generate-menu'),
    summaryProgress: document.getElementById('summary-progress'),
    summaryProgressText: document.getElementById('summary-progress-text'),
    summaryProgressFill: document.getElementById('summary-progress-fill'),

    // Prompt editor
    btnPromptEditor: document.getElementById('btn-prompt-editor'),
    promptModal: document.getElementById('prompt-modal'),
    promptModalTitle: document.getElementById('prompt-modal-title'),
    promptSummaryGlobal: document.getElementById('prompt-summary-global'),
    promptSummaryBook: document.getElementById('prompt-summary-book'),
    promptSummaryBookSection: document.getElementById('prompt-summary-book-section'),
    promptChatGlobal: document.getElementById('prompt-chat-global'),
    promptChatBook: document.getElementById('prompt-chat-book'),
    promptChatBookSection: document.getElementById('prompt-chat-book-section'),
    btnPromptSave: document.getElementById('btn-prompt-save'),
    btnPromptCancel: document.getElementById('btn-prompt-cancel'),
    btnPromptClose: document.getElementById('btn-prompt-close'),
    btnGlobalSettings: document.getElementById('btn-global-settings'),

    // Chat
    chatDrawer: document.getElementById('chat-drawer'),
    chatToggle: document.getElementById('chat-toggle'),
    chatToggleIcon: document.getElementById('chat-toggle-icon'),
    chatBody: document.getElementById('chat-body'),
    chatMessages: document.getElementById('chat-messages'),
    chatInput: document.getElementById('chat-input'),
    btnSendChat: document.getElementById('btn-send-chat'),

    // Mobile tabs
    mobileTabs: document.getElementById('mobile-tabs'),
    tabBtns: document.querySelectorAll('.tab-btn'),
};

// ---------------------------------------------------------------------------
// API Helpers
// ---------------------------------------------------------------------------

async function api(path, options = {}) {
    const resp = await fetch(path, options);
    if (!resp.ok) {
        const err = await resp.json().catch(() => ({ detail: resp.statusText }));
        throw new Error(err.detail || 'API error');
    }
    return resp.json();
}

// ---------------------------------------------------------------------------
// Library View
// ---------------------------------------------------------------------------

async function loadLibrary() {
    const data = await api('/api/books');
    const books = data.books;

    dom.bookGrid.innerHTML = '';
    dom.emptyLibrary.style.display = books.length === 0 ? 'block' : 'none';

    for (const book of books) {
        const card = document.createElement('div');
        card.className = 'book-card';
        card.innerHTML = `
            <div class="book-title">${escapeHtml(book.title)}</div>
            <div class="book-author">${escapeHtml(book.author)}</div>
            <div class="book-meta">
                <span class="book-format">${book.format}</span>
                <span>${book.total_chapters} chapters</span>
                <button class="book-delete" data-id="${book.id}" title="Delete">&times; Delete</button>
            </div>
        `;

        // Click card to open reader
        card.addEventListener('click', (e) => {
            if (e.target.classList.contains('book-delete')) return;
            openBook(book);
        });

        // Delete button
        const deleteBtn = card.querySelector('.book-delete');
        deleteBtn.addEventListener('click', async (e) => {
            e.stopPropagation();
            if (!confirm(`Delete "${book.title}"? This cannot be undone.`)) return;
            await api(`/api/books/${book.id}`, { method: 'DELETE' });
            loadLibrary();
        });

        dom.bookGrid.appendChild(card);
    }
}

async function uploadBook(file) {
    dom.uploadProgress.style.display = 'block';
    const fill = dom.uploadProgress.querySelector('.progress-fill');
    fill.classList.add('indeterminate');

    try {
        const formData = new FormData();
        formData.append('file', file);
        const book = await api('/api/books/upload', {
            method: 'POST',
            body: formData,
        });
        fill.classList.remove('indeterminate');
        fill.style.width = '100%';
        await loadLibrary();
        // Brief delay to show completion, then hide
        setTimeout(() => {
            dom.uploadProgress.style.display = 'none';
            fill.style.width = '0%';
        }, 800);
    } catch (err) {
        fill.classList.remove('indeterminate');
        dom.uploadProgress.querySelector('.progress-text').textContent = `Error: ${err.message}`;
        setTimeout(() => { dom.uploadProgress.style.display = 'none'; }, 3000);
    }
}

// ---------------------------------------------------------------------------
// Reader View
// ---------------------------------------------------------------------------

async function openBook(book) {
    state.currentBook = book;

    // Switch to reader view and lock body scroll on mobile
    // (prevents dual scroll containers on some mobile browsers)
    dom.libraryView.style.display = 'none';
    dom.readerView.style.display = 'block';
    document.body.classList.add('reader-open');
    dom.navBookTitle.textContent = book.title;
    dom.chapterSelect.style.display = 'inline-block';

    // Load chapters into the dropdown
    const data = await api(`/api/books/${book.id}/chapters`);
    state.chapters = data.chapters;

    dom.chapterSelect.innerHTML = '';
    for (const ch of state.chapters) {
        const opt = document.createElement('option');
        opt.value = ch.chapter_index;
        opt.textContent = ch.title;
        dom.chapterSelect.appendChild(opt);
    }

    // Restore saved position or default to first chapter
    const pos = await api(`/api/books/${book.id}/position`);
    const startChapter = pos.chapter_index || 0;

    dom.chapterSelect.value = startChapter;

    // On mobile, make the book pane visible BEFORE rendering so that
    // clientWidth is available for canvas sizing (pdf.js needs it)
    switchMobileTab('book');

    await loadChapter(startChapter);

    // Restore scroll position after content is rendered
    if (pos.scroll_position > 0) {
        requestAnimationFrame(() => {
            const scrollTop = (pos.scroll_position / 100) * dom.bookPane.scrollHeight;
            dom.bookPane.scrollTop = scrollTop;
        });
    }
}

async function loadChapter(chapterIdx) {
    // Bump switch ID to invalidate any in-flight soft-switch or prior load
    ++state.chapterSwitchId;

    state.currentChapter = chapterIdx;
    state.summaries = {};
    state.activeChunkIndices.clear();
    state.loadedChapters.clear();
    state.isLoadingNextChapter = false;
    state.isLoadingPrevChapter = false;

    // Cancel any pending soft-switch timer so a stale detectVisibleChapter
    // callback does not fire after this hard chapter switch via dropdown
    if (chapterSwitchTimer) { clearTimeout(chapterSwitchTimer); chapterSwitchTimer = null; }

    // Cancel any in-progress per-chapter summary generation
    if (state.chapterEvtSource) {
        state.chapterEvtSource.close();
        state.chapterEvtSource = null;
    }

    // Clear panes
    dom.bookContent.innerHTML = '<div class="loading-spinner"></div>';
    dom.summaryContent.innerHTML = '<div class="summary-empty">Loading summaries...</div>';
    dom.summaryProgress.style.display = 'none';

    // Load chunks
    const chunkData = await api(`/api/books/${state.currentBook.id}/chapters/${chapterIdx}/chunks`);
    state.chunks = chunkData.chunks;

    state.loadedChapters.add(chapterIdx);

    // Render book content
    if (state.currentBook.format === 'pdf') {
        await renderPdfChapter(chapterIdx);
    } else {
        renderEpubChapter();
    }

    // Load cached summaries if any; auto-generate if none exist
    const summaryData = await api(`/api/books/${state.currentBook.id}/chapters/${chapterIdx}/summaries`);
    if (summaryData.summaries.length > 0) {
        for (const s of summaryData.summaries) {
            state.summaries[s.chunk_index] = s.summary_text;
        }
        renderSummaries();
    } else if (state.chunks.length > 0 && !state.isGeneratingAll) {
        // No cached summaries and not already running generate-all;
        // auto-generate for this chapter
        generateSummaries();
    }
    updateGenerateButtonLabel();

    // Load chat history for this chapter
    const chatData = await api(`/api/books/${state.currentBook.id}/chat/${chapterIdx}`);
    state.chatHistory = chatData.messages;
    renderChatHistory();

    // Set up scroll sync and auto-loading sentinels
    setupScrollSync();
    setupScrollSentinels();

    // Proactively load the NEXT chapter so downward continuous scrolling
    // works immediately. On some mobile browsers, IntersectionObserver and
    // scroll events can be unreliable, so we kick off loading directly after
    // a short delay to let the current chapter's content settle in the DOM.
    // We do NOT preload the previous chapter here because the scroll
    // position adjustment after prepending would shift the user's view.
    if (state.currentBook.format === 'pdf') {
        setTimeout(() => appendNextPdfChapter(), 300);
    }
}

// ---------------------------------------------------------------------------
// EPUB Rendering
// ---------------------------------------------------------------------------

function renderEpubChapter() {
    dom.bookContent.innerHTML = '';
    const bookId = state.currentBook.id;

    for (const chunk of state.chunks) {
        const el = document.createElement('div');
        el.className = 'chunk';
        el.dataset.chunkIndex = chunk.chunk_index;
        el.dataset.chapterIndex = state.currentChapter;

        // Paragraph number badge in the left margin
        const numBadge = document.createElement('span');
        numBadge.className = 'chunk-number';
        numBadge.textContent = chunk.chunk_index + 1;
        el.appendChild(numBadge);

        // Content wrapper so the badge stays outside the text flow
        const content = document.createElement('div');
        if (chunk.content_html) {
            content.innerHTML = chunk.content_html;
        } else {
            content.innerHTML = `<p>${escapeHtml(chunk.content_text)}</p>`;
        }

        // Rewrite image src attributes to use the EPUB resource endpoint
        // so the browser can load images from inside the EPUB archive
        const imgs = content.querySelectorAll('img');
        for (const img of imgs) {
            const src = img.getAttribute('src');
            if (src && !src.startsWith('http') && !src.startsWith('/api/')) {
                img.setAttribute('src', `/api/books/${bookId}/resource/${src}`);
            }
        }

        el.appendChild(content);

        // Click a chunk to scroll the summary pane to its summary
        el.addEventListener('click', () => scrollToSummary(chunk.chunk_index));

        dom.bookContent.appendChild(el);
    }
}

// ---------------------------------------------------------------------------
// PDF Rendering
// ---------------------------------------------------------------------------

// Build the DOM elements for a single PDF page: container div with chunk/
// chapter data attributes, a page-number badge, a canvas for rendering,
// a page-number label, and a click handler that syncs to the summary pane.
// Returns { container, canvas, pageNum } so callers can append the
// container to the DOM and pass the canvas + pageNum to renderPdfPage().
function createPdfPageElement(chunk, chapterIdx) {
    const container = document.createElement('div');
    container.className = 'chunk pdf-page-container';
    container.dataset.chunkIndex = chunk.chunk_index;
    container.dataset.chapterIndex = chapterIdx;

    // Show the actual book page number in the margin badge
    const pageNum = chunk.page_number || (chunk.chunk_index + 1);
    const numBadge = document.createElement('span');
    numBadge.className = 'chunk-number';
    numBadge.textContent = pageNum;
    container.appendChild(numBadge);

    const canvas = document.createElement('canvas');
    container.appendChild(canvas);

    const label = document.createElement('div');
    label.className = 'pdf-page-number';
    label.textContent = `Page ${pageNum}`;
    container.appendChild(label);

    // Click to scroll to the matching summary
    container.addEventListener('click', () => scrollToSummary(chunk.chunk_index));

    return { container, canvas, pageNum };
}

async function renderPdfChapter(chapterIdx) {
    dom.bookContent.innerHTML = '<div class="loading-spinner"></div>';

    // Load the PDF document via pdf.js if not already cached
    if (!state.pdfDoc || state.pdfDoc._bookId !== state.currentBook.id) {
        const loadingTask = pdfjsLib.getDocument(`/api/books/${state.currentBook.id}/file`);
        state.pdfDoc = await loadingTask.promise;
        state.pdfDoc._bookId = state.currentBook.id;
    }

    dom.bookContent.innerHTML = '';

    for (const chunk of state.chunks) {
        const { container, canvas, pageNum } = createPdfPageElement(chunk, chapterIdx);
        dom.bookContent.appendChild(container);

        // Render the actual PDF page onto the canvas
        renderPdfPage(canvas, pageNum);
    }
}

async function renderPdfPage(canvas, pageNumber) {
    try {
        const page = await state.pdfDoc.getPage(pageNumber);

        // Scale the page to fit the pane width (leaving some padding)
        const paneWidth = dom.bookPane.clientWidth - 80;
        const unscaledViewport = page.getViewport({ scale: 1 });
        const scale = paneWidth / unscaledViewport.width;
        const viewport = page.getViewport({ scale: scale });

        // Render at native device resolution for sharp text on high-DPI screens.
        // When dpr > 1, render at higher resolution internally and use CSS to
        // display at the logical size. When dpr = 1, render at viewport size.
        const dpr = window.devicePixelRatio || 1;
        canvas.width = Math.floor(viewport.width * dpr);
        canvas.height = Math.floor(viewport.height * dpr);
        canvas.style.width = viewport.width + 'px';
        canvas.style.height = 'auto';
        canvas.style.aspectRatio = `${viewport.width} / ${viewport.height}`;

        const ctx = canvas.getContext('2d');
        ctx.scale(dpr, dpr);

        await page.render({
            canvasContext: ctx,
            viewport: viewport,
        }).promise;
    } catch (e) {
        // Fallback: show error message on canvas
        const ctx = canvas.getContext('2d');
        canvas.width = 400;
        canvas.height = 40;
        ctx.fillStyle = getComputedStyle(document.body).color;
        ctx.font = '14px sans-serif';
        ctx.fillText(`Failed to render page ${pageNumber}: ${e.message}`, 10, 25);
    }
}

// ---------------------------------------------------------------------------
// Continuous PDF Scrolling
// ---------------------------------------------------------------------------

async function prependPrevPdfChapter() {
    if (state.currentBook?.format !== 'pdf') return;
    if (state.isLoadingPrevChapter) return;

    // Find the chapter before the lowest loaded one
    const minLoaded = Math.min(...state.loadedChapters);
    const prevIdx = minLoaded - 1;
    if (prevIdx < 0) return;

    state.isLoadingPrevChapter = true;
    state.loadedChapters.add(prevIdx);

    try {
        // Fetch chunks for the previous chapter
        const chunkData = await api(
            `/api/books/${state.currentBook.id}/chapters/${prevIdx}/chunks`
        );

        // Build a fragment with all the elements to prepend.
        // Track canvas/page pairs so we can render them after insertion.
        const fragment = document.createDocumentFragment();
        const canvasEntries = [];

        for (const chunk of chunkData.chunks) {
            const { container, canvas, pageNum } = createPdfPageElement(chunk, prevIdx);
            fragment.appendChild(container);
            canvasEntries.push([canvas, pageNum]);
        }

        // Chapter divider after the prepended pages
        const divider = document.createElement('div');
        divider.className = 'chapter-divider';
        divider.textContent = state.chapters[minLoaded].title;
        fragment.appendChild(divider);

        // Anchor-based scroll restoration: find the first chunk the user
        // is currently looking at and record its viewport position. After
        // prepending, we scroll so that same element is back in place.
        // This is immune to concurrent DOM changes (e.g. next-chapter
        // appending at the bottom during our await).
        const firstExistingChunk = dom.bookContent.querySelector('.chunk');
        const anchorOffsetBefore = firstExistingChunk
            ? firstExistingChunk.getBoundingClientRect().top
            : 0;

        // Prepend the fragment (canvases are in the DOM but not yet rendered)
        dom.bookContent.prepend(fragment);

        // Render all PDF pages and WAIT for them to finish so the canvases
        // reach their final dimensions before we restore scroll.
        await Promise.all(canvasEntries.map(([c, p]) => renderPdfPage(c, p)));

        // Restore scroll: put the anchor element back at its original
        // viewport position.
        if (firstExistingChunk) {
            const anchorOffsetAfter = firstExistingChunk.getBoundingClientRect().top;
            dom.bookPane.scrollTop += (anchorOffsetAfter - anchorOffsetBefore);
        }

        // Observe the new chunks for scroll sync
        const newChunks = dom.bookContent.querySelectorAll(
            `.chunk[data-chapter-index="${prevIdx}"]`
        );
        for (const el of newChunks) {
            if (chunkObserver) chunkObserver.observe(el);
        }

        // Move top sentinel to the new start of content
        const topSentinel = document.getElementById('scroll-sentinel-top');
        if (topSentinel) dom.bookContent.prepend(topSentinel);
    } catch (err) {
        console.error('Failed to prepend previous chapter:', err);
        state.loadedChapters.delete(prevIdx);
    } finally {
        state.isLoadingPrevChapter = false;
    }
}

async function appendNextPdfChapter() {
    if (state.currentBook?.format !== 'pdf') return;
    if (state.isLoadingNextChapter) return;

    // Find the next chapter after the highest loaded one
    const maxLoaded = Math.max(...state.loadedChapters);
    const nextIdx = maxLoaded + 1;
    if (nextIdx >= state.chapters.length) return;

    state.isLoadingNextChapter = true;
    state.loadedChapters.add(nextIdx);

    try {
        // Visual divider between chapters
        const divider = document.createElement('div');
        divider.className = 'chapter-divider';
        divider.textContent = state.chapters[nextIdx].title;
        dom.bookContent.appendChild(divider);

        // Fetch chunks for the next chapter
        const chunkData = await api(
            `/api/books/${state.currentBook.id}/chapters/${nextIdx}/chunks`
        );

        // Render each page and append to the book pane
        for (const chunk of chunkData.chunks) {
            const { container, canvas, pageNum } = createPdfPageElement(chunk, nextIdx);
            dom.bookContent.appendChild(container);
            renderPdfPage(canvas, pageNum);

            // Observe for scroll sync
            if (chunkObserver) {
                chunkObserver.observe(container);
            }
        }

        // Move bottom sentinel to the new end of content
        const bottomSentinel = document.getElementById('scroll-sentinel-bottom');
        if (bottomSentinel) dom.bookContent.appendChild(bottomSentinel);
    } catch (err) {
        console.error('Failed to append next chapter:', err);
        state.loadedChapters.delete(nextIdx);
    } finally {
        state.isLoadingNextChapter = false;
    }
}

function setupScrollSentinels() {
    if (state.currentBook?.format !== 'pdf') return;

    if (state.scrollSentinelObserver) state.scrollSentinelObserver.disconnect();

    // Remove any existing sentinels
    document.getElementById('scroll-sentinel-bottom')?.remove();
    document.getElementById('scroll-sentinel-top')?.remove();

    // Create invisible sentinel elements at the top and bottom of the content
    const top = document.createElement('div');
    top.id = 'scroll-sentinel-top';
    top.style.height = '1px';
    dom.bookContent.prepend(top);

    const bottom = document.createElement('div');
    bottom.id = 'scroll-sentinel-bottom';
    bottom.style.height = '1px';
    dom.bookContent.appendChild(bottom);

    // When a sentinel scrolls into view (with 500px margin), load the
    // adjacent chapter. Uses dom.bookPane as the intersection root so
    // it works correctly on mobile where the book pane is the sole
    // scroll container (body scroll is locked via CSS).
    state.scrollSentinelObserver = new IntersectionObserver(
        (entries) => {
            for (const entry of entries) {
                if (!entry.isIntersecting) continue;
                if (entry.target.id === 'scroll-sentinel-bottom') {
                    appendNextPdfChapter();
                } else if (entry.target.id === 'scroll-sentinel-top') {
                    prependPrevPdfChapter();
                }
            }
        },
        { root: dom.bookPane, rootMargin: '500px' }
    );

    state.scrollSentinelObserver.observe(top);
    state.scrollSentinelObserver.observe(bottom);
}

let chapterSwitchTimer = null;

function detectVisibleChapter() {
    if (!state.currentBook || state.loadedChapters.size <= 1) return;

    // Find the chunk element near the top of the visible book pane
    const paneRect = dom.bookPane.getBoundingClientRect();
    const probeY = paneRect.top + 120;
    const probeX = paneRect.left + paneRect.width / 2;
    const el = document.elementFromPoint(probeX, probeY);
    const chunkEl = el?.closest('.chunk');
    if (!chunkEl || !chunkEl.dataset.chapterIndex) return;

    const chapIdx = parseInt(chunkEl.dataset.chapterIndex, 10);
    if (chapIdx !== state.currentChapter) {
        // Debounce to avoid rapid switching during fast scrolling
        if (chapterSwitchTimer) clearTimeout(chapterSwitchTimer);
        chapterSwitchTimer = setTimeout(() => switchToChapterSoft(chapIdx), 300);
    }
}

async function switchToChapterSoft(chapterIdx) {
    if (chapterIdx === state.currentChapter) return;

    // Bump the switch ID so any in-flight older call knows it is stale
    const switchId = ++state.chapterSwitchId;

    state.currentChapter = chapterIdx;
    state.activeChunkIndices.clear();
    dom.chapterSelect.value = chapterIdx;

    // Cancel any in-progress per-chapter summary generation
    if (state.chapterEvtSource) {
        state.chapterEvtSource.close();
        state.chapterEvtSource = null;
    }

    // Load chunks for the new chapter (needed for summary page number lookups)
    const chunkData = await api(
        `/api/books/${state.currentBook.id}/chapters/${chapterIdx}/chunks`
    );
    // If another switch started while we were awaiting, discard our results
    if (switchId !== state.chapterSwitchId) return;
    state.chunks = chunkData.chunks;

    // Load cached summaries for the new chapter
    state.summaries = {};
    const summaryData = await api(
        `/api/books/${state.currentBook.id}/chapters/${chapterIdx}/summaries`
    );
    if (switchId !== state.chapterSwitchId) return;
    for (const s of summaryData.summaries) {
        state.summaries[s.chunk_index] = s.summary_text;
    }
    renderSummaries();
    updateGenerateButtonLabel();

    // Recalculate which chunks of the new chapter are visible
    const paneRect = dom.bookPane.getBoundingClientRect();
    const chunkEls = dom.bookContent.querySelectorAll(
        `.chunk[data-chapter-index="${chapterIdx}"]`
    );
    for (const el of chunkEls) {
        const rect = el.getBoundingClientRect();
        if (rect.bottom > paneRect.top && rect.top < paneRect.bottom) {
            state.activeChunkIndices.add(parseInt(el.dataset.chunkIndex, 10));
        }
    }
    highlightActiveSummaries();

    // Load chat history for the new chapter
    const chatData = await api(`/api/books/${state.currentBook.id}/chat/${chapterIdx}`);
    if (switchId !== state.chapterSwitchId) return;
    state.chatHistory = chatData.messages;
    renderChatHistory();
}

// ---------------------------------------------------------------------------
// Summary Rendering & Generation
// ---------------------------------------------------------------------------

function renderSummaries() {
    dom.summaryContent.innerHTML = '';

    for (const chunk of state.chunks) {
        const idx = chunk.chunk_index;
        const summaryText = state.summaries[idx];

        if (!summaryText) continue;

        // Reuse the same card builder so numbering and click handlers are consistent
        appendSummaryCard(idx, summaryText);
    }

    if (dom.summaryContent.children.length === 0) {
        dom.summaryContent.innerHTML = '<div class="summary-empty">No summaries yet. Click "Generate" to create them.</div>';
    }
}

async function generateSummaries({ regenerate = false } = {}) {
    const bookId = state.currentBook.id;
    const chapterIdx = state.currentChapter;

    // If regenerating, delete cached summaries first
    if (regenerate) {
        await api(`/api/books/${bookId}/chapters/${chapterIdx}/summaries`, {
            method: 'DELETE',
        });
    }

    dom.btnGenerateSummaries.disabled = true;
    dom.btnGenerateSummaries.textContent = 'Generating...';
    dom.summaryProgress.style.display = 'block';
    dom.summaryContent.innerHTML = '';
    state.summaries = {};

    // Cancel any prior per-chapter generation before starting a new one
    if (state.chapterEvtSource) {
        state.chapterEvtSource.close();
        state.chapterEvtSource = null;
    }

    // Capture which chapter this generation is for so the onmessage
    // callback can discard events if the user switched chapters.
    const targetChapter = chapterIdx;

    // Use SSE stream so summaries appear as they're generated
    const evtSource = new EventSource(
        `/api/books/${bookId}/chapters/${chapterIdx}/summarize/stream`
    );
    state.chapterEvtSource = evtSource;

    evtSource.onmessage = (event) => {
        const data = JSON.parse(event.data);

        if (data.done) {
            evtSource.close();
            if (state.chapterEvtSource === evtSource) state.chapterEvtSource = null;
            // Only update UI if we are still on the same chapter
            if (state.currentChapter === targetChapter) {
                dom.btnGenerateSummaries.disabled = false;
                updateGenerateButtonLabel();
                dom.summaryProgress.style.display = 'none';
            }
            return;
        }

        // Discard events if the user has switched away from this chapter
        if (state.currentChapter !== targetChapter) {
            evtSource.close();
            if (state.chapterEvtSource === evtSource) state.chapterEvtSource = null;
            return;
        }

        if (data.error) {
            console.error(`Summary error for chunk ${data.chunk_index}:`, data.error);
        } else {
            state.summaries[data.chunk_index] = data.summary_text;
            appendSummaryCard(data.chunk_index, data.summary_text);
        }

        // Update progress
        const pct = Math.round((data.completed / data.total_chunks) * 100);
        dom.summaryProgressText.textContent = `${data.completed} / ${data.total_chunks}`;
        dom.summaryProgressFill.style.width = `${pct}%`;
    };

    evtSource.onerror = () => {
        evtSource.close();
        if (state.chapterEvtSource === evtSource) state.chapterEvtSource = null;
        if (state.currentChapter === targetChapter) {
            dom.btnGenerateSummaries.disabled = false;
            updateGenerateButtonLabel();
            dom.summaryProgress.style.display = 'none';
        }
    };
}

// Update the primary button label based on whether summaries exist
function updateGenerateButtonLabel() {
    const hasSummaries = Object.keys(state.summaries).length > 0;
    dom.btnGenerateSummaries.textContent = hasSummaries ? 'Regenerate' : 'Generate';
}

// Generate summaries for ALL chapters in the book
async function generateAllChapters() {
    if (state.isGeneratingAll) return;

    const bookId = state.currentBook.id;

    // Fetch summary status to show progress context
    const status = await api(`/api/books/${bookId}/summary-status`);
    const remaining = status.total_chunks - status.total_summarized;

    if (remaining === 0) {
        // All chapters already summarized; offer to regenerate instead
        if (!confirm(`All ${status.total_chunks} chunks are already summarized. Delete all and regenerate?`)) {
            return;
        }
        await api(`/api/books/${bookId}/summaries`, { method: 'DELETE' });
    } else if (remaining > 0) {
        if (!confirm(`Generate summaries for ${remaining} remaining chunks across ${status.chapters.length} chapters?`)) {
            return;
        }
    }

    state.isGeneratingAll = true;
    dom.btnGenerateSummaries.disabled = true;
    dom.btnGenerateSummaries.textContent = 'Generating...';

    // Add a persistent progress bar for generate-all
    let progressDiv = dom.summaryContent.querySelector('.generate-all-progress');
    if (!progressDiv) {
        progressDiv = document.createElement('div');
        progressDiv.className = 'generate-all-progress';
        progressDiv.innerHTML = '<div class="progress-label">Generating all chapters...</div>'
            + '<div class="progress-bar"><div class="progress-fill" id="generate-all-fill"></div></div>';
        dom.summaryContent.prepend(progressDiv);
    }

    const evtSource = new EventSource(`/api/books/${bookId}/summarize-all/stream`);
    state.generateAllEvtSource = evtSource;

    evtSource.onmessage = (event) => {
        const data = JSON.parse(event.data);

        if (data.done) {
            evtSource.close();
            state.isGeneratingAll = false;
            state.generateAllEvtSource = null;
            dom.btnGenerateSummaries.disabled = false;
            updateGenerateButtonLabel();
            progressDiv?.remove();
            return;
        }

        // Update progress bar
        const pct = Math.round((data.overall_completed / data.overall_total) * 100);
        const label = progressDiv?.querySelector('.progress-label');
        const fill = progressDiv?.querySelector('.progress-fill');
        if (label) label.textContent = `${data.chapter_title || 'Chapter ' + data.chapter_index} -- ${data.overall_completed}/${data.overall_total} (${pct}%)`;
        if (fill) fill.style.width = `${pct}%`;

        // If this chunk belongs to the currently viewed chapter, add its summary
        if (data.chapter_index === state.currentChapter && data.summary_text) {
            state.summaries[data.chunk_index] = data.summary_text;
            appendSummaryCard(data.chunk_index, data.summary_text);
        }
    };

    evtSource.onerror = () => {
        evtSource.close();
        state.isGeneratingAll = false;
        state.generateAllEvtSource = null;
        dom.btnGenerateSummaries.disabled = false;
        updateGenerateButtonLabel();
        progressDiv?.remove();
    };
}

// ---------------------------------------------------------------------------
// Prompt Editor
// ---------------------------------------------------------------------------

// Track whether we're in 'book' mode (reader view) or 'global' mode (library)
let promptEditMode = 'book';

async function openPromptEditor() {
    promptEditMode = 'book';
    dom.promptModalTitle.textContent = 'Prompts';

    // Show book-specific sections
    dom.promptSummaryBookSection.style.display = 'block';
    dom.promptChatBookSection.style.display = 'block';

    // Load global + per-book prompts
    const data = await api(`/api/books/${state.currentBook.id}/prompts`);
    dom.promptSummaryGlobal.value = data.summary_prompt_global;
    dom.promptSummaryBook.value = data.summary_prompt_book;
    dom.promptChatGlobal.value = data.chat_prompt_global;
    dom.promptChatBook.value = data.chat_prompt_book;

    dom.promptModal.style.display = 'flex';
}

async function openGlobalPromptEditor() {
    promptEditMode = 'global';
    dom.promptModalTitle.textContent = 'Default Prompts';

    // Hide book-specific sections (no book selected)
    dom.promptSummaryBookSection.style.display = 'none';
    dom.promptChatBookSection.style.display = 'none';

    // Load global prompts
    const data = await api('/api/settings/prompts');
    dom.promptSummaryGlobal.value = data.summary_prompt;
    dom.promptChatGlobal.value = data.chat_prompt;

    dom.promptModal.style.display = 'flex';
}

function closePromptModal() {
    dom.promptModal.style.display = 'none';
}

async function savePrompt() {
    // Always save the global prompts
    const summaryGlobal = dom.promptSummaryGlobal.value.trim();
    const chatGlobal = dom.promptChatGlobal.value.trim();
    if (!summaryGlobal || !chatGlobal) {
        alert('Global prompts cannot be empty.');
        return;
    }

    await api('/api/settings/prompts', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            summary_prompt: summaryGlobal,
            chat_prompt: chatGlobal,
        }),
    });

    // Save per-book additions if in book mode
    if (promptEditMode === 'book' && state.currentBook) {
        await api(`/api/books/${state.currentBook.id}/prompts`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                summary_prompt: dom.promptSummaryBook.value,
                chat_prompt: dom.promptChatBook.value,
            }),
        });
    }

    closePromptModal();
}

function appendSummaryCard(chunkIndex, summaryText) {
    // Remove "no summaries" placeholder if present
    const empty = dom.summaryContent.querySelector('.summary-empty');
    if (empty) empty.remove();

    const card = document.createElement('div');
    card.className = 'summary-card';
    card.dataset.chunkIndex = chunkIndex;

    const label = document.createElement('div');
    label.className = 'summary-label';

    // Badge showing position within chapter (e.g. "3/12")
    const badge = document.createElement('span');
    badge.className = 'label-number';
    badge.textContent = `${chunkIndex + 1}/${state.chunks.length}`;
    label.appendChild(badge);

    // For PDFs, also show the actual book page number
    let labelStr;
    if (state.currentBook.format === 'pdf') {
        const chunk = state.chunks.find(c => c.chunk_index === chunkIndex);
        const pageNum = chunk && chunk.page_number ? chunk.page_number : chunkIndex + 1;
        labelStr = `Page ${pageNum}`;
    } else {
        labelStr = `Paragraph ${chunkIndex + 1}`;
    }
    const labelText = document.createTextNode(labelStr);
    label.appendChild(labelText);

    const text = document.createElement('div');
    text.className = 'summary-text';
    // Render with paragraph breaks and bullet points preserved
    text.innerHTML = formatSummaryText(summaryText);

    card.appendChild(label);
    card.appendChild(text);
    dom.summaryContent.appendChild(card);

    // Click a summary card to scroll the book pane to that chunk
    card.addEventListener('click', () => scrollToChunk(chunkIndex));

    // If this chunk is currently visible, highlight it
    if (state.activeChunkIndices.has(chunkIndex)) {
        card.classList.add('active');
    }
}

// Scroll the summary pane to show the summary for a specific chunk
function scrollToSummary(chunkIndex) {
    const card = dom.summaryContent.querySelector(
        `.summary-card[data-chunk-index="${chunkIndex}"]`
    );
    if (card) {
        card.scrollIntoView({ behavior: 'smooth', block: 'center' });
        // Brief highlight flash
        card.classList.add('active');
        setTimeout(() => {
            if (!state.activeChunkIndices.has(chunkIndex)) {
                card.classList.remove('active');
            }
        }, 1500);
    }
}

// Scroll the book pane to show a specific chunk
function scrollToChunk(chunkIndex) {
    const chunkEl = dom.bookContent.querySelector(
        `.chunk[data-chapter-index="${state.currentChapter}"][data-chunk-index="${chunkIndex}"]`
    );
    if (chunkEl) {
        chunkEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
}

// ---------------------------------------------------------------------------
// Scroll Sync
// ---------------------------------------------------------------------------

function setupScrollSync() {
    // Disconnect any previous observer
    if (chunkObserver) {
        chunkObserver.disconnect();
    }

    // Observe all chunk elements in the book pane
    chunkObserver = new IntersectionObserver(
        (entries) => {
            for (const entry of entries) {
                const idx = parseInt(entry.target.dataset.chunkIndex, 10);
                const chapIdx = parseInt(entry.target.dataset.chapterIndex, 10);
                if (entry.isIntersecting) {
                    entry.target.classList.add('active');
                    // Only track active indices for the current chapter
                    if (chapIdx === state.currentChapter) {
                        state.activeChunkIndices.add(idx);
                    }
                } else {
                    entry.target.classList.remove('active');
                    if (chapIdx === state.currentChapter) {
                        state.activeChunkIndices.delete(idx);
                    }
                }
            }
            highlightActiveSummaries();
            debounceSavePosition();
        },
        {
            root: dom.bookPane,
            threshold: 0.3,
        }
    );

    const chunkEls = dom.bookContent.querySelectorAll('.chunk');
    for (const el of chunkEls) {
        chunkObserver.observe(el);
    }
}

function highlightActiveSummaries() {
    // Remove active from all summary cards
    const cards = dom.summaryContent.querySelectorAll('.summary-card');
    for (const card of cards) {
        card.classList.remove('active');
    }

    // Highlight and scroll to the first active summary
    let firstActive = null;
    for (const idx of state.activeChunkIndices) {
        const card = dom.summaryContent.querySelector(`.summary-card[data-chunk-index="${idx}"]`);
        if (card) {
            card.classList.add('active');
            if (!firstActive) firstActive = card;
        }
    }

    // Scroll the summary pane to show the active summary,
    // but only when the user is interacting with the book pane
    // (avoids fighting the user's scroll in the summary pane)
    if (firstActive && activeScrollPane !== 'summary') {
        firstActive.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
}

// ---------------------------------------------------------------------------
// Bidirectional Scroll Sync (desktop)
// ---------------------------------------------------------------------------

// Track which pane the user is actively scrolling so we sync in one
// direction at a time (prevents infinite scroll loops between panes).
let activeScrollPane = 'book';

dom.bookPane.addEventListener('mouseenter', () => { activeScrollPane = 'book'; });
dom.bookPane.addEventListener('click', () => { activeScrollPane = 'book'; });
dom.summaryPane.addEventListener('mouseenter', () => { activeScrollPane = 'summary'; });
dom.summaryPane.addEventListener('click', () => { activeScrollPane = 'summary'; });

// When the user scrolls the summary pane, find the centered summary card
// and scroll the book pane to the corresponding chunk.
dom.summaryPane.addEventListener('scroll', () => {
    if (activeScrollPane !== 'summary') return;

    // Find the summary card nearest the vertical center of the summary pane
    const paneRect = dom.summaryPane.getBoundingClientRect();
    const centerY = paneRect.top + paneRect.height / 2;
    const centerX = paneRect.left + paneRect.width / 2;
    const el = document.elementFromPoint(centerX, centerY);
    const card = el?.closest('.summary-card');
    if (!card) return;

    const chunkIndex = parseInt(card.dataset.chunkIndex, 10);
    if (isNaN(chunkIndex)) return;

    // Scroll book pane to that chunk
    const chunkEl = dom.bookContent.querySelector(
        `.chunk[data-chapter-index="${state.currentChapter}"][data-chunk-index="${chunkIndex}"]`
    );
    if (chunkEl) {
        chunkEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
});

// ---------------------------------------------------------------------------
// Reading Position
// ---------------------------------------------------------------------------

function debounceSavePosition() {
    if (positionSaveTimer) clearTimeout(positionSaveTimer);
    positionSaveTimer = setTimeout(savePosition, 2000);
}

async function savePosition() {
    if (!state.currentBook || state.currentChapter === null) return;

    const scrollPct = dom.bookPane.scrollHeight > 0
        ? (dom.bookPane.scrollTop / dom.bookPane.scrollHeight) * 100
        : 0;

    try {
        await api(`/api/books/${state.currentBook.id}/position`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                chapter_index: state.currentChapter,
                scroll_position: scrollPct,
            }),
        });
    } catch (e) {
        console.error('Failed to save position:', e);
    }
}

// ---------------------------------------------------------------------------
// Chat
// ---------------------------------------------------------------------------

function renderChatHistory() {
    dom.chatMessages.innerHTML = '';
    for (const msg of state.chatHistory) {
        appendChatMessage(msg.role, msg.content);
    }
}

function appendChatMessage(role, content) {
    const el = document.createElement('div');
    el.className = `chat-msg ${role}`;
    el.textContent = content;
    dom.chatMessages.appendChild(el);
    dom.chatMessages.scrollTop = dom.chatMessages.scrollHeight;
}

async function sendChatMessage() {
    const message = dom.chatInput.value.trim();
    if (!message || !state.currentBook || state.currentChapter === null) return;

    dom.chatInput.value = '';
    dom.btnSendChat.disabled = true;

    // Show user message immediately
    appendChatMessage('user', message);

    // Show typing indicator
    const typing = document.createElement('div');
    typing.className = 'chat-typing';
    typing.textContent = 'Thinking...';
    dom.chatMessages.appendChild(typing);
    dom.chatMessages.scrollTop = dom.chatMessages.scrollHeight;

    try {
        const data = await api(`/api/books/${state.currentBook.id}/chat`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                chapter_index: state.currentChapter,
                message: message,
                visible_chunk_indices: Array.from(state.activeChunkIndices),
            }),
        });

        typing.remove();
        appendChatMessage('assistant', data.response);
        state.chatHistory.push(
            { role: 'user', content: message },
            { role: 'assistant', content: data.response }
        );
    } catch (err) {
        typing.remove();
        appendChatMessage('assistant', `Error: ${err.message}`);
    }

    dom.btnSendChat.disabled = false;
    dom.chatInput.focus();
}

// ---------------------------------------------------------------------------
// Mobile Tab Switching
// ---------------------------------------------------------------------------

function switchMobileTab(tabName) {
    // Before hiding the current pane, capture which chunk is visible
    // so we can sync the target pane's scroll position
    let syncChunkIndex = null;

    if (tabName === 'book') {
        // Switching TO book: find which summary card is visible.
        // Probe further down (past the sticky header) to get the correct card.
        const rect = dom.summaryPane.getBoundingClientRect();
        if (rect.width > 0) {
            const probeY = rect.top + rect.height * 0.35;
            const el = document.elementFromPoint(rect.left + rect.width / 2, probeY);
            const card = el?.closest('.summary-card');
            if (card) syncChunkIndex = parseInt(card.dataset.chunkIndex, 10);
        }
    } else if (tabName === 'ai') {
        // Switching TO summaries: find which book chunk is visible
        const rect = dom.bookPane.getBoundingClientRect();
        if (rect.width > 0) {
            const probeY = rect.top + rect.height * 0.35;
            const el = document.elementFromPoint(rect.left + rect.width / 2, probeY);
            const chunk = el?.closest('.chunk');
            if (chunk) syncChunkIndex = parseInt(chunk.dataset.chunkIndex, 10);
        }
    }

    // Update tab button styles
    for (const btn of dom.tabBtns) {
        btn.classList.toggle('active', btn.dataset.tab === tabName);
    }

    // Toggle pane visibility
    dom.bookPane.classList.toggle('mobile-active', tabName === 'book');
    dom.summaryPane.classList.toggle('mobile-active', tabName === 'ai');
    dom.chatDrawer.classList.toggle('mobile-active', tabName === 'chat');

    // After the target pane is visible, scroll to the synced position
    if (syncChunkIndex !== null) {
        requestAnimationFrame(() => {
            if (tabName === 'book') {
                scrollToChunk(syncChunkIndex);
            } else if (tabName === 'ai') {
                scrollToSummary(syncChunkIndex);
            }
        });
    }
}

// ---------------------------------------------------------------------------
// Utilities
// ---------------------------------------------------------------------------

function escapeHtml(str) {
    const div = document.createElement('div');
    div.textContent = str;
    return div.innerHTML;
}

function formatSummaryText(text) {
    // Split into lines, escape HTML, then convert structure:
    // - Blank lines become paragraph breaks
    // - Lines starting with "- " or "* " become list items
    // - "Transitional -- ..." gets a distinct style
    // - `backtick text` becomes <code> elements
    const lines = text.split('\n');
    const parts = [];
    let inList = false;

    for (const raw of lines) {
        let line = escapeHtml(raw);
        // Convert `backtick` to <code> tags
        line = line.replace(/`([^`]+)`/g, '<code>$1</code>');
        const trimmed = line.trim();

        if (!trimmed) {
            if (inList) { parts.push('</ul>'); inList = false; }
            continue;
        }

        if (/^[-*]\s/.test(trimmed)) {
            if (!inList) { parts.push('<ul>'); inList = true; }
            parts.push(`<li>${trimmed.replace(/^[-*]\s+/, '')}</li>`);
        } else {
            if (inList) { parts.push('</ul>'); inList = false; }
            if (trimmed.startsWith('Transitional')) {
                parts.push(`<p class="summary-transitional">${trimmed}</p>`);
            } else {
                parts.push(`<p>${trimmed}</p>`);
            }
        }
    }
    if (inList) parts.push('</ul>');

    return parts.join('');
}

function showLibrary() {
    // Save position before leaving reader
    savePosition();

    state.currentBook = null;
    state.currentChapter = null;
    state.pdfDoc = null;

    dom.readerView.style.display = 'none';
    dom.libraryView.style.display = 'block';
    document.body.classList.remove('reader-open');
    dom.navBookTitle.textContent = '';
    dom.chapterSelect.style.display = 'none';

    loadLibrary();
}

// ---------------------------------------------------------------------------
// Event Listeners
// ---------------------------------------------------------------------------

// Library button
dom.btnLibrary.addEventListener('click', showLibrary);

// File upload
dom.fileInput.addEventListener('change', (e) => {
    const file = e.target.files[0];
    if (file) {
        uploadBook(file);
        e.target.value = ''; // reset so same file can be re-uploaded
    }
});

// Chapter selector
dom.chapterSelect.addEventListener('change', (e) => {
    const idx = parseInt(e.target.value, 10);
    if (!isNaN(idx)) {
        loadChapter(idx);
    }
});

// Generate summaries: primary button generates or regenerates the current chapter
dom.btnGenerateSummaries.addEventListener('click', () => {
    const hasSummaries = Object.keys(state.summaries).length > 0;
    generateSummaries({ regenerate: hasSummaries });
});

// Dropdown toggle for generate menu
dom.btnGenerateToggle.addEventListener('click', (e) => {
    e.stopPropagation();
    dom.generateMenu.classList.toggle('open');
});

// Close dropdown when clicking elsewhere
document.addEventListener('click', () => {
    dom.generateMenu.classList.remove('open');
});

// Dropdown menu actions
dom.generateMenu.addEventListener('click', (e) => {
    const action = e.target.dataset.action;
    dom.generateMenu.classList.remove('open');
    if (action === 'generate') generateSummaries();
    else if (action === 'regenerate') generateSummaries({ regenerate: true });
    else if (action === 'generate-all') generateAllChapters();
});

// Prompt editor buttons
dom.btnPromptEditor.addEventListener('click', openPromptEditor);
dom.btnGlobalSettings.addEventListener('click', openGlobalPromptEditor);
dom.btnPromptSave.addEventListener('click', savePrompt);
dom.btnPromptCancel.addEventListener('click', closePromptModal);
dom.btnPromptClose.addEventListener('click', closePromptModal);

// Close modal on overlay click
dom.promptModal.addEventListener('click', (e) => {
    if (e.target === dom.promptModal) closePromptModal();
});

// Chat toggle (desktop)
dom.chatToggle.addEventListener('click', () => {
    const isOpen = dom.chatBody.style.display !== 'none';
    dom.chatBody.style.display = isOpen ? 'none' : 'flex';
    dom.chatToggleIcon.classList.toggle('open', !isOpen);
});

// Chat send
dom.btnSendChat.addEventListener('click', sendChatMessage);
dom.chatInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        sendChatMessage();
    }
});

// Mobile tab buttons
for (const btn of dom.tabBtns) {
    btn.addEventListener('click', () => switchMobileTab(btn.dataset.tab));
}

// Keyboard navigation for the active pane (book or summary).
// Whichever pane the user last clicked or hovered over receives the
// keyboard input; the other pane syncs automatically via the existing
// scroll listeners.
document.addEventListener('keydown', (e) => {
    // Don't capture keys when typing in an input field
    if (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA' || e.target.tagName === 'SELECT') return;
    if (!state.currentBook) return;

    const pane = activeScrollPane === 'summary' ? dom.summaryPane : dom.bookPane;
    const pageScroll = pane.clientHeight * 0.85;

    switch (e.key) {
        case 'ArrowDown':
        case 'ArrowRight':
            e.preventDefault();
            pane.scrollBy({ top: pageScroll, behavior: 'smooth' });
            break;
        case 'ArrowUp':
        case 'ArrowLeft':
            e.preventDefault();
            pane.scrollBy({ top: -pageScroll, behavior: 'smooth' });
            break;
        case 'PageDown':
            e.preventDefault();
            pane.scrollBy({ top: pageScroll, behavior: 'smooth' });
            break;
        case 'PageUp':
            e.preventDefault();
            pane.scrollBy({ top: -pageScroll, behavior: 'smooth' });
            break;
        case 'Home':
            e.preventDefault();
            pane.scrollTo({ top: 0, behavior: 'smooth' });
            break;
        case 'End':
            e.preventDefault();
            pane.scrollTo({ top: pane.scrollHeight, behavior: 'smooth' });
            break;
    }
});

// Check if next/prev chapter should auto-load based on scroll position
function checkAutoLoadChapters() {
    if (state.currentBook?.format !== 'pdf') return;

    const { scrollTop, scrollHeight, clientHeight } = dom.bookPane;
    if (scrollTop + clientHeight >= scrollHeight - 1000) {
        appendNextPdfChapter();
    }
    if (scrollTop < 500) {
        prependPrevPdfChapter();
    }

    detectVisibleChapter();
}

// Scroll event fires on the book pane (works on desktop; may be unreliable
// during momentum scrolling on mobile but fires at the start and end)
dom.bookPane.addEventListener('scroll', checkAutoLoadChapters);

// Mobile touch events provide additional coverage for auto-loading where
// scroll events can be deferred during momentum scrolling.
// touchmove fires continuously while the finger is on screen.
dom.bookPane.addEventListener('touchmove', checkAutoLoadChapters, { passive: true });

// touchend: check multiple times as momentum scrolling settles
dom.bookPane.addEventListener('touchend', () => {
    setTimeout(checkAutoLoadChapters, 200);
    setTimeout(checkAutoLoadChapters, 600);
    setTimeout(checkAutoLoadChapters, 1200);
    setTimeout(checkAutoLoadChapters, 2000);
});


// ---------------------------------------------------------------------------
// Initialize
// ---------------------------------------------------------------------------

loadLibrary();
