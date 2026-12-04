"use strict";

/* ---------- small helpers ---------- */
const $ = (sel, root = document) => root.querySelector(sel);

function el(tag, props = {}, ...kids) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value == null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "style") node.style.cssText = value; // CSSOM, allowed by the CSP (style attributes aren't)
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  return fill(node, ...kids);
}

/** Replace a node's children, skipping null/false so conditional parts can be written inline. */
function fill(node, ...kids) {
  node.replaceChildren(...kids.flat().filter((k) => k != null && k !== false));
  return node;
}

const ICONS = {
  video: '<svg viewBox="0 0 16 16" aria-hidden="true"><rect x="1.5" y="3" width="13" height="10" rx="2" fill="none" stroke="currentColor" stroke-width="1.4"/><path d="M6.5 6v4l3.5-2z" fill="currentColor"/></svg>',
  audio: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2 7v2M5 4.5v7M8 2.5v11M11 5v6M14 7v2" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>',
  document: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4 1.5h5.5L13 5v9.5H4z" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/><path d="M9.5 1.5V5H13M6 8.5h5M6 11h5" fill="none" stroke="currentColor" stroke-width="1.2"/></svg>',
  close: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4.5 4.5l7 7M11.5 4.5l-7 7" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>',
  link: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M6.5 9.5l3-3M7 4.5l1-1a2.8 2.8 0 014 4l-1 1M9 11.5l-1 1a2.8 2.8 0 01-4-4l1-1" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>',
};
function icon(kind) {
  const t = document.createElement("template");
  t.innerHTML = ICONS[kind] || ICONS.document; // constant markup only
  return t.content.firstChild;
}

