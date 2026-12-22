/* Rebuttal Studio front-end. No build step: CodeMirror 5 + pdf.js 3 from CDN. */
"use strict";
pdfjsLib.GlobalWorkerOptions.workerSrc = "https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/pdf.worker.min.js";

const $ = (s) => document.querySelector(s);
const api = async (url, opt) => {
  const r = await fetch(url, opt);
  return r.json();
};
const PREFERRED = ["rebutal.tex", "main_paper.tex", "suppl.tex", "review.md"];
const S = {
  files: [], cur: null, docs: {}, engine: null,
  texTarget: "rebutal.tex", pdfStem: null, pdf: null, zoom: +localStorage.zoom || 1,
  assistant: "codex", busy: false, outline: [], errors: [], warnings: [],
  auto: localStorage.auto !== "0", compiling: null, compileAgain: false, builtFrom: {},
};

/* ------------------------------------------------------------ helpers */
let toastT;
function toast(msg, ms = 2600) {
  const t = $("#toast");
  t.textContent = msg; t.hidden = false;
  clearTimeout(toastT); toastT = setTimeout(() => (t.hidden = true), ms);
}
function status(text, kind = "") {
  const p = $("#status");
  p.textContent = text; p.className = "pill " + kind;
}
const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };
const ext = (f) => f.split(".").pop();
const stem = (f) => f.replace(/\.[^.]+$/, "");
const esc = (s) => s.replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const stripTex = (s) => s
  .replace(/%.*$/gm, "")
  .replace(/\\(?:textbf|textit|emph|add|texttt|mathrm|text)\{([^{}]*)\}/g, "$1")
  .replace(/\\[a-zA-Z@]+\*?(\[[^\]]*\])?/g, " ")
  .replace(/[{}$~\\]/g, " ")
  .replace(/\s+/g, " ").trim();

/* ------------------------------------------------------------ editor */
const cm = CodeMirror($("#editor"), {
  lineNumbers: true, lineWrapping: true, styleActiveLine: true, matchBrackets: true,
  indentUnit: 2, tabSize: 2, gutters: ["CodeMirror-linenumbers", "err"],
  extraKeys: {
    "Ctrl-S": () => compile(), "Cmd-S": () => compile(),
    "Ctrl-L": () => askAssistant(), "Cmd-L": () => askAssistant(),
    "Ctrl-J": () => forwardSync(), "Cmd-J": () => forwardSync(),
    "Ctrl-F": "findPersistent", "Cmd-F": "findPersistent",
  },
});

function modeFor(f) { return { tex: "stex", sty: "stex", cls: "stex", bib: "stex", md: "markdown" }[ext(f)] || null; }

async function openFile(name, line) {
  if (!S.docs[name]) {
    const r = await api(`/api/file?path=${encodeURIComponent(name)}`);
    if (r.error) { toast(`Cannot open ${name}: ${r.error}`, 6000); return; }
    const doc = CodeMirror.Doc(r.text, modeFor(name));
    S.docs[name] = { doc, mtime: r.mtime, dirty: false };
    doc.on("change", (d, ch) => { if (ch.origin !== "setValue") markDirty(name); });
    doc.setCursor({ line: +localStorage["line-" + name] || 0, ch: 0 });
  }
  S.cur = name;
  cm.swapDoc(S.docs[name].doc);
  if (!line) cm.scrollIntoView(null, cm.getScrollerElement().clientHeight * 0.3);
  $("#fileLabel").textContent = name;
  $("#dirty").hidden = !S.docs[name].dirty;
  $("#banner").hidden = true;
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.f === name));
  localStorage.lastFile = name;
  buildOutline();
  applyErrorMarks();
  if (ext(name) === "tex") { S.texTarget = name;
    await showPdf(stem(name));
    if (S.cur !== name) return;
    if (S.builtAt < S.docs[name].mtime) autoCompile(name);  // PDF is older than the source
  }
  else if (ext(name) === "md") showMarkdown();
  updateCtx();
  if (line) jumpTo(line, { sync: true });
  cm.focus();
}

const autosave = {};  // one timer per file, so switching tabs never drops a save
function markDirty(name) {
  S.docs[name].dirty = true;
  if (name === S.cur) { $("#dirty").hidden = false; buildOutlineSoon(); if (ext(name) === "md") mdSoon(); }
  status("Unsaved", "");
  (autosave[name] ||= debounce(async () => { if (await save(name)) autoCompile(name); }, 1200))();
}
/* Saves of one file run one after another. Resolves to true when the disk has the editor's text. */
function save(name) {
  const d = S.docs[name];
  return (d.saving = (d.saving || Promise.resolve()).then(() => saveNow(name)));
}
async function saveNow(name) {
  const d = S.docs[name];
  if (!d.dirty) return true;
  const text = d.doc.getValue();
  let r;
  d.inFlight = true;
  try {
    r = await api(`/api/file?path=${encodeURIComponent(name)}`, {
      method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text, base: d.mtime }),
    });
  } catch {
    status("Server unreachable · not saved", "err");
    autosaveRetry(name);
    return false;
  } finally { d.inFlight = false; }
  if (r.conflict) { status("Not saved · file changed on disk", "err"); if (name === S.cur) showConflict(name, r.mtime); return false; }
  if (r.error) { status("Save failed", "err"); toast(r.error); return false; }
  d.mtime = r.mtime;
  if (d.doc.getValue() === text) { d.dirty = false; if (name === S.cur) $("#dirty").hidden = true; }
  status("Saved", "ok");
  return true;
}
const autosaveRetry = debounce((name) => save(name), 3000);
const saveAll = async () => (await Promise.all(Object.keys(S.docs).map(save))).every(Boolean);

