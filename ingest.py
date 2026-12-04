"""Turn uploaded files and video links into timed/paged text chunks, embeddings and insights."""
import csv
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
from concurrent.futures import ThreadPoolExecutor

import requests

import mistral
import store

log = logging.getLogger("cue.ingest")

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac", ".opus"}
DOC_EXT = {".pdf", ".docx", ".txt", ".md", ".csv"}

CHUNK_CHARS = 1200
PIECE_SECONDS = 600          # audio sent to the transcription API in 10-minute pieces
NOTES_WINDOW_CHARS = 40_000  # map-reduce window for very long sources
SINGLE_PASS_CHARS = 100_000
MAX_MEDIA_MINUTES = int(os.getenv("MAX_MEDIA_MINUTES", "240"))

# ponytail: in-process job queue. Unfinished jobs are re-queued on start (resume_unfinished);
# move to a real queue (RQ/Celery) when you run more than one app process.
_jobs = ThreadPoolExecutor(max_workers=int(os.getenv("INGEST_WORKERS", "2")), thread_name_prefix="ingest")


def kind_for(ext):
    return "video" if ext in VIDEO_EXT else "audio" if ext in AUDIO_EXT else "document" if ext in DOC_EXT else None


def enqueue(sid):
    _jobs.submit(run, sid)


def resume_unfinished():
    for row in store.query("SELECT id FROM sources WHERE status IN ('queued', 'processing') ORDER BY created_at"):
        enqueue(row["id"])


def run(sid):
    src = store.get_source(sid)
    if not src:
        return

    def progress(msg):
        store.update_source(sid, status="processing", progress=msg)

    try:
        progress("Starting")
        meta = src["meta"]
        if src["kind"] == "link":
            segments, extra = from_link(src["origin"], meta.get("language"), progress)
        elif src["kind"] in ("video", "audio"):
            segments, extra = from_media(os.path.join(store.UPLOAD_DIR, src["file"]), meta.get("language"), progress)
        else:
            segments, extra = from_document(os.path.join(store.UPLOAD_DIR, src["file"]), progress)
        title = extra.pop("title", None) or src["title"]
        meta.update(extra)

        chunks = chunk_segments(segments)
        if not chunks:
            raise ValueError("No text or speech was found in this source.")
        progress(f"Indexing {len(chunks)} passages")
        store.add_chunks(sid, chunks, mistral.embed([c["text"] for c in chunks]))

        progress("Writing summary and insights")
        try:
            insights = build_insights(chunks, src["kind"], title)
        except Exception as e:  # the source is still searchable without insights
            log.exception("Insights failed for %s", sid)
            insights = {"error": f"Insights could not be generated: {e}"}

        meta["chunks"] = len(chunks)
        store.update_source(sid, status="ready", progress=None, error=None, title=title, meta=meta,
                            insights=insights)
        log.info("Source %s ready (%d chunks)", sid, len(chunks))
    except Exception as e:
        log.exception("Ingest failed for %s", sid)
        store.update_source(sid, status="failed", progress=None, error=_clean_error(e))


def _clean_error(e):
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e)).replace("ERROR: ", "").strip()
    return (msg or e.__class__.__name__)[:500]


# --- media -------------------------------------------------------------------

def _require_ffmpeg():
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        raise RuntimeError("ffmpeg is not installed on the server. Install it to process audio and video.")


def probe_duration(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                         capture_output=True, text=True)
    try:
        return float(out.stdout.strip())
    except ValueError:
        return None


def from_media(path, language, progress):
    _require_ffmpeg()
    duration = probe_duration(path)
    if duration and duration > MAX_MEDIA_MINUTES * 60:
        raise ValueError(f"This recording is {duration / 60:.0f} minutes long; the limit is {MAX_MEDIA_MINUTES}.")

    with tempfile.TemporaryDirectory() as tmp:
        progress("Extracting audio")
        listing = os.path.join(tmp, "pieces.csv")
        proc = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k",
             "-f", "segment", "-segment_time", str(PIECE_SECONDS),
             "-segment_list", listing, "-segment_list_type", "csv", os.path.join(tmp, "piece_%03d.mp3")],
            capture_output=True, text=True)
        if proc.returncode != 0 or not os.path.exists(listing):
            detail = proc.stderr.strip().splitlines()[-1:] or ["no audio track found"]
            raise ValueError(f"Could not read audio from this file ({detail[0]}).")
        with open(listing, newline="") as f:
            pieces = [(row[0], float(row[1])) for row in csv.reader(f) if row]

        def transcribe(piece):
            name, offset = piece
            with open(os.path.join(tmp, name), "rb") as f:
                segs = mistral.transcribe(f.read(), name, language)
            return [{"text": s["text"].strip(), "start": s["start"] + offset, "end": s["end"] + offset}
                    for s in segs if s["text"].strip()]

        segments = []
        with ThreadPoolExecutor(max_workers=4) as pool:
            for i, segs in enumerate(pool.map(transcribe, pieces), 1):
                progress(f"Transcribing audio ({i}/{len(pieces)})")
                segments.extend(segs)
    return segments, {"duration": duration, "text_source": "transcription"}