function fmtTime(sec) {
  const s = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${r}` : `${m}:${r}`;
}

async function api(path, opts = {}) {
  const res = await fetch(path, { ...opts, headers: { "Content-Type": "application/json", ...(opts.headers || {}) } });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `Request failed (${res.status}).`);
  return data;
}

let toastTimer;
function toast(message, isError = false) {
  const t = $("#toast");
  t.textContent = message;
  t.classList.toggle("is-error", isError);
  t.classList.add("is-on");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("is-on"), isError ? 6000 : 3200);
}

function load(key, fallback) {
  try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; }
}

/* ---------- state ---------- */
const KIND_LABEL = { video: "Video", audio: "Audio", document: "Document", link: "Video link" };
const TEXT_SOURCE_LABEL = { captions: "From captions", transcription: "Transcribed", ocr: "Read with OCR" };
const PROMPTS = [
  "Summarize the key points",
  "What decisions were made, and who owns the next steps?",
  "What questions are still open?",
  "Where do these sources disagree?",
];
const CITE_RE = /\[(\d{1,2}(?:\s*,\s*\d{1,2})*)\]/g;

const state = {
  sources: [],
  uploads: [],
  selected: new Set(load("cue.scope", [])),
  chats: loadChats(),
  chatId: load("cue.activeChat", null),
  messages: [],
  lastCitations: [],
  openId: null,
  openSource: null,
  playerFor: null,
  streaming: null,
  health: null,
};
if (!currentChat()) state.chatId = null;
state.messages = currentChat()?.messages || [];
state.lastCitations = lastCited();

const isTimed = (c) => c.kind !== "document" && c.start != null;
const isWorking = (s) => s.status === "queued" || s.status === "processing";

/* ---------- chat history (localStorage) ---------- */
// Function declarations (not arrow consts): these run while `state` is being initialised.
function newId() {
  return Date.now().toString(36) + Math.random().toString(36).slice(2, 7);
}
function currentChat() {
  return state.chats.find((c) => c.id === state.chatId);
}
function lastCited() {
  return citedOf([...state.messages].reverse().find((m) => m.role === "assistant") || {});
}

function loadChats() {
  const chats = load("cue.chats", null);
  if (Array.isArray(chats)) return chats;
  const old = load("cue.chat", []); // single-chat format from earlier versions
  localStorage.removeItem("cue.chat");
  const first = old.find((m) => m.role === "user");
  return first ? [{ id: newId(), title: first.content.slice(0, 80), updated: Date.now(), messages: old }] : [];
}

function saveChats(touched) {
  if (touched) touched.updated = Date.now();
  state.chats.sort((a, b) => b.updated - a.updated);
  state.chats = state.chats.slice(0, 50);
  try {
    localStorage.setItem("cue.chats", JSON.stringify(state.chats.map((c) => ({ ...c, messages: c.messages.slice(-60) }))));
    localStorage.setItem("cue.activeChat", JSON.stringify(state.chatId));
  } catch {
    toast("Browser storage is full. Delete old chats to keep saving new ones.", true);
  }
  renderChats();
}

function openChat(id) {
  if (id !== null && id === state.chatId) { closeLibraryOnMobile(); return; }
  if (state.streaming) state.streaming.abort();
  state.chatId = id;
  state.messages = currentChat()?.messages || [];
  state.lastCitations = lastCited();
  saveChats();
  renderThread();
  updateEvidence();
  closeLibraryOnMobile();
  $("#question").focus();
}

function deleteChat(chat) {
  if (!confirm(`Delete the chat "${chat.title}"?`)) return;
  state.chats = state.chats.filter((c) => c !== chat);
  if (chat.id === state.chatId) openChat(null);
  else saveChats();
}

function dayLabel(ts) {
  const d = new Date(ts);
  const days = Math.round((new Date().setHours(0, 0, 0, 0) - new Date(ts).setHours(0, 0, 0, 0)) / 864e5);
  if (days === 0) return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  return days === 1 ? "Yesterday" : d.toLocaleDateString([], { month: "short", day: "numeric" });
}

function renderChats() {
  const has = state.chats.length > 0;
  $("#chatHead").hidden = !has;
  $("#chatList").hidden = !has;
  $("#chatCount").textContent = state.chats.length || "";
  $("#chatList").replaceChildren(...state.chats.map((c) => el("li", { class: `chat-item${c.id === state.chatId ? " is-open" : ""}` },
    el("button", { type: "button", class: "chat-open", title: c.title, onclick: () => openChat(c.id),
      "aria-current": c.id === state.chatId ? "true" : null },
    el("span", {}, c.title), el("small", {}, dayLabel(c.updated))),
    el("button", { type: "button", class: "chat-del", title: "Delete chat", "aria-label": `Delete chat "${c.title}"`,
      onclick: () => deleteChat(c) }, icon("close")))));
}
function saveScope() {
  localStorage.setItem("cue.scope", JSON.stringify([...state.selected]));
}

/* ---------- library ---------- */
function subline(s) {
  if (s.status === "queued") return "Waiting to start";
  if (s.status === "processing") return s.progress || "Processing";
  if (s.status === "failed") return "Couldn't process. Open for details.";
  const m = s.meta || {};
  if (s.kind === "document") return m.pages ? `${m.pages} pages` : `${(m.ext || "").slice(1).toUpperCase()} document`;
  return [m.duration ? fmtTime(m.duration) : null, m.channel || KIND_LABEL[s.kind]].filter(Boolean).join(", ");
}

function renderLibrary() {
  const q = $("#search").value.trim().toLowerCase();
  const list = $("#sourceList");
  list.replaceChildren();

  for (const up of state.uploads) {
    list.append(el("li", { class: "src" },
      el("span"),
      el("div", { class: "src-main" },
        el("div", { class: "src-title" }, icon("video"), el("span", {}, up.title)),
        el("div", { class: "src-sub" }, `Uploading ${Math.round(up.pct * 100)}%`),
        el("div", { class: "src-bar has-value" }, el("i", { style: `width:${Math.round(up.pct * 100)}%; transform:none` })))));
  }

  for (const s of state.sources) {
    if (q && !s.title.toLowerCase().includes(q)) continue;
    const ready = s.status === "ready";
    const pick = el("input", {
      type: "checkbox", class: "src-pick", disabled: !ready, checked: ready && state.selected.has(s.id),
      "aria-label": `Include "${s.title}" in search`, title: ready ? "Include in search" : "Available once processed",
      onclick: (e) => e.stopPropagation(),
      onchange: (e) => {
        e.target.checked ? state.selected.add(s.id) : state.selected.delete(s.id);
        saveScope();
        renderScope();
      },
    });
    list.append(el("li", {
      class: `src${s.id === state.openId ? " is-open" : ""}`, tabindex: "0",
      onclick: () => openSource(s.id),
      onkeydown: (e) => { if (e.key === "Enter" && e.target === e.currentTarget) openSource(s.id); },
    },
      pick,
      el("div", { class: "src-main" },
        el("div", { class: "src-title" }, icon(s.kind), el("span", { title: s.title }, s.title)),
        el("div", { class: `src-sub${s.status === "failed" ? " is-failed" : ""}` }, subline(s)),
        isWorking(s) ? el("div", { class: "src-bar" }, el("i")) : null)));
  }

  $("#libEmpty").hidden = state.sources.length + state.uploads.length > 0;
  $("#libCount").textContent = state.sources.length || "";
  renderScope();
}

function pickedIds() {
  const ready = new Set(state.sources.filter((s) => s.status === "ready").map((s) => s.id));
  return [...state.selected].filter((id) => ready.has(id));
}

function renderScope() {
  const readyCount = state.sources.filter((s) => s.status === "ready").length;
  const picked = pickedIds();
  const scope = $("#scope");
  if (picked.length) {
    scope.replaceChildren("Searching ", el("strong", {}, `${picked.length} of ${readyCount}`), " sources",
      el("button", { type: "button", onclick: () => { state.selected.clear(); saveScope(); renderLibrary(); } }, "Search all"));
  } else if (readyCount) {
    scope.replaceChildren("Searching ", el("strong", {}, readyCount === 1 ? "1 source" : `all ${readyCount} sources`));
  } else {
    scope.replaceChildren("No sources ready yet");
  }
}

let pollTimer;
async function refreshSources() {
  clearTimeout(pollTimer);
  try {
    const { sources } = await api("/api/sources");
    const before = new Map(state.sources.map((s) => [s.id, s.status]));
    state.sources = sources;
    const ids = new Set(sources.map((s) => s.id));
    state.selected.forEach((id) => ids.has(id) || state.selected.delete(id));

    for (const s of sources) {
      const was = before.get(s.id);
      if (was && was !== s.status) {
        if (s.status === "ready") toast(`"${s.title}" is ready to search.`);
        if (s.status === "failed") toast(`"${s.title}" couldn't be processed.`, true);
      }
      if (s.id === state.openId) {
        if (s.status === "ready" && was !== "ready") openSource(s.id, { reload: true });
        else if (s.status !== "ready") renderPending(s);
      }
    }
    renderLibrary();
    if (!state.messages.length) renderThread();
  } catch (e) {
    console.error(e);
  }
  if (state.sources.some(isWorking)) pollTimer = setTimeout(refreshSources, 2500);
}