function jumpTo(line, { sync = false } = {}) {
  const l = Math.max(0, line - 1);
  cm.setCursor({ line: l, ch: 0 });
  const y = cm.charCoords({ line: l, ch: 0 }, "local").top;
  cm.scrollTo(null, y - cm.getScrollInfo().clientHeight * 0.3);
  cm.addLineClass(l, "background", "flash-line");
  setTimeout(() => cm.removeLineClass(l, "background", "flash-line"), 1400);
  if (sync) forwardSync(line);
}

/* Reload files changed on disk (by an assistant or another editor). */
async function checkDisk(names = Object.keys(S.docs)) {
  const changed = [];
  for (const name of names) {
    const d = S.docs[name];
    if (d.inFlight) continue;  // our own save is landing; its new mtime is not a conflict
    const r = await api(`/api/mtime?path=${encodeURIComponent(name)}`);
    if (!r.mtime || d.inFlight || r.mtime === d.mtime) continue;
    if (d.dirty) {
      if (name === S.cur) showConflict(name, r.mtime);
      continue;
    }
    const f = await api(`/api/file?path=${encodeURIComponent(name)}`);
    if (f.error || d.dirty || d.inFlight) continue;  // typed meanwhile: keep it, the next save reports the conflict
    d.mtime = f.mtime;
    if (f.text === d.doc.getValue()) continue;
    const cur = d.doc.getCursor(), sc = name === S.cur ? cm.getScrollInfo() : null;
    d.doc.setValue(f.text);  // origin "setValue" -> not marked dirty; Ctrl+Z brings the old text back
    d.doc.setCursor(cur);
    if (sc && name === S.cur) cm.scrollTo(sc.left, sc.top);
    changed.push(name);
  }
  if (changed.includes(S.cur)) { buildOutline(); if (ext(S.cur) === "md") showMarkdown(); }
  return changed;
}
function showConflict(name, mtime) {
  const b = $("#banner");
  b.innerHTML = `<b>${esc(name)}</b> changed on disk while you have unsaved edits.
    <button class="btn sm" id="bReload">Load disk version</button>
    <button class="btn sm ghost" id="bKeep">Keep mine</button>`;
  b.hidden = false;
  $("#bReload").onclick = async () => { S.docs[name].dirty = false; S.docs[name].mtime = 0; b.hidden = true; $("#dirty").hidden = true; await checkDisk([name]); autoCompile(name); };
  $("#bKeep").onclick = async () => { S.docs[name].mtime = mtime; b.hidden = true; if (await save(name)) autoCompile(name); };
}
setInterval(async () => {
  if (!S.cur || S.busy || document.hidden) return;
  try { (await checkDisk()).forEach(autoCompile); } catch { status("Server unreachable", "err"); }
}, 3000);

/* ------------------------------------------------------------ outline */
function parseOutline(text, name) {
  const lines = text.split("\n");
  const groups = [];
  let g = null, n = 0;
  const newGroup = (title, line, kind) => { g = { title, line, kind, items: [] }; groups.push(g); n = 0; };
  if (ext(name) === "md") {
    lines.forEach((l, i) => {
      let m;
      if ((m = l.match(/^Reviewer:?\s*(\d+)/i))) newGroup(`Reviewer ${m[1]}`, i + 1);
      else if ((m = l.match(/^#{1,3}\s+(.*)/))) newGroup(m[1], i + 1);
      else if ((m = l.match(/^\s*(\d+)\.\s+(.*)/)) && g) g.items.push({ num: m[1], text: m[2], line: i + 1 });
    });
    return groups;
  }
  for (let i = 0; i < lines.length; i++) {
    const l = lines[i];
    if (/^\s*%/.test(l)) continue;
    let m;
    if ((m = l.match(/\\Reviewer\{(\d+)\}/)) && !/newcommand/.test(l)) newGroup(`Reviewer ${m[1]}`, i + 1, "rev");
    else if ((m = l.match(/\\section\*?\{(.+?)\}\s*$/) || l.match(/\\section\*?\{([^}]*)\}/))) newGroup(stripTex(m[1]), i + 1, "sec");
    else if ((m = l.match(/\\subsection\*?\{(.+?)\}\s*$/) || l.match(/\\subsection\*?\{([^}]*)\}/))) {
      if (!g) newGroup("Document", 1, "sec");
      g.items.push({ num: "§", text: stripTex(m[1]), line: i + 1, sec: true });
    } else if (/\\begin\{ReviewerComment\}/.test(l)) {
      if (!g) newGroup("Comments", i + 1, "rev");
      n += 1;
      let body = "", j = i + 1;
      for (; j < lines.length && body.length < 220; j++) {
        if (/^\s*\}\s*$/.test(lines[j]) || /\\end\{ReviewerComment\}/.test(lines[j])) break;
        body += " " + lines[j];
      }
      let end = i, words = 0;
      for (let k = j; k < lines.length; k++) { if (/\\end\{ReviewerComment\}/.test(lines[k])) { end = k; break; } words += stripTex(lines[k]).split(" ").length; }
      const todo = words < 40 || /TODO|XXX|\\todo/.test(lines.slice(i, end).join("\n"));
      g.items.push({ num: String(n), text: stripTex(body) || "(comment)", line: i + 1, end: end + 1, todo, words });
    }
  }
  return groups.filter((x) => !/^(Packages|Manuscript information|Appearance)/.test(x.title));
}

function buildOutline() {
  if (!S.cur) return;
  S.outline = parseOutline(S.docs[S.cur].doc.getValue(), S.cur);
  renderOutline();
}
const buildOutlineSoon = debounce(buildOutline, 600);