def from_link(url, language, progress):
    import yt_dlp

    # "-generic" stops yt-dlp from fetching arbitrary URLs (SSRF); only known video sites are allowed.
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "skip_download": True,
            "allowed_extractors": ["default", "-generic"]}
    progress("Fetching video details")
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as e:
        if "unsupported url" in str(e).lower() or "no suitable" in str(e).lower():
            raise ValueError("This link isn't from a supported video site. Upload the file instead.") from e
        raise
    if info.get("_type") == "playlist":
        raise ValueError("Playlists aren't supported. Paste a link to a single video.")
    if info.get("is_live"):
        raise ValueError("Live streams can't be processed. Try again once the stream has ended.")

    duration = info.get("duration")
    extra = {"title": (info.get("title") or url)[:200], "duration": duration,
             "webpage_url": info.get("webpage_url") or url, "channel": info.get("uploader") or info.get("channel"),
             "thumbnail": info.get("thumbnail")}
    if info.get("extractor_key") == "Youtube":
        extra["youtube_id"] = info.get("id")
    if duration and duration > MAX_MEDIA_MINUTES * 60:
        raise ValueError(f"This video is {duration / 60:.0f} minutes long; the limit is {MAX_MEDIA_MINUTES}.")

    progress("Looking for captions")
    try:
        segments = _captions(info, language)
    except Exception:
        log.warning("Caption download failed for %s; falling back to transcription", url, exc_info=True)
        segments = []
    if segments:
        return segments, {**extra, "text_source": "captions"}

    _require_ffmpeg()
    progress("Downloading audio")
    with tempfile.TemporaryDirectory() as tmp:
        dl = {**opts, "skip_download": False, "format": "bestaudio/best", "outtmpl": os.path.join(tmp, "audio.%(ext)s")}
        with yt_dlp.YoutubeDL(dl) as ydl:
            path = ydl.prepare_filename(ydl.extract_info(url, download=True))
        segments, media = from_media(path, language, progress)
    return segments, {**extra, "duration": duration or media["duration"], "text_source": "transcription"}


def _captions(info, language):
    """Return timed segments from the best caption track, preferring human-made captions."""
    want = language or (info.get("language") or "en").split("-")[0]
    track = (_pick_track(info.get("subtitles") or {}, want, any_ok=True)
             or _pick_track(info.get("automatic_captions") or {}, want, any_ok=False))
    if not track:
        return []
    r = requests.get(track["url"], timeout=30)
    r.raise_for_status()
    return parse_json3(r.json())


def _pick_track(tracks, want, any_ok):
    keys = [k for k in (f"{want}-orig", want) if k in tracks]
    keys += [k for k in tracks if k.startswith(want + "-")]
    keys += [k for k in tracks if k.endswith("-orig")]  # auto captions in the spoken language
    if any_ok:
        keys += list(tracks)
    for key in keys:
        for fmt in tracks[key]:
            if fmt.get("ext") == "json3" and fmt.get("url"):
                return fmt
    return None


def parse_json3(data):
    segments = []
    for ev in data.get("events", []):
        text = "".join(s.get("utf8", "") for s in ev.get("segs") or []).replace("\n", " ").strip()
        if text:
            start = ev.get("tStartMs", 0) / 1000
            segments.append({"text": text, "start": start, "end": start + ev.get("dDurationMs", 0) / 1000})
    return segments


# --- documents ---------------------------------------------------------------

def from_document(path, progress):
    ext = os.path.splitext(path)[1].lower()
    if ext == ".pdf":
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError

        progress("Reading PDF")
        try:
            pages = [page.extract_text() or "" for page in PdfReader(path).pages]
        except PyPdfError as e:
            raise ValueError(f"This PDF couldn't be read. It may be damaged or password-protected ({e}).") from e
        text_source = "text"
        if sum(len(p.strip()) for p in pages) < 40 * max(len(pages), 1):  # little or no text layer: scanned
            progress("Running OCR on scanned pages")
            with open(path, "rb") as f:
                pages = mistral.ocr_pdf(f.read())
            text_source = "ocr"
        segments = [{"text": t, "page": i} for i, t in enumerate(pages, 1) if t.strip()]
        return segments, {"pages": len(pages), "text_source": text_source}

    if ext == ".docx":
        import docx

        progress("Reading document")
        doc = docx.Document(path)
        parts = [p.text for p in doc.paragraphs]
        parts += [" | ".join(c.text for c in row.cells) for t in doc.tables for row in t.rows]
    else:
        with open(path, encoding="utf-8", errors="replace") as f:
            parts = re.split(r"\n\s*\n", f.read())
    return [{"text": p} for p in parts if p.strip()], {"text_source": "text"}