/* ---------- uploads & add dialog ---------- */
let pendingFiles = [];
let addMode = "file";

function openAddDialog() {
  pendingFiles = [];
  $("#fileInput").value = "";
  $("#urlInput").value = "";
  $("#dropFiles").textContent = "";
  $("#addError").textContent = "";
  setAddMode("file");
  $("#addDialog").showModal();
}

function setAddMode(mode) {
  addMode = mode;
  $("#modeFile").setAttribute("aria-selected", mode === "file");
  $("#modeLink").setAttribute("aria-selected", mode === "link");
  $("#drop").hidden = mode !== "file";
  $("#linkField").hidden = mode !== "link";
  if (mode === "link") $("#urlInput").focus();
}

function showPendingFiles() {
  $("#dropFiles").textContent = pendingFiles.length === 1 ? pendingFiles[0].name
    : pendingFiles.length ? `${pendingFiles.length} files selected` : "";
}

async function submitAdd() {
  const language = $("#langSelect").value;
  const error = $("#addError");
  error.textContent = "";
  if (addMode === "file") {
    if (!pendingFiles.length) { error.textContent = "Choose at least one file."; return; }
    pendingFiles.forEach((f) => uploadFile(f, language));
    $("#addDialog").close();
    return;
  }
  const url = $("#urlInput").value.trim();
  if (!/^https?:\/\/\S+$/i.test(url)) { error.textContent = "Paste a full link that starts with https://"; return; }
  $("#addSubmit").disabled = true;
  try {
    await api("/api/sources", { method: "POST", body: JSON.stringify({ url, language }) });
    $("#addDialog").close();
    toast("Added. Processing has started.");
    refreshSources();
  } catch (e) {
    error.textContent = e.message;
  } finally {
    $("#addSubmit").disabled = false;
  }
}

function uploadFile(file, language) {
  const maxMb = state.health?.max_upload_mb;
  if (maxMb && file.size > maxMb * 1024 * 1024) {
    toast(`"${file.name}" is larger than the ${maxMb} MB limit.`, true);
    return;
  }
  const item = { title: file.name, pct: 0 };
  state.uploads.push(item);
  renderLibrary();
  renderThread();

  const form = new FormData();
  form.append("file", file);
  if (language) form.append("language", language);
  const xhr = new XMLHttpRequest();
  const done = () => { state.uploads = state.uploads.filter((u) => u !== item); };
  xhr.open("POST", "/api/sources");
  xhr.upload.onprogress = (e) => { if (e.lengthComputable) { item.pct = e.loaded / e.total; renderLibrary(); } };
  xhr.onload = () => {
    done();
    if (xhr.status >= 200 && xhr.status < 300) refreshSources();
    else {
      let message = `Upload of "${file.name}" failed (${xhr.status}).`;
      try { message = JSON.parse(xhr.responseText).error || message; } catch { /* keep default */ }
      toast(message, true);
      renderLibrary();
    }
  };
  xhr.onerror = () => { done(); renderLibrary(); toast(`Upload of "${file.name}" failed. Check your connection.`, true); };
  xhr.send(form);
}