function renderOutline() {
  const q = $("#outlineFilter").value.trim().toLowerCase();
  const box = $("#outline");
  const top = box.scrollTop;
  box.innerHTML = "";
  if (!S.outline.length) { box.innerHTML = `<p class="muted" style="padding:10px">No sections found in this file.</p>`; return; }
  const curLine = cm.getCursor().line + 1;
  for (const g of S.outline) {
    const items = g.items.filter((it) => !q || it.text.toLowerCase().includes(q) || g.title.toLowerCase().includes(q));
    if (q && !items.length) continue;
    const wrap = document.createElement("div");
    wrap.className = "og";
    const title = document.createElement("button");
    title.className = "og-title";
    const todo = g.items.filter((x) => x.todo).length;
    title.innerHTML = `<span>${esc(g.title)}</span>${g.items.length ? `<span class="count" title="${todo} need work">${g.items.length - todo}/${g.items.length}</span>` : ""}`;
    if (!g.items.some((x) => x.end !== undefined)) title.querySelector(".count")?.remove();
    title.onclick = () => jumpTo(g.line, { sync: true });
    wrap.append(title);
    for (const it of items) {
      const row = document.createElement("div");
      row.className = "oi" + (it.sec ? " sec" : "") + (curLine >= it.line && curLine <= (it.end || it.line) ? " active" : "");
      row.title = it.text;
      const state = it.end !== undefined ? `<span class="state ${it.todo ? "todo" : "done"}"></span>` : "";
      const meta = it.end !== undefined ? `<span class="meta">${state}L${it.line} · ${it.words} words</span>` : `<span class="meta">L${it.line}</span>`;
      row.innerHTML = `<span class="num">${esc(it.num)}</span><span><span class="txt">${esc(it.text)}</span>${meta}</span>
        <button class="ask" title="Ask Claude about this">✦</button>`;
      row.onclick = (e) => {
        if (e.target.closest(".ask")) return askAbout(g, it);
        jumpTo(it.line, { sync: true });
      };
      wrap.append(row);
    }
    box.append(wrap);
  }
  box.scrollTop = top;
}
$("#outlineFilter").addEventListener("input", renderOutline);
cm.on("cursorActivity", debounce(() => {
  localStorage["line-" + S.cur] = cm.getCursor().line;
  renderOutline(); updateCtx();
}, 250));

/* ------------------------------------------------------------ PDF preview */
const pagesEl = $("#pages"), previewEl = $("#preview");
let renderGen = 0, showGen = 0, io = null;

async function showPdf(st, { keepScroll = false } = {}) {
  const gen = ++showGen;
  $("#mdview").hidden = true; pagesEl.hidden = false;
  const info = await api(`/api/pdfinfo?stem=${encodeURIComponent(st)}`);
  if (gen !== showGen) return;  // another file was opened meanwhile
  S.builtAt = info.built ? info.mtime : 0;
  $("#pdfLabel").textContent = info.exists ? `${st}.pdf${info.built ? "" : " · original"}` : "Preview";
  if (!info.exists) {
    S.pdf?.destroy(); S.pdf = null; S.pdfStem = st; S.pdfKey = null; renderGen++;
    updatePageInfo();
    pagesEl.innerHTML = `<div class="empty-state"><b>No PDF yet</b>${S.engine ? "Press Recompile (Ctrl+S) to build it." : "No TeX engine found on the server."}</div>`;
    return;
  }
  const key = st + "@" + info.mtime;
  if (S.pdfKey === key) { updatePageInfo(); return; }
  const pdf = await pdfjsLib.getDocument(`/pdf/${encodeURIComponent(st)}.pdf?t=${info.mtime}`).promise;
  if (gen !== showGen) { pdf.destroy(); return; }
  const same = S.pdfStem === st, top = previewEl.scrollTop, old = S.pdf;
  S.pdf = pdf; S.pdfKey = key; S.pdfStem = st; S.synctex = info.synctex; S.textCache = null;
  await layoutPages(same);
  old?.destroy();
  previewEl.scrollTop = same && keepScroll ? top : 0;
}

async function layoutPages(keepCanvas = false) {
  if (!S.pdf) return;
  const gen = ++renderGen;
  const first = await S.pdf.getPage(1);
  if (gen !== renderGen) return;
  const vp1 = first.getViewport({ scale: 1 });
  const fit = (previewEl.clientWidth - 40) / vp1.width;
  S.scale = fit * S.zoom;
  $("#zoomVal").textContent = Math.round(S.zoom * 100) + "%";
  const frag = document.createDocumentFragment();
  io?.disconnect();
  io = new IntersectionObserver((ents) => ents.forEach((e) => e.isIntersecting && renderPage(e.target, gen)), { root: previewEl, rootMargin: "600px 0px" });
  for (let i = 1; i <= S.pdf.numPages; i++) {
    const d = document.createElement("div");
    d.className = "page"; d.dataset.page = i;
    d.style.width = vp1.width * S.scale + "px"; d.style.height = vp1.height * S.scale + "px";
    d.innerHTML = `<span class="pno">${i}</span>`;
    const old = keepCanvas && pagesEl.children[i - 1]?.querySelector?.("canvas");
    if (old) d.prepend(old);  // show the old page until the new one is drawn: no white flash
    d.addEventListener("dblclick", inverseSync);
    frag.append(d);
    io.observe(d);
  }
  pagesEl.replaceChildren(frag);
  updatePageInfo();
}

async function renderPage(el, gen) {
  if (el.dataset.rendered == gen) return;
  el.dataset.rendered = gen;
  const page = await S.pdf.getPage(+el.dataset.page);
  if (gen !== renderGen) return;
  const vp = page.getViewport({ scale: S.scale * (window.devicePixelRatio || 1) });
  const c = document.createElement("canvas");
  c.width = vp.width; c.height = vp.height;
  try { await page.render({ canvasContext: c.getContext("2d"), viewport: vp }).promise; }
  catch (e) { if (gen !== renderGen) return; throw e; }  // document was replaced while drawing
  if (gen !== renderGen) return;
  el.querySelector("canvas")?.remove();
  el.prepend(c);
}

