"""Offline self-check: chunking, caption parsing, insights cleanup, vector search and the chat API.

Run: python test_cue.py   (no API key or network needed; Mistral calls are stubbed)
"""
import json
import os
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="cue-test-")
os.environ.pop("APP_PASSWORD", None)

import numpy as np

import app as cue
import ingest
import mistral
import store


def test_chunking():
    segs = [{"text": f"Sentence number {i} is here.", "start": i * 2.0, "end": i * 2.0 + 2} for i in range(200)]
    chunks = ingest.chunk_segments(segs, size=300)
    assert all(len(c["text"]) <= 300 for c in chunks)
    assert chunks[0]["start"] == 0 and chunks[1]["start"] > chunks[0]["start"]
    assert " ".join(c["text"] for c in chunks) == " ".join(s["text"] for s in segs)

    pages = [{"text": "a " * 400, "page": 1}, {"text": "short", "page": 2}]
    chunks = ingest.chunk_segments(pages, size=300)
    assert [c["page"] for c in chunks][-1] == 2 and all(c["page"] in (1, 2) for c in chunks)
    assert not any("short" in c["text"] and c["page"] == 1 for c in chunks)  # never spans pages


def test_captions_and_insights():
    data = {"events": [{"tStartMs": 1500, "dDurationMs": 2000, "segs": [{"utf8": "hello "}, {"utf8": "world"}]},
                       {"tStartMs": 3000, "segs": [{"utf8": "\n"}]}]}
    assert ingest.parse_json3(data) == [{"text": "hello world", "start": 1.5, "end": 3.5}]

    assert ingest.timestamp(3725) == "1:02:05" and ingest.timestamp(65) == "1:05"
    assert ingest.parse_timestamp("1:02:05") == 3725 and ingest.parse_timestamp("x") is None
    clean = ingest.normalize_insights({"summary": " ok ", "key_points": ["a", None, 3], "action_items": [{"task": "t"}, "bad"],
                                       "chapters": [{"start": "2:00", "title": "B"}, {"start": "0:30", "title": "A"}, {"title": "no time"}]})
    assert clean["summary"] == "ok" and clean["key_points"] == ["a", "3"]
    assert clean["action_items"] == [{"task": "t", "owner": None, "due": None}]
    assert [c["start"] for c in clean["chapters"]] == [30, 120] and clean["decisions"] == []


def fake_embed(texts, **_):
    """Deterministic bag-of-words vectors so similar text lands close together."""
    out = np.zeros((len(texts), 64), np.float32)
    for i, t in enumerate(texts):
        for w in t.lower().split():
            out[i, hash(w.strip(".,?!")) % 64] += 1
    return out / np.maximum(np.linalg.norm(out, axis=1, keepdims=True), 1e-12)


def test_search_and_chat():
    mistral.embed = fake_embed
    seen = {}

    def fake_stream(messages, **_):
        seen["messages"] = messages
        yield "The budget is approved "
        yield "[1]."

    mistral.stream_chat = fake_stream
    store.init()
    texts = ["The quarterly budget was approved by finance.", "Lunch options were discussed briefly.",
             "Hiring plan for the design team."]
    store.create_source("v1", "video", "Weekly sync", "sync.mp4")
    store.add_chunks("v1", [{"text": t, "start": i * 60.0, "end": i * 60.0 + 59} for i, t in enumerate(texts)],
                     fake_embed(texts))
    store.update_source("v1", status="ready", insights={"summary": "A team meeting."})
    store.create_source("d1", "document", "Policy", "policy.pdf")  # not ready: must be excluded

    hits = store.search(fake_embed(["was the budget approved"])[0], ["v1"], k=2)
    assert hits[0]["text"].startswith("The quarterly budget") and len(hits) == 2
    assert store.search(fake_embed(["budget"])[0], ["d1"], k=2) == []

    client = cue.app.test_client()
    assert client.get("/api/health").json["ok"]
    assert client.post("/api/chat", json={"question": ""}).status_code == 400
    assert client.post("/api/chat", json={"question": "hi", "source_ids": ["d1"]}).status_code == 400

    res = client.post("/api/chat", json={"question": "Was the budget approved?", "history": [
        {"role": "user", "content": "earlier"}, {"role": "system", "content": "ignored"}]})
    body = res.get_data(as_text=True)
    events = [(b.split("\n")[0][7:], json.loads(b.split("\n")[1][6:])) for b in body.strip().split("\n\n")]
    assert events[0][0] == "sources" and events[0][1][0]["start"] == 0.0 and events[0][1][0]["n"] == 1
    assert "".join(d for e, d in events if e == "token") == "The budget is approved [1]."
    assert events[-1][0] == "done"
    system = seen["messages"][0]["content"]
    assert "[1] Weekly sync (0:00-0:59)" in system and "A team meeting." in system
    assert [m["role"] for m in seen["messages"][1:]] == ["user", "user"]  # system role from client dropped

    assert client.post("/api/chat", json={"question": "x"}, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/sources", json={"url": "file:///etc/passwd"}).status_code == 400
    assert client.delete("/api/sources/v1").status_code == 200
    assert store.search(fake_embed(["budget"])[0], ["v1"], k=2) == []


def test_ingest_pipeline():
    import shutil
    import subprocess

    mistral.embed = fake_embed
    mistral.chat = lambda messages, **_: json.dumps({"summary": "Notes.", "chapters": [{"start": "0:01", "title": "Intro"}]})
    mistral.transcribe = lambda audio, name, language=None: [{"text": f" heard {name} ", "start": 0.5, "end": 1.0}]
    store.init()

    with open(os.path.join(store.UPLOAD_DIR, "t1.txt"), "w", encoding="utf-8") as f:
        f.write("First paragraph about pricing.\n\nSecond paragraph about refunds.")
    store.create_source("t1", "document", "Notes", "notes.txt", file="t1.txt", meta={"ext": ".txt"})
    ingest.run("t1")
    src = store.get_source("t1")
    assert src["status"] == "ready", src["error"]
    assert src["insights"]["summary"] == "Notes." and src["insights"]["chapters"] == []  # no chapters for documents
    assert "refunds" in store.get_chunks("t1")[0]["text"]

    if shutil.which("ffmpeg"):
        path = os.path.join(store.UPLOAD_DIR, "a1.mp3")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=duration=3", path], check=True)
        ingest.PIECE_SECONDS = 1  # force several pieces to check timestamp offsets
        store.create_source("a1", "audio", "Clip", "clip.mp3", file="a1.mp3", meta={"ext": ".mp3"})
        ingest.run("a1")
        src = store.get_source("a1")
        assert src["status"] == "ready", src["error"]
        assert round(src["meta"]["duration"]) == 3 and src["insights"]["chapters"][0]["start"] == 1
        chunk = store.get_chunks("a1")[0]
        assert chunk["text"].count("heard") >= 3  # one transcription call per 1-second piece
        assert chunk["start_s"] == 0.5 and chunk["end_s"] > 2.5  # later pieces offset by their start time

    with open(os.path.join(store.UPLOAD_DIR, "bad.pdf"), "wb") as f:
        f.write(b"not a pdf")
    store.create_source("bad", "document", "Broken", "bad.pdf", file="bad.pdf", meta={"ext": ".pdf"})
    ingest.run("bad")
    assert store.get_source("bad")["status"] == "failed" and store.get_source("bad")["error"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"ok  {name}")
    print("all checks passed")