/* ---------- conversation ---------- */
function welcomeView() {
  if (!state.sources.length && !state.uploads.length) {
    const use = (title, text) => el("li", {}, el("b", {}, title), el("span", {}, text));
    return el("div", { class: "welcome" },
      el("h1", {}, "Ask your recordings and documents."),
      el("p", {}, "Add a meeting, a lecture, a YouTube video or a PDF. Cue transcribes and indexes it, then answers your questions with links to the exact minute or page."),
      el("ul", { class: "uses" },
        use("Meetings and calls", "Pull out decisions, owners and deadlines from an hour-long recording."),
        use("Lectures and tutorials", "Jump straight to the minute a concept was explained."),
        use("Reports, papers, contracts", "Find the clause or the figure, with the page it's on."),
        use("Interviews and podcasts", "Compare what different people said about the same topic.")),
      el("button", { class: "btn btn-primary", type: "button", onclick: openAddDialog }, "Add your first source"));
  }
  const ready = state.sources.some((s) => s.status === "ready");
  return el("div", { class: "welcome" },
    el("h1", {}, ready ? "What do you want to know?" : "Your sources are being prepared."),
    el("p", {}, ready
      ? "Answers cite the passages they come from. Select a citation to jump to that moment or page."
      : "Processing takes a minute or two per hour of video. You can ask questions as soon as a source is ready."),
    ready ? el("div", { class: "prompts" }, PROMPTS.map((p) => el("button", { type: "button", onclick: () => ask(p) }, p))) : null);
}

function citeLabel(c) {
  return isTimed(c) ? fmtTime(c.start) : c.page ? `p. ${c.page}` : `§${c.idx + 1}`;
}

function citeChip(c, tag = "button") {
  const cls = `cite ${isTimed(c) ? "is-time" : c.page ? "is-page" : ""}`;
  if (tag !== "button") return el(tag, { class: cls }, citeLabel(c));
  return el("button", {
    type: "button", class: cls, title: c.title, "aria-label": `Source ${c.n}: ${c.title}, ${citeLabel(c)}`,
    onclick: () => openCitation(c),
  }, citeLabel(c));
}

function linkCitations(root, citations) {
  const byN = new Map(citations.map((c) => [c.n, c]));
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const nodes = [];
  while (walker.nextNode()) {
    const t = walker.currentNode;
    if (/\[\d/.test(t.data) && !t.parentElement.closest("code, pre")) nodes.push(t);
  }
  for (const t of nodes) {
    const frag = document.createDocumentFragment();
    let last = 0;
    for (const m of t.data.matchAll(CITE_RE)) {
      const chips = m[1].split(",").map((n) => byN.get(Number(n))).filter(Boolean);
      if (!chips.length) continue;
      const end = m.index + m[0].length;
      const tail = /^[.,;:!?)]+/.exec(t.data.slice(end))?.[0] || ""; // keep "[2]." from wrapping apart
      frag.append(t.data.slice(last, m.index), el("span", { class: "nobr" }, chips.map((c) => citeChip(c)), tail));
      last = end + tail.length;
    }
    frag.append(t.data.slice(last));
    t.replaceWith(frag);
  }
}

function renderAnswer(node, text, citations) {
  node.innerHTML = DOMPurify.sanitize(marked.parse(text || ""));
  linkCitations(node, citations || []);
}

/** The citations an answer actually references, in retrieval order. */
function citedOf(msg) {
  const ns = new Set([...(msg.content || "").matchAll(CITE_RE)].flatMap((m) => m[1].split(",").map(Number)));
  return (msg.citations || []).filter((c) => ns.has(c.n));
}

function evidenceList(msg) {
  const items = citedOf(msg);
  if (!items.length) return null;
  return el("details", { class: "evidence-list" },
    el("summary", {}, items.length === 1 ? "1 cited passage" : `${items.length} cited passages`),
    items.map((c) => el("button", { type: "button", class: "ev-item", onclick: () => openCitation(c) },
      citeChip(c, "span"), el("b", {}, c.title), el("p", {}, c.text))));
}

function messageView(msg) {
  if (msg.role === "user") return el("div", { class: "msg" }, el("div", { class: "msg-user" }, msg.content));
  const answer = el("div", { class: "answer" });
  renderAnswer(answer, msg.content, msg.citations);
  return el("div", { class: "msg" }, answer,
    msg.error ? el("p", { class: "answer-error" }, msg.error) : null,
    evidenceList(msg));
}