function updatePageInfo() {
  if (!S.pdf) return ($("#pageInfo").textContent = "");
  const mid = previewEl.scrollTop + previewEl.clientHeight / 3;
  let p = 1;
  for (const el of pagesEl.children) { if (el.offsetTop <= mid) p = +el.dataset.page; }
  $("#pageInfo").textContent = `${p} / ${S.pdf.numPages}`;
}
previewEl.addEventListener("scroll", debounce(updatePageInfo, 80));
const setZoom = (z) => { S.zoom = Math.min(3, Math.max(0.4, z)); localStorage.zoom = S.zoom; layoutPagesKeep(); };
async function layoutPagesKeep() {
  const r = previewEl.scrollHeight ? previewEl.scrollTop / previewEl.scrollHeight : 0;
  await layoutPages(true); previewEl.scrollTop = r * previewEl.scrollHeight;
}
$("#zoomIn").onclick = () => setZoom(S.zoom + 0.1);
$("#zoomOut").onclick = () => setZoom(S.zoom - 0.1);
new ResizeObserver(debounce(() => S.pdf && !pagesEl.hidden && layoutPagesKeep(), 200)).observe(previewEl);

function markPdf(page, yPt) {
  const el = pagesEl.querySelector(`.page[data-page="${page}"]`);
  if (!el) return;
  const y = yPt * S.scale;
  previewEl.scrollTo({ top: el.offsetTop + y - previewEl.clientHeight * 0.3, behavior: "smooth" });
  const m = document.createElement("div");
  m.className = "sync-mark";
  m.style.top = Math.max(0, y - 16) + "px";
  el.append(m);
  setTimeout(() => m.remove(), 2300);
}

async function forwardSync(line) {
  if (!S.pdf || ext(S.cur) !== "tex") return;
  line = line || cm.getCursor().line + 1;
  if (S.synctex) {
    const r = await api(`/api/sync/forward?stem=${S.pdfStem}&file=${encodeURIComponent(S.cur)}&line=${line}`);
    if (r.page) return markPdf(r.page, r.y);
  }
  textSync(line);  // fallback for PDFs built elsewhere (no .synctex)
}

/* Fallback: find source words in the PDF text layer. */
async function textSync(line) {
  if (!S.textCache) {
    S.textCache = [];
    for (let i = 1; i <= S.pdf.numPages; i++) {
      const tc = await (await S.pdf.getPage(i)).getTextContent();
      const items = tc.items.map((t) => ({ s: t.str, y: t.transform[5] }));
      const vh = (await S.pdf.getPage(i)).getViewport({ scale: 1 }).height;
      S.textCache.push({ items, vh, flat: items.map((t) => t.s).join(" ").replace(/\s+/g, " ").toLowerCase() });
    }
  }
  const doc = S.docs[S.cur].doc;
  for (let l = line - 1; l < Math.min(doc.lineCount(), line + 12); l++) {
    const words = stripTex(doc.getLine(l)).toLowerCase().split(" ").filter((w) => w.length > 2 && /^[a-z0-9\-]+$/.test(w));
    for (let k = 0; k + 4 <= words.length; k++) {
      const probe = words.slice(k, k + 4).join(" ");
      const p = S.textCache.findIndex((pg) => pg.flat.includes(probe));
      if (p >= 0) {
        const it = S.textCache[p].items.find((t) => t.s.toLowerCase().includes(words[k]));
        return markPdf(p + 1, it ? S.textCache[p].vh - it.y - 8 : 0);
      }
    }
  }
  toast("Couldn't locate this line in the PDF — recompile to enable SyncTeX.");
}

async function inverseSync(e) {
  const el = e.currentTarget, rect = el.getBoundingClientRect();
  if (!S.synctex) return toast("Double-click → source needs SyncTeX: recompile first.");
  const x = (e.clientX - rect.left) / S.scale, y = (e.clientY - rect.top) / S.scale;
  const r = await api(`/api/sync/inverse?stem=${S.pdfStem}&page=${el.dataset.page}&x=${x}&y=${y}`);
  if (!r.line) return;
  if (r.file && r.file !== S.cur && S.files.includes(r.file)) await openFile(r.file);
  jumpTo(r.line);
  cm.focus();
}

/* Markdown preview for review.md */
function showMarkdown() {
  pagesEl.hidden = true;
  const v = $("#mdview");
  v.hidden = false;
  $("#pdfLabel").textContent = S.cur + " · preview";
  $("#pageInfo").textContent = "";
  v.innerHTML = DOMPurify.sanitize(marked.parse(S.docs[S.cur].doc.getValue(), { breaks: true }));
}
const mdSoon = debounce(showMarkdown, 300);

/* ------------------------------------------------------------ compile */
const compileTarget = () => (ext(S.cur) === "tex" ? S.cur : S.texTarget);
function autoCompile(name) { if (S.auto && S.engine && ext(name) === "tex" && name === S.cur) compile(); }

