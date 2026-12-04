"""Cue: ask questions across your videos, recordings and documents (Flask + Mistral RAG)."""
import hmac
import json
import logging
import os
import re
import shutil
import uuid
from urllib.parse import urlparse

from dotenv import load_dotenv

load_dotenv()

from flask import Flask, Response, abort, jsonify, request, send_file, send_from_directory, stream_with_context
from werkzeug.exceptions import HTTPException

import ingest
import mistral
import store

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("cue")

app = Flask(__name__, static_folder="static", static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = int(os.getenv("MAX_UPLOAD_MB", "500")) * 1024 * 1024
if os.getenv("TRUST_PROXY"):
    from werkzeug.middleware.proxy_fix import ProxyFix

    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

store.init()

PASSWORD = os.getenv("APP_PASSWORD", "")
CSP = ("default-src 'self'; img-src 'self' data: https://i.ytimg.com; media-src 'self'; "
       "frame-src https://www.youtube-nocookie.com; style-src 'self' https://fonts.googleapis.com; "
       "font-src https://fonts.gstatic.com; connect-src 'self'; object-src 'none'; base-uri 'none'; "
       "frame-ancestors 'none'")
TOP_K = 8
HISTORY_TURNS = 6


@app.before_request
def guard():
    if PASSWORD:
        auth = request.authorization
        given = (auth.password or "") if auth else ""
        if not hmac.compare_digest(given.encode(), PASSWORD.encode()):
            return Response("Sign in required.", 401, {"WWW-Authenticate": 'Basic realm="Cue"'})
    # Basic auth is sent automatically by browsers, so refuse cross-site writes (CSRF).
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("Origin")
        if origin and urlparse(origin).netloc != request.host:
            abort(403, "Cross-site request refused.")


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("Content-Security-Policy", CSP)
    return resp


@app.errorhandler(HTTPException)
def http_error(e):
    if request.path.startswith("/api/"):
        return jsonify(error=e.description), e.code
    return e


@app.errorhandler(Exception)
def server_error(e):
    log.exception("Unhandled error on %s", request.path)
    message = str(e) if isinstance(e, mistral.MistralError) else "Something went wrong on the server."
    return jsonify(error=message), 502 if isinstance(e, mistral.MistralError) else 500


# --- pages -------------------------------------------------------------------

@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/health")
def health():
    return {"ok": True, "mistral_key": bool(os.getenv("MISTRAL_API_KEY")), "ffmpeg": bool(shutil.which("ffmpeg")),
            "chat_model": mistral.CHAT_MODEL, "max_upload_mb": app.config["MAX_CONTENT_LENGTH"] // 2 ** 20}


# --- sources -----------------------------------------------------------------

def _public(src):
    src = dict(src)
    src.pop("file", None)
    return src


def _get_or_404(sid):
    src = store.get_source(sid)
    if not src:
        abort(404, "Source not found.")
    return src


@app.get("/api/sources")
def list_sources():
    return {"sources": store.list_sources()}


@app.post("/api/sources")
def add_source():
    body = request.get_json(silent=True) or {}
    language = (request.form.get("language") or body.get("language") or "").strip().lower() or None
    if language and not re.fullmatch(r"[a-z]{2}", language):
        abort(400, "Language must be a two-letter code such as 'en' or 'hi'.")
    sid = uuid.uuid4().hex

    if "file" in request.files:
        upload = request.files["file"]
        name = os.path.basename((upload.filename or "").replace("\\", "/"))
        ext = os.path.splitext(name)[1].lower()
        kind = ingest.kind_for(ext)
        if not kind:
            supported = ", ".join(sorted(ingest.VIDEO_EXT | ingest.AUDIO_EXT | ingest.DOC_EXT))
            abort(400, f"'{name or 'This file'}' isn't a supported type. Use one of: {supported}.")
        stored = sid + ext
        upload.save(os.path.join(store.UPLOAD_DIR, stored))
        src = store.create_source(sid, kind, os.path.splitext(name)[0][:200] or "Untitled", origin=name,
                                  file=stored, meta={"language": language, "ext": ext})
    else:
        url = str(body.get("url") or "").strip()
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or len(url) > 2000:
            abort(400, "Paste a full video link that starts with https://")
        src = store.create_source(sid, "link", url, origin=url, meta={"language": language})

    ingest.enqueue(sid)
    log.info("Queued source %s (%s)", sid, src["kind"])
    return _public(src), 201


@app.get("/api/sources/<sid>")
def get_source(sid):
    src = _public(_get_or_404(sid))
    src["chunks"] = store.get_chunks(sid)
    return src


@app.delete("/api/sources/<sid>")
def delete_source(sid):
    if not store.delete_source(sid):
        abort(404, "Source not found.")
    return {"deleted": sid}


@app.post("/api/sources/<sid>/retry")
def retry_source(sid):
    src = _get_or_404(sid)
    if src["status"] != "failed":
        abort(409, "Only failed sources can be retried.")
    store.update_source(sid, status="queued", error=None, progress=None)
    ingest.enqueue(sid)
    return _public(store.get_source(sid))


@app.get("/api/sources/<sid>/media")
def source_media(sid):
    src = _get_or_404(sid)
    if src["kind"] not in ("video", "audio") or not src["file"]:
        abort(404, "This source has no playable media.")
    return send_file(os.path.join(store.UPLOAD_DIR, src["file"]), conditional=True)


# --- chat --------------------------------------------------------------------

SYSTEM_PROMPT = """You are Cue, an assistant that answers questions using the user's own videos, recordings and documents.

Rules:
- Base every claim on the numbered excerpts below. Cite the excerpt number in square brackets right after the claim, like [2] or [1][4].
- If the excerpts don't contain the answer, say so plainly and suggest what to ask or add instead. Don't fill gaps with outside knowledge.
- Be concise. Use Markdown: short paragraphs, bullet lists for several items, bold for key terms.
- Answer in the language of the question.

Source overviews (for orientation only, don't cite these):
{overviews}

Excerpts:
{excerpts}"""


def _locator(hit):
    if hit["start_s"] is not None and hit["kind"] != "document":
        return f"{ingest.timestamp(hit['start_s'])}-{ingest.timestamp(hit['end_s'])}"
    return f"page {hit['page']}" if hit["page"] else f"passage {hit['idx'] + 1}"


def build_messages(question, hits, sources, history):
    overviews = "\n".join(f"- {s['title']}: {(s.get('insights') or {}).get('summary') or 'No summary.'}"
                          for s in sources[:10])
    excerpts = "\n\n".join(f"[{n}] {h['title']} ({_locator(h)})\n{h['text']}" for n, h in enumerate(hits, 1))
    messages = [{"role": "system", "content": SYSTEM_PROMPT.format(overviews=overviews, excerpts=excerpts or "None.")}]
    messages += [{"role": m["role"], "content": m["content"][:4000]} for m in history]
    messages.append({"role": "user", "content": question})
    return messages


def _sse(event, data):
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


@app.post("/api/chat")
def chat():
    body = request.get_json(silent=True) or {}
    question = str(body.get("question") or "").strip()
    if not question:
        abort(400, "Type a question first.")
    if len(question) > 4000:
        abort(400, "Questions are limited to 4,000 characters.")
    ids = [s for s in body.get("source_ids") or [] if isinstance(s, str)][:200]
    history = [{"role": m["role"], "content": m["content"]} for m in (body.get("history") or [])[-HISTORY_TURNS:]
               if isinstance(m, dict) and m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str)]

    sources = store.ready_sources(ids)
    if not sources:
        abort(400, "Nothing is ready to search yet. Add a source, or wait for processing to finish.")

    # ponytail: follow-ups are resolved by prefixing the previous question to the search query;
    # add an LLM query-rewrite step if multi-turn retrieval quality matters.
    previous = next((m["content"] for m in reversed(history) if m["role"] == "user"), "")
    query_vec = mistral.embed([f"{previous}\n{question}".strip()])[0]
    hits = store.search(query_vec, [s["id"] for s in sources], k=TOP_K)
    messages = build_messages(question, hits, sources, history)
    citations = [{"n": n, "chunk_id": h["id"], "source_id": h["source_id"], "title": h["title"], "kind": h["kind"],
                  "start": h["start_s"], "end": h["end_s"], "page": h["page"], "idx": h["idx"],
                  "text": h["text"][:400]} for n, h in enumerate(hits, 1)]

    def events():
        yield _sse("sources", citations)
        try:
            for delta in mistral.stream_chat(messages):
                yield _sse("token", delta)
        except Exception as e:
            log.exception("Chat stream failed")
            yield _sse("error", str(e) if isinstance(e, mistral.MistralError) else "The answer was interrupted.")
        yield _sse("done", {})

    return Response(stream_with_context(events()), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


if __name__ == "__main__":
    from waitress import serve

    ingest.resume_unfinished()
    host, port = os.getenv("HOST", "127.0.0.1"), int(os.getenv("PORT", "5000"))
    log.info("Cue running on http://%s:%d", host, port)
    serve(app, host=host, port=port, threads=int(os.getenv("THREADS", "16")))