function renderThread() {
  const thread = $("#thread");
  thread.replaceChildren(...(state.messages.length ? state.messages.map(messageView) : [welcomeView()]));
  thread.scrollTop = thread.scrollHeight;
}

function setBusy(busy) {
  const btn = $("#sendBtn");
  btn.textContent = busy ? "Stop" : "Ask";
  btn.classList.toggle("btn-quiet", busy);
  btn.classList.toggle("btn-primary", !busy);
}

async function ask(question) {
  question = question.trim();
  if (!question || state.streaming) return;
  let chat = currentChat();
  if (!chat) {
    chat = { id: newId(), title: question.slice(0, 80), updated: Date.now(), messages: state.messages };
    state.chats.unshift(chat);
    state.chatId = chat.id;
  }
  const history = state.messages.slice(-6).map(({ role, content }) => ({ role, content }));
  const reply = { role: "assistant", content: "", citations: [] };
  state.messages.push({ role: "user", content: question }, reply);
  saveChats(chat);
  renderThread();

  const thread = $("#thread");
  const node = thread.lastElementChild;
  const answer = $(".answer", node);
  answer.classList.add("is-streaming");
  answer.replaceChildren(el("p", { class: "thinking" }, "Searching your sources"));

  const ctrl = new AbortController();
  state.streaming = ctrl;
  setBusy(true);
  let frame = 0;
  const paint = () => {
    frame = 0;
    renderAnswer(answer, reply.content, reply.citations);
    const nearBottom = thread.scrollHeight - thread.scrollTop - thread.clientHeight < 160;
    if (nearBottom) thread.scrollTop = thread.scrollHeight;
  };

  try {
    const res = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question, history, source_ids: pickedIds() }),
      signal: ctrl.signal,
    });
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || `Request failed (${res.status}).`);

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let cut;
      while ((cut = buffer.indexOf("\n\n")) >= 0) {
        const block = buffer.slice(0, cut);
        buffer = buffer.slice(cut + 2);
        const event = /^event: (.*)$/m.exec(block)?.[1];
        const data = JSON.parse(/^data: (.*)$/m.exec(block)?.[1] ?? "null");
        if (event === "sources") {
          reply.citations = data;
        } else if (event === "token") {
          reply.content += data;
          if (!frame) frame = requestAnimationFrame(paint);
        } else if (event === "error") {
          reply.error = data;
        }
      }
    }
  } catch (e) {
    if (e.name !== "AbortError") reply.error = e.message;
  } finally {
    cancelAnimationFrame(frame);
    state.streaming = null;
    setBusy(false);
    if (!reply.content && !reply.error) reply.error = "Stopped.";
    node.replaceWith(messageView(reply));
    if (state.chatId === chat.id) {
      state.lastCitations = citedOf(reply);
      updateEvidence();
    }
    saveChats(chat);
  }
}

/* ---------- viewer ---------- */
function showViewer() {
  $("#app").classList.add("has-viewer");
  $("#viewer").hidden = false;
  syncScrim();
}

function closeViewer() {
  state.openId = null;
  state.openSource = null;
  state.playerFor = null;
  $("#player").replaceChildren();
  $("#app").classList.remove("has-viewer");
  $("#viewer").hidden = true;
  syncScrim();
  renderLibrary();
}

function selectTab(which) {
  const notes = which === "notes";
  $("#tabNotes").setAttribute("aria-selected", notes);
  $("#tabText").setAttribute("aria-selected", !notes);
  $("#panelNotes").hidden = !notes;
  $("#panelText").hidden = notes;
}

function metaTags(s) {
  const m = s.meta || {};
  return [KIND_LABEL[s.kind], m.duration ? fmtTime(m.duration) : null, m.pages ? `${m.pages} pages` : null,
    TEXT_SOURCE_LABEL[m.text_source], s.chunks ? `${s.chunks.length} passages` : null]
    .filter(Boolean).map((t) => el("span", { class: "tag" }, t));
}

function deleteButton(s) {
  return el("button", {
    type: "button", class: "btn btn-danger btn-small",
    onclick: async () => {
      if (!confirm(`Delete "${s.title}"? It will no longer be searchable.`)) return;
      try {
        await api(`/api/sources/${s.id}`, { method: "DELETE" });
        state.selected.delete(s.id);
        saveScope();
        closeViewer();
        toast("Deleted.");
        refreshSources();
      } catch (e) { toast(e.message, true); }
    },
  }, "Delete");
}