/* One compile at a time; requests made meanwhile collapse into a single follow-up. */
function compile() {
  if (S.compiling) { S.compileAgain = true; return S.compiling; }
  S.compiling = (async () => {
    let ok;
    do { S.compileAgain = false; ok = await compileOnce(); } while (S.compileAgain);
    return ok;
  })().finally(() => { S.compiling = null; });
  return S.compiling;
}
async function compileOnce() {
  if (!S.engine) { await saveAll(); toast("No TeX engine on the server — install tectonic or latexmk, then restart."); return false; }
  const target = compileTarget(), btn = $("#btnCompile");
  btn.disabled = true;
  try {
    if (!(await saveAll())) { toast("Not compiled: some edits could not be saved."); return false; }
    status(`Compiling ${target}…`, "busy");
    const t0 = performance.now(), mtime = S.docs[target]?.mtime;
    const r = await api("/api/compile", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ file: target }) });
    if (r.error) throw new Error(r.error);
    $("#logText").textContent = r.log || "";
    const named = (list) => (list || []).map((e) => ({ ...e, file: e.file || target }));
    S.errors = named(r.errors); S.warnings = named(r.warnings);
    applyErrorMarks();
    renderErrList();
    const secs = ((performance.now() - t0) / 1000).toFixed(1), n = S.errors.length, w = S.warnings.length;
    if (r.ok) S.builtFrom[target] = mtime;
    if (r.ok) status(`Compiled · ${secs}s` + (w ? ` · ${w} warning${w > 1 ? "s" : ""}` : ""), w ? "ok warn" : "ok");
    else status(n ? `${n} error${n > 1 ? "s" : ""}` : "Compile failed", "err");
    if (r.ok && S.cur === target || S.pdfStem === stem(target) && ext(S.cur) !== "md") await showPdf(stem(target), { keepScroll: true });
    return r.ok;
  } catch (e) {
    status("Compile failed · server unreachable?", "err"); toast(String(e));
    return false;
  } finally { btn.disabled = false; }
}

/* ------------------------------------------------------------ downloads */
async function download(kind) {
  const target = compileTarget(), btn = $(kind === "pdf" ? "#btnPdf" : "#btnZip");
  btn.disabled = true;
  try {
    if (!(await saveAll())) { toast("Not downloaded: some edits could not be saved."); return; }
    const fresh = S.builtFrom[target] !== undefined && S.builtFrom[target] === S.docs[target]?.mtime;
    const ok = fresh || (S.engine ? await compile() : false);
    if (kind === "pdf" && !ok) { toast("Not downloaded: fix the compile errors first."); return; }
    const res = await fetch(kind === "pdf" ? `/pdf/${encodeURIComponent(stem(target))}.pdf` : `/api/zip?file=${encodeURIComponent(target)}`);
    if (!res.ok) throw new Error((await res.json()).error);
    const missing = JSON.parse(res.headers.get("X-Missing") || "[]");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(await res.blob());
    a.download = `${stem(target)}.${kind}`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 60000);
    if (missing.length) toast(`Zip is missing files the document asks for: ${missing.join(", ")}`, 8000);
    else if (!ok) toast("Source zip saved without a PDF: the document does not compile.", 6000);
    else toast(`${a.download} downloaded`);
  } catch (e) { toast(`Download failed: ${e.message || e}`, 6000); }
  finally { btn.disabled = false; }
}
$("#btnPdf").onclick = () => download("pdf");
$("#btnZip").onclick = () => download("zip");
$("#autoCompile").checked = S.auto;
$("#autoCompile").onchange = (e) => { S.auto = e.target.checked; localStorage.auto = S.auto ? "1" : "0"; if (S.auto) autoCompile(S.cur); };

function applyErrorMarks() {
  cm.clearGutter("err");
  for (let i = 0; i < cm.lineCount(); i++) cm.removeLineClass(i, "background", "err-line");
  for (const e of S.errors.filter((x) => x.file === S.cur && x.line > 0)) {
    const m = document.createElement("span");
    m.className = "err-gutter"; m.textContent = "●"; m.title = e.msg;
    cm.setGutterMarker(e.line - 1, "err", m);
    cm.addLineClass(e.line - 1, "background", "err-line");
  }
}
function renderErrList() {
  const box = $("#errList");
  box.innerHTML = "";
  for (const e of [...S.errors, ...S.warnings]) {
    const b = document.createElement("button");
    if (S.warnings.includes(e)) b.className = "warn";
    b.textContent = e.line ? `${e.file}:${e.line} ${e.msg.slice(0, 60)}` : e.msg.slice(0, 80);
    b.onclick = async () => { if (e.file !== S.cur && S.files.includes(e.file)) await openFile(e.file); if (e.line) jumpTo(e.line); };
    box.append(b);
  }
}
$("#btnCompile").onclick = compile;
function showLog(show) {
  $("#logPanel").hidden = !show;
  $("#logText").scrollTop = $("#logText").scrollHeight;  // the engine's own message comes last
}
$("#btnLog").onclick = () => showLog($("#logPanel").hidden);
$("#logClose").onclick = () => showLog(false);
$("#status").onclick = () => { if ($("#status").matches(".err, .warn")) showLog(true); };
$("#btnFwd").onclick = () => forwardSync();

/* ------------------------------------------------------------ Assistants */
function switchPane(name) {
  document.querySelectorAll(".seg button").forEach((b) => {
    b.classList.toggle("active", b.dataset.pane === name);
    b.setAttribute("aria-selected", String(b.dataset.pane === name));
  });
  document.querySelectorAll(".pane").forEach((p) => p.classList.toggle("active", p.id === "pane-" + name));
  if (name === "codex" || name === "claude") {
    S.assistant = name;
    const label = name === "codex" ? "Codex" : "Claude";
    $("#btnAsk").textContent = "✦ Ask " + label;
    $("#btnAsk").title = `Ask ${label} about selection (Ctrl/⌘+L)`;
    updateCtx();
  }
}
document.querySelectorAll(".seg button").forEach((b) => (b.onclick = () => switchPane(b.dataset.pane)));

