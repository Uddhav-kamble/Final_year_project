"""Thin HTTP client for the Mistral API: chat, streaming chat, embeddings, transcription and OCR."""
import base64
import json
import os
import time

import numpy as np
import requests

BASE_URL = os.getenv("MISTRAL_BASE_URL", "https://api.mistral.ai/v1")
CHAT_MODEL = os.getenv("MISTRAL_CHAT_MODEL", "ministral-3b-2512")
EMBED_MODEL = os.getenv("MISTRAL_EMBED_MODEL", "mistral-embed")
STT_MODEL = os.getenv("MISTRAL_STT_MODEL", "voxtral-mini-transcribe-3")
OCR_MODEL = os.getenv("MISTRAL_OCR_MODEL", "mistral-ocr-latest")

RETRY_STATUS = {429, 500, 502, 503, 504}


class MistralError(RuntimeError):
    pass


def _post(path, *, timeout=120, stream=False, **kwargs):
    key = os.getenv("MISTRAL_API_KEY")
    if not key:
        raise MistralError("MISTRAL_API_KEY is not set. Add it to your .env file and restart.")
    err = None
    for attempt in range(5):
        try:
            r = requests.post(BASE_URL + path, headers={"Authorization": f"Bearer {key}"},
                              timeout=timeout, stream=stream, **kwargs)
        except (requests.ConnectionError, requests.Timeout) as e:
            err = MistralError(f"Could not reach the Mistral API: {e}")
        else:
            if r.ok:
                return r
            err = MistralError(f"Mistral API error {r.status_code}: {r.text[:300]}")
            if r.status_code not in RETRY_STATUS:
                raise err
        time.sleep(min(2 ** attempt, 20))
    raise err


def chat(messages, *, json_mode=False, temperature=0.2):
    body = {"model": CHAT_MODEL, "messages": messages, "temperature": temperature}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    r = _post("/chat/completions", json=body, timeout=300)
    return r.json()["choices"][0]["message"]["content"]


def stream_chat(messages, *, temperature=0.2):
    """Yield text deltas as they arrive."""
    body = {"model": CHAT_MODEL, "messages": messages, "temperature": temperature, "stream": True}
    with _post("/chat/completions", json=body, timeout=300, stream=True) as r:
        for raw in r.iter_lines():
            line = raw.decode("utf-8")
            if not line.startswith("data: "):
                continue
            data = line[6:]
            if data == "[DONE]":
                break
            delta = json.loads(data)["choices"][0]["delta"].get("content")
            if isinstance(delta, str) and delta:
                yield delta


def embed(texts, *, batch_chars=12000):
    """Return an (n, dim) float32 array of L2-normalised embeddings."""
    vectors, batch, size = [], [], 0

    def flush():
        r = _post("/embeddings", json={"model": EMBED_MODEL, "input": batch})
        data = sorted(r.json()["data"], key=lambda d: d["index"])
        vectors.extend(d["embedding"] for d in data)

    for text in texts:
        if batch and size + len(text) > batch_chars:
            flush()
            batch, size = [], 0
        batch.append(text)
        size += len(text)
    if batch:
        flush()
    arr = np.asarray(vectors, dtype=np.float32)
    return arr / np.maximum(np.linalg.norm(arr, axis=1, keepdims=True), 1e-12)


def transcribe(audio, filename, language=None):
    """Transcribe audio bytes. Returns [{text, start, end}] with times in seconds."""
    data = {"model": STT_MODEL, "timestamp_granularities": "segment"}
    if language:
        data["language"] = language
    r = _post("/audio/transcriptions", files={"file": (filename, audio)}, data=data, timeout=900)
    body = r.json()
    segments = body.get("segments") or []
    if not segments and body.get("text"):
        segments = [{"text": body["text"], "start": 0.0, "end": 0.0}]
    return [{"text": s["text"], "start": float(s.get("start") or 0), "end": float(s.get("end") or 0)}
            for s in segments]


def ocr_pdf(pdf_bytes):
    """Return the markdown text of each page of a (scanned) PDF."""
    url = "data:application/pdf;base64," + base64.b64encode(pdf_bytes).decode()
    r = _post("/ocr", json={"model": OCR_MODEL, "document": {"type": "document_url", "document_url": url}},
              timeout=900)
    return [p.get("markdown", "") for p in r.json().get("pages", [])]
