---
paths:
  - "src/backend/utils/pdfium_lock.py"
  - "src/backend/services/document_preview.py"
  - "src/backend/services/document_processor.py"
  - "src/backend/services/pdf_split*.py"
  - "src/backend/services/pdf_splitter.py"
---
# pdfium (pypdfium2) — one call at a time, process-wide

Loaded when a file that opens PDFs with pypdfium2 is read. Code: `utils/pdfium_lock.py`; introduced with #1863.

- 🛑 pdfium is not thread-safe: two calls in two threads can end the whole process, also on different files.
  Every function that opens a PDF with `pypdfium2` carries `@one_pdfium_call_at_a_time`. A new pypdfium2 call
  outside such a function is a bug, also in a file not listed above (add it to `paths:` here).
- The lock is docling's own (`docling.utils.locks.pypdfium2_lock`), so docling's conversions and ours queue
  behind each other. Without docling it falls back to a private `threading.Lock`.
- 🛑 Not reentrant: a decorated function must not call another decorated one — that deadlocks the thread.
- Hold it for the whole blocking function: page and bitmap handles are freed when the locals go, which is a
  pdfium call as well. Run it off the event loop (`asyncio.to_thread` or an executor; the preview has its own
  one-thread executor).
- A route that waits for a render hands its DB connection back first (`await db.commit()`): renders queue,
  and a held connection per waiting request drains the pool (`/documents/{id}/preview`, the split review).
- Users today: `document_preview.render_page_jpeg` (page 1 as JPEG, longer edge ≤ 1200 px; an image FILE above
  50 MP is not decoded), `DocumentProcessor` page rendering for the VLM re-OCR, the PDF-split detector and splitter.
