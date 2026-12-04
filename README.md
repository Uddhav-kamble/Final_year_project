# Cue: ask your videos and documents

Cue is a retrieval-augmented (RAG) assistant for video, audio and documents. You add a meeting recording, a lecture, a YouTube link, a PDF or a Word file. Cue transcribes and indexes it, writes notes, and answers questions with citations. Each citation links to the exact minute in the video or the page in the document.

It is built with Flask, plain HTML/CSS/JS and [Mistral AI](https://mistral.ai). Mistral handles chat, embeddings, speech-to-text and OCR.

## What it does

| Use case | Example |
|---|---|
| Meetings and calls | "What did we decide about the budget, and who owns the follow-ups?" |
| Lectures and tutorials | "Where does the lecturer explain backpropagation?" Then jump to that minute. |
| Contracts, policies, reports | "What is the termination notice period?" The answer cites page 9. |
| Interviews and podcasts | "Where do the two guests disagree?" The answer searches several sources at once. |

- **Sources:** video (mp4, mov, mkv, webm, avi, m4v), audio (mp3, wav, m4a, aac, ogg, flac, opus), documents (pdf, docx, txt, md, csv), and links to YouTube, Vimeo, Loom and most public video sites.
- **Transcription:** Cue uses captions when a video link has them, because that is faster and free. If there are no captions, it transcribes the audio with Mistral Voxtral. Long recordings are split into 10-minute pieces and transcribed in parallel.
- **Scanned PDFs:** if a PDF has no text layer, Cue reads it with Mistral OCR.
- **Notes for each source:** a summary, key points, topics, chapters with timestamps, action items with owner and due date, decisions and open questions. You can export them as Markdown together with the full transcript.
- **Chat with citations:** answers stream in token by token. Citations show as `▸ 12:04` for a moment in a recording or `p. 9` for a page. Select one to play the video from that moment and highlight the passage in the transcript.
- **Evidence strip:** a timeline under the player marks the chapters and the moments the last answer used.
- **Scope:** tick sources in the library to search only those. If nothing is ticked, Cue searches every source.

## Quick start

You need Python 3.10 or newer, [ffmpeg](https://ffmpeg.org/download.html) on your `PATH` (for audio and video), and a [Mistral API key](https://console.mistral.ai/api-keys).

```bash
python -m venv .venv
# Windows:      .venv\Scripts\activate
# macOS/Linux:  source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env        # Windows: copy .env.example .env
# then open .env and set MISTRAL_API_KEY

python app.py               # serves http://127.0.0.1:5000 with waitress
```

To run with auto-reload while you develop, use `flask --app app run --debug`. The development server does not restart interrupted jobs; `python app.py` does.

## Configuration

Set these in `.env` or as environment variables.

| Variable | Default | Purpose |
|---|---|---|
| `MISTRAL_API_KEY` | (required) | Your Mistral API key |
| `APP_PASSWORD` | (empty) | If set, the browser asks for a password (HTTP Basic auth, any username). **Set this if anyone else can reach the server.** |
| `MISTRAL_CHAT_MODEL` | `ministral-3b-2512` | Model for answers and notes. Use `mistral-small-latest` or `mistral-medium-latest` for higher quality. |
| `MISTRAL_EMBED_MODEL` | `mistral-embed` | Embedding model. If you change it, re-add your sources. |
| `MISTRAL_STT_MODEL` | `voxtral-mini-transcribe-3` | Speech-to-text model |
| `MISTRAL_OCR_MODEL` | `mistral-ocr-latest` | OCR model for scanned PDFs |
| `HOST` / `PORT` | `127.0.0.1` / `5000` | Listen address. Use `0.0.0.0` to accept connections from other machines. |
| `DATA_DIR` | `data` | Where the SQLite database and uploads are stored |
| `MAX_UPLOAD_MB` | `500` | Largest upload you accept |
| `MAX_MEDIA_MINUTES` | `240` | Longest recording you accept |
| `INGEST_WORKERS` | `2` | Number of sources processed at the same time |
| `TRUST_PROXY` | (empty) | Set to `1` behind nginx, Caddy or a load balancer so the app sees the real host and scheme |

## How it works

```
upload / link ──► extract ──────────────► chunk ──► embed ──► SQLite (text, times, pages, vectors)
                  captions (yt-dlp)                                │
                  Voxtral transcription (ffmpeg pieces)            ▼
                  pypdf / Mistral OCR / python-docx             notes (Mistral, JSON mode)

question ──► embed ──► cosine top-8 within the chosen sources ──► prompt with numbered excerpts
         ──► Mistral streams the answer over SSE ──► the UI turns [n] into ▸ 12:04 / p. 9 links
```

| File | Role |
|---|---|
| `app.py` | Flask routes, auth, CSRF origin check, security headers, chat prompt, SSE streaming |
| `ingest.py` | Background jobs: media to segments (ffmpeg + Voxtral, or captions), documents to pages, chunking, notes |
| `store.py` | SQLite schema, source/chunk persistence, in-memory vector index with cosine search |
| `mistral.py` | Small HTTP client for Mistral chat, streaming, embeddings, transcription and OCR, with retries |
| `static/` | Single-page UI (`index.html`, `app.css`, `app.js`), plus vendored `marked` and `DOMPurify` |
| `test_cue.py` | Offline self-check with Mistral stubbed out: `python test_cue.py` |

## API

| Method and path | Description |
|---|---|
| `GET /api/health` | Configuration status (API key set, ffmpeg found, model, upload limit) |
| `GET /api/sources` | List sources with status and progress |
| `POST /api/sources` | Add a source: multipart `file` (and optional `language`), or JSON `{"url": "...", "language": "en"}` |
| `GET /api/sources/<id>` | A source with its notes and all its passages |
| `DELETE /api/sources/<id>` | Delete a source, its passages and its file |
| `POST /api/sources/<id>/retry` | Process a failed source again |
| `GET /api/sources/<id>/media` | Stream the uploaded audio or video. Supports range requests, so seeking works. |
| `POST /api/chat` | JSON `{"question", "source_ids": [], "history": []}`. Returns `text/event-stream` with `sources`, `token`, `error` and `done` events. |

## Running in production

- **Set `APP_PASSWORD`**, and put the app behind HTTPS (for example Caddy or nginx with `TRUST_PROXY=1`). Basic auth sends the password with every request, so it must travel over HTTPS.
- If you use nginx, turn off response buffering for `/api/chat` (`proxy_buffering off;`) so answers stream. The app also sends `X-Accel-Buffering: no`.
- Back up the `DATA_DIR` folder. It holds everything.
- Built-in protections: an upload size limit, an allow-list of file types, uploads stored under random names, a check that rejects cross-site POST and DELETE requests, a Content-Security-Policy, sanitised Markdown rendering, and video links limited to known video sites (no generic URL fetching).

### Known limits

- **One process.** Jobs run in a thread pool inside the app process, and the vector index is held in memory. This is fine for one team and up to about 500k passages. To go further, move jobs to a queue (RQ or Celery) and vectors to pgvector or Qdrant.
- **One shared library.** There are no user accounts. Everyone with the password sees the same sources.
- **YouTube.** Downloading audio from YouTube sometimes needs an up-to-date `yt-dlp` (`pip install -U yt-dlp`) and, more recently, a JavaScript runtime such as Deno. Videos with captions don't need either.
- **Follow-up questions.** The previous question is added to the search query. That works for most follow-ups, but not for every change of topic.