function renderPending(s) {
  state.openSource = null;
  state.playerFor = null;
  $("#viewerTitle").textContent = s.title;
  $("#viewerMeta").replaceChildren(...metaTags(s));
  $("#viewerActions").replaceChildren(deleteButton(s));
  $("#player").replaceChildren();
  $("#evidence").replaceChildren();
  $(".tabs").hidden = true;
  selectTab("notes");
  $("#panelText").replaceChildren();
  $("#panelNotes").replaceChildren(s.status === "failed"
    ? el("div", { class: "notice is-error" },
      el("p", {}, s.error || "Processing failed."),
      el("button", {
        type: "button", class: "btn btn-quiet btn-small",
        onclick: async () => {
          try { await api(`/api/sources/${s.id}/retry`, { method: "POST" }); refreshSources(); }
          catch (e) { toast(e.message, true); }
        },
      }, "Try again"))
    : el("div", { class: "notice" },
      el("p", {}, s.progress || "Waiting to start"),
      el("div", { class: "src-bar" }, el("i"))));
}

async function openSource(id, opts = {}) {
  closeLibraryOnMobile();
  const listed = state.sources.find((s) => s.id === id);
  if (!listed) { toast("That source has been deleted.", true); return; }
  state.openId = id;
  showViewer();
  renderLibrary();
  if (listed.status !== "ready") { renderPending(listed); return; }
  if (state.openSource?.id !== id || opts.reload) {
    try {
      const full = await api(`/api/sources/${id}`);
      if (state.openId !== id) return;
      state.openSource = full;
    } catch (e) { toast(e.message, true); return; }
    renderViewer();
  }
  if (opts.chunkId != null) { selectTab("text"); focusPassage(opts.chunkId); }
  if (opts.seek != null) seekTo(opts.seek);
}

function youtubeSrc(videoId, start = 0, autoplay = false) {
  return `https://www.youtube-nocookie.com/embed/${encodeURIComponent(videoId)}?rel=0&start=${Math.floor(start)}${autoplay ? "&autoplay=1" : ""}`;
}

function renderPlayer(s) {
  const player = $("#player");
  player.classList.toggle("is-audio", s.kind === "audio");
  if (s.meta?.youtube_id) {
    player.replaceChildren(el("iframe", {
      src: youtubeSrc(s.meta.youtube_id), title: s.title, allowfullscreen: true,
      allow: "autoplay; encrypted-media; picture-in-picture", referrerpolicy: "strict-origin-when-cross-origin",
    }));
  } else if (s.kind === "video" || s.kind === "audio") {
    const media = el(s.kind, { src: `/api/sources/${s.id}/media`, controls: true, preload: "metadata" });
    media.addEventListener("error", () => player.replaceChildren(
      el("p", { class: "player-note" }, "This file format can't play in the browser. The transcript is still searchable.")));
    player.replaceChildren(media);
  } else {
    player.replaceChildren();
  }
}

function seekTo(sec) {
  const s = state.openSource;
  const media = $("#player video, #player audio");
  if (media) {
    media.currentTime = sec;
    media.play().catch(() => {});
  } else if (s?.meta?.youtube_id) {
    $("#player iframe").src = youtubeSrc(s.meta.youtube_id, sec, true);
  } else if (s?.meta?.webpage_url) {
    window.open(s.meta.webpage_url, "_blank", "noopener");
  }
}

function exportNotes() {
  const s = state.openSource;
  const i = s.insights || {};
  const out = [`# ${s.title}`, "", `Source: ${s.meta?.webpage_url || s.origin}`, ""];
  const section = (title, rows) => { if (rows?.length) out.push(`## ${title}`, "", ...rows, ""); };
  if (i.summary) out.push("## Summary", "", i.summary, "");
  section("Key points", i.key_points?.map((p) => `- ${p}`));
  section("Chapters", i.chapters?.map((c) => `- ${fmtTime(c.start)} ${c.title}`));
  section("Action items", i.action_items?.map((a) =>
    `- [ ] ${a.task}${a.owner ? ` (owner: ${a.owner})` : ""}${a.due ? ` (due: ${a.due})` : ""}`));
  section("Decisions", i.decisions?.map((d) => `- ${d}`));
  section("Open questions", i.open_questions?.map((q) => `- ${q}`));
  section(s.kind === "document" ? "Text" : "Transcript", s.chunks.map((c) =>
    `${c.start_s != null && s.kind !== "document" ? `[${fmtTime(c.start_s)}] ` : c.page ? `[p. ${c.page}] ` : ""}${c.text}\n`));

  const blob = new Blob([out.join("\n")], { type: "text/markdown" });
  const a = el("a", { href: URL.createObjectURL(blob), download: `${s.title.replace(/[^\w\- ]+/g, "").trim() || "notes"}.md` });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}