# --- chunking ----------------------------------------------------------------

def _split_long(text, size):
    if len(text) <= size:
        return [text] if text else []
    out, buf = [], ""
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        for part in textwrap.wrap(sentence, size):
            if buf and len(buf) + len(part) + 1 > size:
                out.append(buf)
                buf = part
            else:
                buf = f"{buf} {part}" if buf else part
    if buf:
        out.append(buf)
    return out


def chunk_segments(segments, size=CHUNK_CHARS):
    """Pack segments into ~size-char chunks. Chunks never span two PDF pages; timed chunks keep start/end."""
    chunks, cur = [], None
    for seg in segments:
        timed = seg.get("start") is not None
        for piece in _split_long(seg["text"].strip(), size):
            if cur and (len(cur["text"]) + len(piece) + 1 > size or cur["page"] != seg.get("page")):
                chunks.append(cur)
                cur = None
            if cur is None:
                cur = {"text": piece, "start": seg.get("start"), "end": seg.get("end"), "page": seg.get("page")}
            else:
                cur["text"] += (" " if timed else "\n") + piece
                cur["end"] = seg.get("end")
    if cur:
        chunks.append(cur)
    return chunks


# --- insights ----------------------------------------------------------------

def timestamp(seconds):
    s = int(seconds or 0)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def parse_timestamp(value):
    try:
        secs = 0
        for part in str(value).strip().split(":"):
            secs = secs * 60 + float(part)
        return secs
    except ValueError:
        return None


INSIGHTS_PROMPT = """You turn a {kind} into structured notes for a personal knowledge base.
Reply with one JSON object with exactly these keys:
"summary": a 3-5 sentence overview in plain prose.
"key_points": 4-8 short strings with the most important facts, arguments or findings.
"topics": 3-6 short topic tags of 1-3 words.
"action_items": list of {{"task": string, "owner": string or null, "due": string or null}} for to-dos or commitments that are actually stated.
"decisions": list of strings for decisions that were actually made.
"open_questions": list of strings for unresolved questions or follow-ups.
"chapters": {chapters}
Use an empty list when a key does not apply. Never invent facts that are not in the content.
Write in the same language as the content."""

CHAPTERS_TIMED = ('list of {"start": "m:ss", "title": string}: 3-10 chapters in order, each starting at one '
                  'of the [m:ss] markers in the content.')

NOTES_PROMPT = ("Write dense notes on this part of a {kind}: every key fact, name, number, decision, "
                "to-do and question. Keep the [m:ss] or [p. N] marker of each point.")


def build_insights(chunks, kind, title):
    timed = kind != "document"
    kind_label = "video or audio transcript" if timed else "document"

    def tag(c):
        if timed and c["start"] is not None:
            return f"[{timestamp(c['start'])}] "
        return f"[p. {c['page']}] " if c.get("page") else ""

    parts = [tag(c) + c["text"] for c in chunks]
    content = "\n".join(parts)
    if len(content) > SINGLE_PASS_CHARS:
        windows, buf = [], ""
        for p in parts:
            if buf and len(buf) + len(p) > NOTES_WINDOW_CHARS:
                windows.append(buf)
                buf = ""
            buf += p + "\n"
        windows.append(buf)
        system = NOTES_PROMPT.format(kind=kind_label)
        with ThreadPoolExecutor(max_workers=4) as pool:
            notes = pool.map(lambda w: mistral.chat([{"role": "system", "content": system},
                                                     {"role": "user", "content": w}]), windows)
            content = "\n\n".join(notes)

    system = INSIGHTS_PROMPT.format(kind=kind_label, chapters=CHAPTERS_TIMED if timed else "always an empty list.")
    raw = mistral.chat([{"role": "system", "content": system},
                        {"role": "user", "content": f"Title: {title}\n\n{content}"}], json_mode=True)
    insights = normalize_insights(json.loads(raw))
    if not timed:
        insights["chapters"] = []
    return insights


def normalize_insights(data):
    """Coerce model output into the shape the UI expects, dropping anything malformed."""
    def strings(key):
        return [str(x).strip() for x in data.get(key) or [] if isinstance(x, (str, int, float)) and str(x).strip()]

    actions = [{"task": str(a.get("task", "")).strip(), "owner": a.get("owner") or None, "due": a.get("due") or None}
               for a in data.get("action_items") or [] if isinstance(a, dict) and a.get("task")]
    chapters = []
    for c in data.get("chapters") or []:
        if isinstance(c, dict) and c.get("title") and parse_timestamp(c.get("start")) is not None:
            chapters.append({"start": parse_timestamp(c["start"]), "title": str(c["title"]).strip()})
    return {"summary": str(data.get("summary") or "").strip(), "key_points": strings("key_points"),
            "topics": strings("topics"), "action_items": actions, "decisions": strings("decisions"),
            "open_questions": strings("open_questions"), "chapters": sorted(chapters, key=lambda c: c["start"])}