function createAssistant(provider) {
  const label = provider === "codex" ? "Codex" : "Claude";
  const pane = document.querySelector("#pane-" + provider);
  const $ = (selector) => pane.querySelector(provider === "codex" && selector.startsWith("#") ? "#codex-" + selector.slice(1) : selector);
  const C = { session: null, busy: false, abort: null, pendingSel: null, defaults: {}, requestId: null, stopping: false, loading: false };
  const modelInput = $("#model"), effortInput = $("#effort"), customModelInput = $("#customModel");
  function modelValue() {
    return modelInput.value === "__custom__" ? customModelInput.value.trim() : modelInput.value;
  }
  function selectModel(model) {
    model = model || "";
    if (![...modelInput.options].some((option) => option.value === model)) {
      const option = document.createElement("option");
      option.value = model; option.textContent = model;
      modelInput.insertBefore(option, modelInput.querySelector('[value="__custom__"]'));
    }
    modelInput.value = model;
    customModelInput.hidden = true;
  }
  function settingsDisabled(disabled) {
    modelInput.disabled = customModelInput.disabled = effortInput.disabled = disabled;
  }
  const storageKey = `studio-${provider}-settings`;
  const sessionSelect = $("#sessionSelect");
  function sessionControls(disabled) {
    for (const id of ["#sessionSelect", "#btnLoadSession", "#btnRefreshSessions", "#btnNewChat"]) $(id).disabled = disabled;
  }
  function showSession() {
    $("#sessionInfo").textContent = C.session ? `세션 ${C.session}` : "새 대화";
  }
  async function refreshSessions() {
    try {
      const response = await fetch(`/api/sessions?provider=${provider}`);
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "세션 목록 조회 실패");
      const selected = C.session || sessionSelect.value;
      sessionSelect.replaceChildren();
      const empty = document.createElement("option");
      empty.value = ""; empty.textContent = "세션 선택…";
      sessionSelect.append(empty);
      for (const session of result.sessions) {
        const option = document.createElement("option");
        option.value = session.id;
        const date = new Date(session.updated * 1000).toLocaleString();
        option.textContent = `${date} · ${session.title}`;
        option.title = `${session.title} · ${session.id} · ${session.cwd}`;
        sessionSelect.append(option);
      }
      sessionSelect.value = selected || "";
    } catch (e) { toast(String(e)); }
  }
  async function loadSelectedSession() {
    const id = sessionSelect.value;
    if (!id || C.busy || C.stopping || C.loading) return;
    C.loading = true;
    sessionControls(true);
    settingsDisabled(true);
    try {
      const response = await fetch(`/api/session?provider=${provider}&id=${encodeURIComponent(id)}`);
      const session = await response.json();
      if (!response.ok) throw new Error(session.error || "세션 불러오기 실패");
      C.session = session.id;
      C.pendingSel = null; updateCtx();
      $("#chat").innerHTML = "";
      if (session.truncated) addMsg("history-note", "최근 메시지 200개 표시. 이전 문맥은 CLI 세션에 유지됩니다.");
      for (const message of session.messages) {
        addMsg(message.role === "user" ? "user" : "bot", message.role === "user"
          ? esc(message.text) : DOMPurify.sanitize(marked.parse(message.text)));
      }
      selectModel(session.model);
      effortInput.value = (C.defaults.efforts || []).includes(session.effort) ? session.effort : "";
      updateHeader(); showSession();
      toast("세션 불러옴. 다음 요청은 이 세션에서 이어집니다.");
    } catch (e) { toast(String(e)); }
    finally {
      C.loading = false;
      sessionControls(false);
      settingsDisabled(false);
    }
  }
  $("#btnRefreshSessions").onclick = refreshSessions;
  $("#btnLoadSession").onclick = loadSelectedSession;

  function updateHeader(actualModel) {
    const model = actualModel || modelValue() || C.defaults.model || "CLI default";
    const effort = effortInput.value || C.defaults.effort || "default effort";
    $("#chatModel").textContent = `${model} · ${effort}`;
  }
  function newChat() {
    C.session = null;
    sessionSelect.value = ""; showSession();
    $("#chat").innerHTML = "";
    updateHeader();
  }
  function configure(defaults) {
    C.defaults = defaults;
    modelInput.replaceChildren();
    const defaultOption = document.createElement("option");
    defaultOption.value = "";
    defaultOption.textContent = defaults.model ? `CLI default (${defaults.model})` : "CLI default";
    modelInput.append(defaultOption);
    for (const model of new Set(defaults.models || [])) {
      const option = document.createElement("option");
      option.value = model; option.textContent = model;
      modelInput.append(option);
    }
    const customOption = document.createElement("option");
    customOption.value = "__custom__"; customOption.textContent = "직접 입력…";
    modelInput.append(customOption);
    effortInput.options[0].textContent = defaults.effort ? `CLI default (${defaults.effort})` : "CLI default";
    for (const effort of defaults.efforts || []) {
      const option = document.createElement("option");
      option.value = effort; option.textContent = effort;
      effortInput.append(option);
    }
    try {
      const saved = JSON.parse(localStorage.getItem(storageKey) || "{}");
      selectModel(typeof saved.model === "string" ? saved.model : "");
      effortInput.value = (defaults.efforts || []).includes(saved.effort) ? saved.effort : "";
    } catch { /* Use CLI defaults when browser storage is unavailable. */ }
    settingsDisabled(false);
    updateHeader();
    refreshSessions();
  }
  function settingsChanged() {
    customModelInput.value = customModelInput.value.trim();
    if (modelInput.value === "__custom__" && !modelValue()) return;
    try { localStorage.setItem(storageKey, JSON.stringify({model: modelValue(), effort: effortInput.value})); } catch {}
    newChat();
  }
  modelInput.addEventListener("change", () => {
    customModelInput.hidden = modelInput.value !== "__custom__";
    if (!customModelInput.hidden) customModelInput.focus();
    settingsChanged();
  });
  customModelInput.addEventListener("change", settingsChanged);
  effortInput.addEventListener("change", settingsChanged);
  function captureSelection() {
    if (!cm.somethingSelected()) return null;
    const a = cm.getCursor("from"), b = cm.getCursor("to");
    return { file: S.cur, text: cm.getSelection(), from: a.line + 1, to: b.line + 1 };
  }
  function updateCtx() {
    const chip = $("#ctxChip");
    if (!S.cur) return;
    const sel = C.pendingSel;
    chip.innerHTML = `<span>${esc(S.cur)} · L${cm.getCursor().line + 1}</span>` +
      (sel ? `<span class="sel">selection ${esc(sel.file)} L${sel.from}–${sel.to} <a href="#" data-clear-selection title="Remove">×</a></span>` : "");
    $("[data-clear-selection]")?.addEventListener("click", (e) => { e.preventDefault(); C.pendingSel = null; updateCtx(); });
  }
  function ask() {
    C.pendingSel = captureSelection() || C.pendingSel;
    switchPane(provider); updateCtx(); $("#prompt").focus();
  }
  function askAbout(g, it) {
    const where = `${g.title}${it.end !== undefined ? `, Comment ${it.num}` : ` — ${it.text}`} (${S.cur} L${it.line}${it.end ? `–${it.end}` : ""})`;
    switchPane(provider);
    const p = $("#prompt");
    p.value = `[${where}] `;
    p.focus(); p.setSelectionRange(p.value.length, p.value.length);
    jumpTo(it.line, { sync: true });
  }
  pane.querySelectorAll(".quick button").forEach((b) => (b.onclick = () => {
    const p = $("#prompt");
    p.value = (p.value ? p.value.trimEnd() + "\n" : "") + b.dataset.q;
    p.focus();
  }));
  $("#prompt").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); }
  });
  $("#prompt").addEventListener("input", (e) => { e.target.style.height = "auto"; e.target.style.height = Math.min(180, e.target.scrollHeight) + "px"; });
  async function stop() {
    if (!C.abort || C.stopping) return;
    const controller = C.abort, requestId = C.requestId;
    C.stopping = true;
    $("#btnSend").disabled = true;
    status(`${label} stopping…`, "busy");
    try {
      const response = await fetch("/api/assistant/stop", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ request_id: requestId }),
      });
      const result = await response.json();
      if (!response.ok || !result.stopped) throw new Error("CLI 종료 중입니다. 잠시 후 Stop을 다시 눌러 주세요.");
      controller.abort();
    } catch (e) {
      toast(String(e));
    } finally {
      C.stopping = false;
      $("#btnSend").disabled = false;
    }
  }
  $("#btnSend").onclick = () => (C.busy ? stop() : send());
  $("#btnNewChat").onclick = () => {
    if (C.busy || C.stopping || C.loading) return;
    newChat();
  };

  function addMsg(cls, html) {
    const chat = $("#chat");
    chat.querySelector(".chat-empty")?.remove();
    const d = document.createElement("div");
    d.className = "msg " + cls;
    d.innerHTML = html;
    chat.append(d);
    chat.scrollTop = chat.scrollHeight;
    return d;
  }

  async function send() {
    const prompt = $("#prompt").value.trim();
    if (!prompt || C.busy || C.stopping || C.loading) return;
    if (S.busy) { toast("Another assistant is working. Wait or stop it first."); return; }
    if (modelInput.value === "__custom__" && !modelValue()) { toast("모델 ID를 입력해 주세요."); customModelInput.focus(); return; }
    C.busy = S.busy = true;
    sessionControls(true);
    settingsDisabled(true);
    const model = modelValue(), effort = effortInput.value;
    if (!(await saveAll())) {
      C.busy = S.busy = false;
      sessionControls(false);
      settingsDisabled(false);
      toast(`Not sent: save your edits first, so ${label} sees them.`); return;
    }
    const sel = C.pendingSel;
    addMsg("user", (sel ? `<span class="quote">${esc(sel.file)} L${sel.from}–${sel.to}: ${esc(sel.text.slice(0, 300))}</span>` : "") + esc(prompt));
    $("#prompt").value = ""; $("#prompt").style.height = "auto";
    C.pendingSel = null; updateCtx();

    const bot = addMsg("bot streaming", "<p></p>");
    const tools = document.createElement("div");
    const body = document.createElement("div");
    bot.replaceChildren(tools, body);
    let text = "", edited = new Set(), raf = 0;
    const paint = () => { raf = 0; body.innerHTML = DOMPurify.sanitize(marked.parse(text || "…")); $("#chat").scrollTop = $("#chat").scrollHeight; };

    C.busy = true; C.abort = new AbortController();
    C.requestId = globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}`;
    $("#btnSend").classList.add("stop"); $("#btnSend").title = "Stop";
    $("#btnSend").innerHTML = `<svg viewBox="0 0 24 24" width="14" height="14"><rect x="6" y="6" width="12" height="12" rx="2" fill="currentColor"/></svg>`;
    status(`${label} working…`, "busy");
    try {
      const res = await fetch(`/api/${provider}`, {
        method: "POST", signal: C.abort.signal, headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          prompt, model, effort, request_id: C.requestId, session_id: C.session, file: S.cur, line: cm.getCursor().line + 1,
          selection: sel?.text, selFrom: sel?.from, selTo: sel?.to,
        }),
      });
      if (!res.ok) {
        const error = await res.json();
        if (!$("#prompt").value) $("#prompt").value = prompt;
        C.pendingSel = sel; updateCtx();
        throw new Error(error.error || `${label}: HTTP ${res.status}`);
      }
      const reader = res.body.getReader(), dec = new TextDecoder();
      let buf = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        let i;
        while ((i = buf.indexOf("\n")) >= 0) {
          const line = buf.slice(0, i); buf = buf.slice(i + 1);
          if (!line.trim()) continue;
          const ev = JSON.parse(line);
          if (ev.t === "session") { C.session = ev.v; showSession(); updateHeader(ev.model === label ? null : ev.model); }
          else if (ev.t === "turn") { if (text && !text.endsWith("\n\n")) text += "\n\n"; }
          else if (ev.t === "text") { text += ev.v; raf ||= requestAnimationFrame(paint); }
          else if (ev.t === "tool") {
            const isEdit = /Edit|Write/.test(ev.name);
            if (isEdit && ev.target) edited.add(ev.target);
            const c = document.createElement("span");
            c.className = "tool" + (isEdit ? " edit" : "");
            c.textContent = `${{ Edit: "✎", Write: "✎", Read: "◉", Grep: "⌕", Glob: "⌕" }[ev.name] || "•"} ${ev.name} ${ev.target || ""}`;
            tools.append(c);
          } else if (ev.t === "done") {
            if (ev.session) C.session = ev.session;
            if (ev.error) text += `\n\n**Error:** ${ev.error}`;
            const foot = document.createElement("div");
            foot.className = "msg-foot";
            foot.textContent = [ev.ms && `${(ev.ms / 1000).toFixed(1)}s`, ev.cost && `$${ev.cost.toFixed(3)}`].filter(Boolean).join(" · ");
            bot.append(foot);
          } else if (ev.t === "error") addMsg("error", esc(ev.v));
        }
      }
    } catch (e) {
      if (e.name !== "AbortError") addMsg("error", esc(String(e)));
      else text += "\n\n_(stopped)_";
    } finally {
      if (C.stopping && !text.endsWith("_(stopped)_")) text += "\n\n_(stopped)_";
      if (raf) cancelAnimationFrame(raf);
      paint();
      bot.classList.remove("streaming");
      C.busy = S.busy = false;
      C.abort = null; C.requestId = null;
      sessionControls(false); showSession();
      refreshSessions();
      settingsDisabled(false);
      $("#btnSend").classList.remove("stop"); $("#btnSend").title = "Send (Enter)";
      $("#btnSend").innerHTML = `<svg viewBox="0 0 24 24" width="16" height="16"><path d="M3 11l18-8-8 18-2-8z" fill="currentColor"/></svg>`;
      status("Ready", "ok");
    }
    const changed = await checkDisk();
    if (changed.length) {
      toast(`${label} updated ${changed.join(", ")}`);
      if (changed.some((f) => ext(f) === "tex") && S.engine) compile();
    } else if (edited.size) toast(`Edited ${[...edited].join(", ")} (not open here)`);
  }


  return { ask, askAbout, updateCtx, configure };
}
const assistants = { codex: createAssistant("codex"), claude: createAssistant("claude") };
function updateCtx() { Object.values(assistants).forEach((a) => a.updateCtx()); }
function askAssistant() { assistants[S.assistant].ask(); }
function askAbout(g, it) { assistants[S.assistant].askAbout(g, it); }
$("#btnAsk").onclick = askAssistant;

/* ------------------------------------------------------------ resizable panes */
const layout = $("#layout");
document.querySelectorAll(".gutter").forEach((g) => g.addEventListener("pointerdown", (e) => {
  const which = g.dataset.resize, col = g.previousElementSibling;
  const startX = e.clientX, startW = col.getBoundingClientRect().width;
  g.classList.add("drag"); document.body.classList.add("resizing");
  g.setPointerCapture(e.pointerId);
  const move = (ev) => {
    const w = Math.max(which === "sidebar" ? 220 : 320, Math.min(window.innerWidth * 0.6, startW + ev.clientX - startX));
    layout.style.setProperty(which === "sidebar" ? "--w-sidebar" : "--w-editor", w + "px");
    cm.refresh();
  };
  const up = () => {
    g.classList.remove("drag"); document.body.classList.remove("resizing");
    g.removeEventListener("pointermove", move); g.removeEventListener("pointerup", up);
    localStorage["w-" + which] = col.getBoundingClientRect().width;
  };
  g.addEventListener("pointermove", move); g.addEventListener("pointerup", up);
}));
["sidebar", "editor"].forEach((w) => localStorage["w-" + w] && layout.style.setProperty("--w-" + w, localStorage["w-" + w] + "px"));

/* global shortcuts (outside the editor too) */
document.addEventListener("keydown", (e) => {
  if (e.defaultPrevented) return;  // CodeMirror already handled it
  const mod = e.ctrlKey || e.metaKey;
  if (mod && e.key === "s") { e.preventDefault(); compile(); }
  if (mod && e.key === "l") { e.preventDefault(); askAssistant(); }
  if (mod && e.key === "j") { e.preventDefault(); forwardSync(); }
});
window.addEventListener("beforeunload", (e) => { if (Object.values(S.docs).some((d) => d.dirty)) { saveAll(); e.preventDefault(); } });

/* ------------------------------------------------------------ boot */
(async function boot() {
  const [r, settings] = await Promise.all([api("/api/files"), api("/api/assistants")]);
  Object.entries(assistants).forEach(([provider, assistant]) => assistant.configure(settings[provider]));
  S.engine = r.engine;
  S.files = r.files.sort((a, b) => (PREFERRED.indexOf(a) + 1 || 99) - (PREFERRED.indexOf(b) + 1 || 99) || a.localeCompare(b));
  const tabs = $("#tabs");
  for (const f of S.files) {
    const b = document.createElement("button");
    b.className = "tab"; b.dataset.f = f;
    const label = { "rebutal.tex": "Response letter", "main_paper.tex": "Manuscript", "suppl.tex": "Supporting Info", "review.md": "Reviews & notes" }[f];
    b.innerHTML = `${esc(label || f)} <span class="ext">${esc(label ? f : ext(f))}</span>`;
    b.title = f;
    b.onclick = () => openFile(f);
    tabs.append(b);
  }
  await openFile(S.files.includes(localStorage.lastFile) ? localStorage.lastFile : S.files[0]);
  if (!S.compiling) status(S.engine ? `Ready · ${S.engine}` : "Preview only · no TeX", S.engine ? "ok" : "");
})().catch((e) => status(`Could not load: ${e.message || e}`, "err"));