function renderViewer() {
  const s = state.openSource;
  $("#viewerTitle").textContent = s.title;
  $("#viewerMeta").replaceChildren(...metaTags(s));
  fill($("#viewerActions"),
    el("button", { type: "button", class: "btn btn-quiet btn-small", onclick: exportNotes }, "Export notes"),
    s.meta?.webpage_url ? el("a", { class: "btn btn-quiet btn-small", href: s.meta.webpage_url, target: "_blank", rel: "noopener" }, "Open original") : null,
    deleteButton(s));
  if (state.playerFor !== s.id) {
    renderPlayer(s);
    state.playerFor = s.id;
    selectTab("notes");
  }
  $(".tabs").hidden = false;
  $("#tabText").textContent = s.kind === "document" ? "Text" : "Transcript";
  renderNotes(s);
  renderText(s);
  updateEvidence();
}

function timeButton(sec) {
  return el("button", { type: "button", class: "time-btn", onclick: () => seekTo(sec), "aria-label": `Play from ${fmtTime(sec)}` }, fmtTime(sec));
}

function renderNotes(s) {
  const i = s.insights || {};
  const panel = $("#panelNotes");
  const block = (title, items, render) => items?.length
    ? el("section", { class: "notes-block" }, el("h3", {}, title), render(items)) : null;
  const bullets = (items) => el("ul", {}, items.map((t) => el("li", {}, t)));
  fill(panel,
    i.error ? el("div", { class: "notice is-error" }, el("p", {}, i.error)) : null,
    i.summary ? el("p", { class: "notes-summary" }, i.summary) : null,
    i.topics?.length ? el("div", { class: "topics" }, i.topics.map((t) => el("span", { class: "tag" }, t))) : null,
    block("Key points", i.key_points, bullets),
    block("Chapters", s.kind === "document" ? [] : i.chapters, (items) => el("ul", { class: "chapters" },
      items.map((c) => el("li", {}, timeButton(c.start), el("span", {}, c.title))))),
    block("Action items", i.action_items, (items) => el("ul", {}, items.map((a) => el("li", {}, a.task,
      a.owner || a.due ? el("div", { class: "owner" }, [a.owner && `Owner: ${a.owner}`, a.due && `Due: ${a.due}`].filter(Boolean).join(", ")) : null)))),
    block("Decisions", i.decisions, bullets),
    block("Open questions", i.open_questions, bullets));
  if (!panel.childElementCount) panel.append(el("div", { class: "notice" }, el("p", {}, "No notes for this source.")));
}

function renderText(s) {
  const timed = s.kind !== "document";
  $("#panelText").replaceChildren(...s.chunks.map((c) => el("div", { class: `passage${timed ? "" : " is-page"}`, "data-chunk": c.id },
    timed && c.start_s != null ? timeButton(c.start_s)
      : el("span", { class: "time-btn is-page" }, c.page ? `p. ${c.page}` : `§${c.idx + 1}`),
    el("p", {}, c.text))));
}

function focusPassage(chunkId) {
  const node = $(`#panelText [data-chunk="${chunkId}"]`);
  if (!node) return;
  node.scrollIntoView({ block: "center", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
  node.classList.remove("flash");
  void node.offsetWidth;
  node.classList.add("flash");
}

/* The evidence strip: where in the open source the latest answer drew from. */
function updateEvidence() {
  const s = state.openSource;
  const box = $("#evidence");
  box.replaceChildren();
  if (!s) return;
  const cites = state.lastCitations.filter((c) => c.source_id === s.id);
  const citedIds = new Set(cites.map((c) => c.chunk_id));
  document.querySelectorAll("#panelText .passage").forEach((p) => p.classList.toggle("is-cited", citedIds.has(Number(p.dataset.chunk))));

  const timed = s.kind !== "document";
  const last = s.chunks[s.chunks.length - 1];
  const span = timed ? (s.meta?.duration || last?.end_s || 0) : (s.meta?.pages || 0);
  const chapters = timed ? s.insights?.chapters || [] : [];
  if (!span || (!cites.length && !chapters.length)) return;

  const pct = (v) => `${Math.min(100, Math.max(0, (v / span) * 100))}%`;
  const strip = el("div", { class: `strip${timed ? "" : " is-pages"}` });
  chapters.forEach((c, n) => {
    const end = chapters[n + 1]?.start ?? span;
    strip.append(el("button", {
      type: "button", class: "strip-chapter", style: `left:${pct(c.start)};width:${pct(end - c.start)}`,
      title: `${fmtTime(c.start)} ${c.title}`, "aria-label": `Chapter: ${c.title}`, onclick: () => seekTo(c.start),
    }));
  });
  for (const c of cites) {
    const at = timed ? c.start : (c.page || 1) - 0.5;
    if (at == null) continue;
    strip.append(el("button", {
      type: "button", class: "strip-mark", style: `left:${pct(at)}`, title: `[${c.n}] ${citeLabel(c)}`,
      "aria-label": `Cited passage ${c.n} at ${citeLabel(c)}`, onclick: () => openCitation(c),
    }));
  }
  const label = cites.length
    ? `${cites.length} ${timed ? "moment" : "passage"}${cites.length === 1 ? "" : "s"} used in the last answer`
    : "Chapters";
  box.append(el("div", { class: "strip-label" }, el("span", {}, label), el("span", {}, timed ? fmtTime(span) : `${span} pages`)), strip);
}

function openCitation(c) {
  openSource(c.source_id, { chunkId: c.chunk_id, seek: isTimed(c) ? c.start : null });
}

/* ---------- responsive drawers ---------- */
const narrow = matchMedia("(max-width: 1180px)");
function syncScrim() {
  const app = $("#app");
  $("#scrim").hidden = !(app.classList.contains("lib-open") || (narrow.matches && !$("#viewer").hidden));
}
function closeLibraryOnMobile() {
  $("#app").classList.remove("lib-open");
  syncScrim();
}

/* ---------- wiring ---------- */
function init() {
  $("#addBtn").addEventListener("click", openAddDialog);
  $("#search").addEventListener("input", renderLibrary);
  $("#modeFile").addEventListener("click", () => setAddMode("file"));
  $("#modeLink").addEventListener("click", () => setAddMode("link"));
  $("#addSubmit").addEventListener("click", submitAdd);
  $("#urlInput").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); submitAdd(); } });
  $("#fileInput").addEventListener("change", (e) => { pendingFiles = [...e.target.files]; showPendingFiles(); });
  const drop = $("#drop");
  drop.addEventListener("dragover", () => drop.classList.add("is-over"));
  drop.addEventListener("dragleave", () => drop.classList.remove("is-over"));
  drop.addEventListener("drop", () => drop.classList.remove("is-over"));

  // Drop files anywhere on the page.
  let depth = 0;
  const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
  document.addEventListener("dragenter", (e) => {
    if (!hasFiles(e) || $("#addDialog").open) return;
    depth++;
    $("#dragVeil").hidden = false;
  });
  document.addEventListener("dragleave", (e) => {
    if (!hasFiles(e) || $("#addDialog").open) return;
    if (--depth <= 0) { depth = 0; $("#dragVeil").hidden = true; }
  });
  document.addEventListener("dragover", (e) => { if (hasFiles(e)) e.preventDefault(); });
  document.addEventListener("drop", (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    depth = 0;
    $("#dragVeil").hidden = true;
    const files = [...e.dataTransfer.files];
    if ($("#addDialog").open) { pendingFiles = files; showPendingFiles(); }
    else files.forEach((f) => uploadFile(f, ""));
  });

  const q = $("#question");
  const grow = () => { q.style.height = "auto"; q.style.height = `${Math.min(q.scrollHeight, 200)}px`; };
  q.addEventListener("input", grow);
  q.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("#composer").requestSubmit(); }
  });
  $("#composer").addEventListener("submit", (e) => {
    e.preventDefault();
    if (state.streaming) { state.streaming.abort(); return; }
    const text = q.value;
    if (!text.trim()) return;
    q.value = "";
    grow();
    ask(text);
  });

  $("#newChatBtn").addEventListener("click", () => openChat(null));

  $("#tabNotes").addEventListener("click", () => selectTab("notes"));
  $("#tabText").addEventListener("click", () => selectTab("text"));
  $("#closeViewer").addEventListener("click", closeViewer);
  $("#menuBtn").addEventListener("click", () => { $("#app").classList.add("lib-open"); syncScrim(); });
  $("#scrim").addEventListener("click", () => {
    if ($("#app").classList.contains("lib-open")) closeLibraryOnMobile();
    else closeViewer();
  });
  narrow.addEventListener("change", syncScrim);
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !$("#addDialog").open && !$("#viewer").hidden) closeViewer();
  });

  api("/api/health").then((h) => {
    state.health = h;
    $("#maxMb").textContent = h.max_upload_mb;
    const notes = [];
    if (!h.mistral_key) notes.push("Add MISTRAL_API_KEY to your .env file and restart the server to process sources and ask questions.");
    if (!h.ffmpeg) notes.push("Install ffmpeg on the server to process audio and video.");
    $("#healthNote").textContent = notes.join(" ");
    $("#healthNote").hidden = !notes.length;
  }).catch(() => {});

  renderLibrary();
  renderChats();
  renderThread();
  refreshSources();
}

init();
