#!/usr/bin/env python3
"""Rebuttal Studio: Overleaf-style local editor (LaTeX left, PDF right, Codex/Claude sidebar).

Run:  python3 studio_v2/server.py [--port 8878]
Then open http://localhost:8878 (VS Code forwards the port automatically on remote hosts).
Stdlib only. Binds 127.0.0.1.
"""
import argparse
import gzip
import hashlib
import json
import mimetypes
import os
import queue
import signal
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import re
import shutil
import subprocess
import tempfile
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse, urlsplit

from sessions import list_sessions, load_session
from texdeps import make_zip, tex_deps

ROOT = Path(__file__).resolve().parent.parent  # revision_pdf/
STATIC = Path(__file__).resolve().parent / "static"
BUILD = ROOT / ".studio-v2-build"  # separate from v1, so both can run side by side
EDITABLE = {".tex", ".bib", ".md", ".txt", ".sty", ".cls"}
ALLOWED_HOSTS = {"localhost", "127.0.0.1", "::1"}
compile_lock = threading.Lock()
save_lock = threading.Lock()
# VS Code / launchers may omit user-installed CLI directories.
for directory in (Path.home() / ".local/bin", Path.home() / ".npm-global/bin"):
    os.environ["PATH"] += os.pathsep + str(directory)

SYSTEM_PROMPT = """You are embedded in "Rebuttal Studio", a split-pane LaTeX editor the author uses
to revise the SMART-NP manuscript. Working directory files:
- main_paper.tex (revised manuscript), suppl.tex (Supporting Information),
- rebutal.tex (point-by-point response letter; macros \\Reviewer, ReviewerComment, ManuscriptChange),
- review.md (raw reviewer comments and author notes).
Experiment outputs live in the parent project (../review_experiments, ../data, ../scripts); read them for numbers,
never invent numbers. When asked to change text, edit the files directly using the available editing tools,
keep the LaTeX compiling, and reuse the existing macros (\\add{...}, ManuscriptChange, ...).
Tone for the response letter: polite, concise, non-defensive, not lecturing. Reply in the user's language.
After editing, say in one or two lines what you changed and where."""


EFFORTS = {
    "codex": ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"),
    "claude": ("low", "medium", "high", "xhigh", "max"),
}


class AssistantRun:
    def __init__(self):
        self.cancelled = threading.Event()
        self.finished = threading.Event()


assistant_state_lock = threading.Lock()
active_runs = {}
cancelled_requests = deque(maxlen=128)


def stop_process(proc):
    """Stop this CLI's process group and reap it before releasing the run slot."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass
    # Tool children may outlive the CLI after TERM; never leave them editing files.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def assistant_settings():
    """Expose only model settings, never CLI credentials or other config values."""
    home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
    config, models = {}, []
    try:
        config = tomllib.loads((home / "config.toml").read_text())
    except (OSError, ValueError):
        pass
    try:
        cache = json.loads((home / "models_cache.json").read_text())
        models = [m["slug"] for m in cache.get("models", []) if m.get("visibility") == "list" and m.get("slug")]
    except (OSError, ValueError, TypeError):
        pass
    model = config.get("model")
    if model and model not in models:
        models.insert(0, model)
    return {
        "codex": {"model": model, "effort": config.get("model_reasoning_effort"),
                  "models": models, "efforts": EFFORTS["codex"]},
        "claude": {"model": None, "effort": None,
                   "models": ["sonnet", "opus", "haiku"], "efforts": EFFORTS["claude"]},
    }


def engine():
    """Return the TeX command to use, or None."""
    if os.environ.get("TEX_ENGINE"):
        return os.environ["TEX_ENGINE"]
    for cand in ("latexmk", "tectonic"):
        if shutil.which(cand):
            return cand
    return None


def safe_path(rel):
    p = (ROOT / rel).resolve()
    if ROOT not in p.parents and p != ROOT:
        raise PermissionError(rel)
    return p


def pdf_for(stem):
    stem = Path(stem).name
    for p in (BUILD / f"{stem}.pdf", ROOT / f"{stem}.pdf"):
        if p.exists():
            return p
    return None


def parse_errors(log):
    errs, seen = [], set()
    for m in re.finditer(r"^(?:error: )?(?:\./)?([\w.\-/]+\.tex):(\d+): (.+)$", log, re.M):
        key = (m.group(1), m.group(2))
        if key not in seen:
            seen.add(key)
            errs.append({"file": Path(m.group(1)).name, "line": int(m.group(2)), "msg": m.group(3).strip()})
    # classic TeX "! msg ... l.123"; only when no file:line form was found, since engines may print both
    for m in [] if errs else re.finditer(r"^! (.+?)$(?:.|\n)*?^l\.(\d+)", log, re.M):
        errs.append({"file": None, "line": int(m.group(2)), "msg": m.group(1).strip()})
    return errs[:50]


def parse_warnings(log, name):
    """Problems that still produce a PDF but are visible in it: ?? references and text past the margin."""
    log = re.sub(r"(?<=.{79})\n", "", log)  # TeX wraps its log at 79 columns
    out = {}
    for kind, key, line in re.findall(
            r"Warning: (Reference|Citation) [`']([^']+)'[^.]{0,60}?undefined\s+on\s+input\s+line\s+(\d+)", log):
        out[kind, key, line] = {"file": name, "line": int(line), "msg": f"Undefined {kind.lower()}: {key}"}
    for width, line in re.findall(r"Overfull \\hbox \(([\d.]+)pt too wide\)[^\n]*? at lines (\d+)", log):
        if float(width) >= 10:
            out["wide", line] = {"file": name, "line": int(line), "msg": f"Text runs {float(width):.0f}pt past the margin"}
    return list(out.values())[:50]


# ---------------------------------------------------------------- image cache
# xdvipdfmx recompresses every large PNG on every run, which took most of the compile time.
# Convert each PNG once (losslessly, with the same engine) and let graphicx include the resulting PDF.
IMAGE_TEX = r"""\documentclass{article}\usepackage{graphicx}\pagestyle{empty}
\newsavebox\B\sbox\B{\includegraphics{x.png}}
\usepackage[paperwidth=\wd\B,paperheight=\ht\B,margin=0pt]{geometry}\parindent0pt\topskip0pt
\begin{document}\noindent\usebox\B\end{document}"""
GRAPHICS_HOOK = r"""
\AtBeginDocument{\ifdefined\Ginclude@graphics
\let\studio@Ginclude\Ginclude@graphics
\def\Ginclude@graphics#1{\edef\studio@name{\detokenize\expandafter{\expanded{#1}}}%
\ifcsname studio@img@\studio@name\endcsname
\edef\studio@name{\csname studio@img@\studio@name\endcsname}\fi
\expandafter\studio@Ginclude\expandafter{\studio@name}}\fi}
"""


def convert_png(path, eng):
    """Return the cached PDF name for a PNG, creating it if needed; None keeps the original PNG."""
    st = path.stat()
    key = hashlib.sha1(f"{path}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()[:20]
    out = BUILD / "cache" / f"studio-{key}.pdf"
    if not out.exists():
        with tempfile.TemporaryDirectory() as d:
            os.symlink(path, Path(d) / "x.png")
            (Path(d) / "x.tex").write_text(IMAGE_TEX)
            try:
                r = subprocess.run([eng, "-X", "compile", "x.tex"], cwd=d, capture_output=True, timeout=120)
            except (OSError, subprocess.TimeoutExpired):
                return None
            if r.returncode:
                return None
            tmp = out.with_suffix(f".{uuid.uuid4().hex}.tmp")
            shutil.copy(Path(d) / "x.pdf", tmp)
            os.replace(tmp, out)
    return out.name


def prepare_images(name, eng):
    """Write a graphics.cfg that redirects this document's large PNGs to their cached PDFs."""
    cache = BUILD / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    original = cache / "graphics.cfg.orig"
    if not original.exists():
        r = subprocess.run([eng, "-X", "bundle", "cat", "graphics.cfg"], capture_output=True, text=True, timeout=120)
        if r.returncode or "\\endinput" not in r.stdout:
            return
        original.write_text(r.stdout)
    pngs = {ref: p for ref, p in tex_deps(ROOT, name)[0].items()
            if p.suffix.lower() == ".png" and p.stat().st_size > 50_000}
    paths = sorted(set(pngs.values()))
    with ThreadPoolExecutor(4) as pool:
        converted = dict(zip(paths, pool.map(lambda p: convert_png(p, eng), paths)))
    lines = [f"\\expandafter\\def\\csname studio@img@{ref}\\endcsname{{{converted[p]}}}"
             for ref, p in pngs.items() if converted[p] and not re.search(r"[%~^&$]", ref)]
    (cache / "graphics.cfg").write_text(
        original.read_text().rsplit("\\endinput", 1)[0] + GRAPHICS_HOOK + "\n".join(lines) + "\n\\endinput\n")


def compile_tex(name):
    eng = engine()
    if not eng:
        return {"ok": False, "log": "No TeX engine found. Install tectonic or latexmk (or set TEX_ENGINE).",
                "errors": [], "warnings": [], "noengine": True}
    with compile_lock:
        return run_engine(eng, name)


def run_engine(eng, name, retry=True):
    BUILD.mkdir(exist_ok=True)
    (BUILD / ".gitignore").write_text("*\n")
    exe, stem = Path(eng).name, Path(name).stem
    if exe == "tectonic":
        try:
            prepare_images(name, eng)
        except (OSError, subprocess.TimeoutExpired):
            (BUILD / "cache" / "graphics.cfg").unlink(missing_ok=True)  # slower, but still correct
        # Reading the previous .aux from BUILD usually saves a whole TeX pass.
        cmd = [eng, "-X", "compile", name, "--synctex", "--keep-logs", "--keep-intermediates", "--outdir", str(BUILD),
               "-Z", f"search-path={BUILD / 'cache'}", "-Z", f"search-path={BUILD}"]
    elif exe == "latexmk":
        cmd = [eng, "-pdf", "-synctex=1", "-interaction=nonstopmode", "-file-line-error", f"-outdir={BUILD}", name]
    else:
        cmd = eng.split() + [name]
    logf = BUILD / f"{stem}.log"
    logf.unlink(missing_ok=True)  # never show the previous run's errors
    try:
        r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, errors="replace", timeout=600)
    except subprocess.TimeoutExpired:
        return {"ok": False, "log": "Compile timed out (600 s).", "errors": [], "warnings": []}
    except OSError as e:
        return {"ok": False, "log": f"Could not start {eng}: {e}", "errors": [], "warnings": []}
    # graphicx probes for optional .bb files next to cached images; that noise hides real messages.
    tool = "\n".join(l for l in (r.stdout + "\n" + r.stderr).strip().splitlines()
                     if not re.search(r"studio-[0-9a-f]{20}\.(bb|xbb|pdf)", l))
    texlog = logf.read_text(errors="replace") if logf.exists() else ""
    if r.returncode and retry and re.search(rf"{re.escape(stem)}\.(aux|toc|lof|lot|out|bbl):\d+:", tool + texlog):
        for ext in ("aux", "toc", "lof", "lot", "out", "bbl"):  # stale helper files, not the author's mistake
            (BUILD / f"{stem}.{ext}").unlink(missing_ok=True)
        return run_engine(eng, name, retry=False)
    log = texlog[-20000:] + "\n\n==== engine output ====\n" + tool[-8000:]  # engine errors last = visible
    errs = parse_errors(tool + "\n" + texlog) if r.returncode else []
    if r.returncode and not errs:
        errs = [{"file": None, "line": 0, "msg": l} for l in tool.splitlines() if l.startswith("error")][:5]
        if "external tool biber" in tool and "No such file" in tool:
            errs = [{"file": None, "line": 0, "msg": "biber not installed (biblatex needs it): put biber 2.17 on PATH"}]
    return {"ok": r.returncode == 0, "log": log, "errors": errs, "warnings": parse_warnings(texlog, name)}


def source_zip(name):
    """Zip the document, everything it uses, and its PDF when that is up to date."""
    stem = Path(name).stem
    newest = max(p.stat().st_mtime for p in [ROOT / name, *tex_deps(ROOT, name)[0].values()])
    extra = [p for p in (BUILD / f"{stem}.bbl", BUILD / f"{stem}.pdf") if p.exists() and p.stat().st_mtime >= newest]
    return make_zip(ROOT, name, extra)


# ---------------------------------------------------------------- SyncTeX
_sync_cache = {}


def load_synctex(stem):
    f = BUILD / f"{stem}.synctex.gz"
    opener = gzip.open
    if not f.exists():
        f, opener = BUILD / f"{stem}.synctex", open
        if not f.exists():
            return None
    mt = f.stat().st_mtime
    if stem in _sync_cache and _sync_cache[stem][0] == mt:
        return _sync_cache[stem][1]
    inputs, recs, unit, xo, yo, page = {}, [], 1.0, 0.0, 0.0, 0
    rec_re = re.compile(r"^([\[(hvxkg$])(\d+),(\d+):(-?\d+),(-?\d+)(?::(-?\d+),(-?\d+),(-?\d+))?")
    with opener(f, "rt", errors="replace") as fh:
        for line in fh:
            if line.startswith("Input:"):
                _, tag, path = line.rstrip("\n").split(":", 2)
                inputs[int(tag)] = Path(path).name
            elif line.startswith("Unit:"):
                unit = float(line[5:])
            elif line.startswith("X Offset:"):
                xo = float(line[9:])
            elif line.startswith("Y Offset:"):
                yo = float(line[9:])
            elif line.startswith("{"):
                page = int(line[1:])
            else:
                m = rec_re.match(line)
                if m:
                    k = m.group(1)
                    sp = lambda v: (float(v) * unit) / 65536 * 72 / 72.27  # sp -> PDF bp
                    x, y = sp(int(m.group(4)) + xo), sp(int(m.group(5)) + yo)
                    w = sp(m.group(6)) if m.group(6) else 0.0
                    h = sp(m.group(7)) if m.group(7) else 0.0
                    recs.append((page, inputs.get(int(m.group(2)), ""), int(m.group(3)), x, y, w, h, k))
    data = (inputs, recs)
    _sync_cache[stem] = (mt, data)
    return data


def sync_forward(stem, file, line):
    data = load_synctex(stem)
    if not data:
        return None
    cands = [r for r in data[1] if r[1] == file and r[7] not in "[("]
    if not cands:
        return None
    best = min(cands, key=lambda r: (abs(r[2] - line) + (0.5 if r[2] < line else 0), r[0], r[4]))
    same = [r for r in cands if r[2] == best[2] and r[0] == best[0]]
    return {"page": best[0], "x": min(r[3] for r in same), "y": min(r[4] for r in same),
            "line": best[2]}


def sync_inverse(stem, page, x, y):
    data = load_synctex(stem)
    if not data:
        return None
    cands = [r for r in data[1] if r[0] == page and r[1] and r[7] not in "[("]
    if not cands:
        return None
    # distance to baseline point; boxes count as hit if (x,y) inside
    def dist(r):
        _, _, _, rx, ry, w, h, _ = r
        dx = 0 if rx <= x <= rx + max(w, 1) else min(abs(x - rx), abs(x - rx - w))
        dy = 0 if ry - max(h, 8) <= y <= ry + 2 else min(abs(y - ry), abs(y - ry + h))
        return dy * 3 + dx
    best = min(cands, key=dist)
    return {"file": best[1], "line": best[2]}


# ---------------------------------------------------------------- HTTP
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _allowed(self):
        """Only this page may call the API: any website can send requests to localhost, and these run an AI agent."""
        host, origin = self.headers.get("Host", ""), self.headers.get("Origin")
        try:
            ok = urlsplit("//" + host).hostname in ALLOWED_HOSTS and (origin is None or urlsplit(origin).netloc == host)
        except ValueError:
            ok = False
        if not ok:
            self.close_connection = True
            self._json({"error": "Request from another site refused."}, 403)
        return ok

    def _file(self, p, ctype=None):
        self._bytes(p.read_bytes(), ctype or mimetypes.guess_type(str(p))[0] or "application/octet-stream")

    def _bytes(self, b, ctype, headers=()):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        if not self._allowed():
            return
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path == "/":
                return self._file(STATIC / "index.html", "text/html; charset=utf-8")
            if u.path.startswith("/static/"):
                p = (STATIC / u.path[8:]).resolve()
                if STATIC not in p.parents:
                    raise PermissionError
                return self._file(p)
            if u.path in ("/api/sessions", "/api/session"):
                provider = q.get("provider", "codex")
                if u.path == "/api/sessions":
                    return self._json({"sessions": list_sessions(provider, ROOT.parent)})
                return self._json(load_session(provider, q["id"], ROOT.parent))
            if u.path == "/api/assistants":
                return self._json(assistant_settings())
            if u.path == "/api/files":
                files = sorted(p.name for p in ROOT.iterdir() if p.is_file() and p.suffix in EDITABLE)
                return self._json({"files": files, "engine": engine(), "root": str(ROOT)})
            if u.path == "/api/file":
                p = safe_path(q["path"])
                mtime = p.stat().st_mtime  # before reading: a write in between then shows up as a change
                return self._json({"text": p.read_text(encoding="utf-8"), "mtime": mtime})
            if u.path == "/api/mtime":
                return self._json({"mtime": safe_path(q["path"]).stat().st_mtime})
            if u.path == "/api/pdfinfo":
                p = pdf_for(q["stem"])
                return self._json({"exists": bool(p), "mtime": p.stat().st_mtime if p else 0,
                                   "built": bool(p and p.parent == BUILD),
                                   "synctex": bool(p and p.parent == BUILD and any(
                                       (BUILD / f"{p.stem}{x}").exists() for x in (".synctex.gz", ".synctex")))})
            if u.path == "/api/zip":
                p = safe_path(q["file"])
                if p.parent != ROOT or p.suffix != ".tex":
                    raise PermissionError(p.name)
                data, missing = source_zip(p.name)
                return self._bytes(data, "application/zip", [("X-Missing", json.dumps(missing))])
            if u.path.startswith("/pdf/"):
                p = pdf_for(Path(unquote(u.path[5:])).stem)
                if not p:
                    return self._json({"error": "no pdf"}, 404)
                return self._file(p, "application/pdf")
            if u.path.startswith("/asset/"):  # images referenced from review.md preview
                return self._file(safe_path(u.path[7:]))
            if u.path == "/api/sync/forward":
                return self._json(sync_forward(q["stem"], q["file"], int(q["line"])) or {})
            if u.path == "/api/sync/inverse":
                return self._json(sync_inverse(q["stem"], int(q["page"]), float(q["x"]), float(q["y"])) or {})
            self._json({"error": "not found"}, 404)
        except (OSError, KeyError, ValueError) as e:
            self._json({"error": repr(e)}, 400)

    def do_PUT(self):
        if not self._allowed():
            return
        u = urlparse(self.path)
        if u.path != "/api/file":
            return self._json({"error": "not found"}, 404)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            p = safe_path(q["path"])
            if p.suffix not in EDITABLE:
                raise PermissionError(p.name)
            body = self._body()
            with save_lock:
                if p.exists() and body.get("base") != p.stat().st_mtime and p.read_bytes() != body["text"].encode():
                    return self._json({"error": "changed on disk", "conflict": True, "mtime": p.stat().st_mtime}, 409)
                tmp = p.with_name(p.name + ".studio-tmp")
                tmp.write_text(body["text"], encoding="utf-8")
                if p.exists():
                    shutil.copymode(p, tmp)
                os.replace(tmp, p)  # atomic: never leave a half-written .tex
                self._json({"mtime": p.stat().st_mtime})
        except (OSError, KeyError, ValueError, AttributeError) as e:
            self._json({"error": repr(e)}, 400)

    def do_POST(self):
        if not self._allowed():
            return
        try:
            body = self._body()
            if not isinstance(body, dict):
                raise ValueError("JSON object expected")
        except ValueError as e:
            return self._json({"error": repr(e)}, 400)
        u = urlparse(self.path)
        if u.path == "/api/compile":
            name = Path(str(body.get("file"))).name
            if not name.endswith(".tex") or not (ROOT / name).is_file():
                return self._json({"ok": False, "log": "Only .tex files compile.", "errors": [], "warnings": []})
            return self._json(compile_tex(name))
        if u.path == "/api/assistant/stop":
            request_id = body.get("request_id")
            if not isinstance(request_id, str) or not request_id or len(request_id) > 100:
                return self._json({"error": "Invalid request ID."}, 400)
            with assistant_state_lock:
                cancelled_requests.append(request_id)
                run = active_runs.get(request_id)
                if run:
                    run.cancelled.set()
            stopped = run is None or run.finished.wait(timeout=8)
            return self._json({"stopped": stopped}, 200 if stopped else 409)
        if u.path in ("/api/claude", "/api/codex"):
            if not isinstance(body.get("prompt"), str):
                return self._json({"error": "Missing prompt."}, 400)
            return self._assistant(body, u.path.rsplit("/", 1)[1])
        self._json({"error": "not found"}, 404)

    def _assistant(self, body, provider):
        ctx = []
        if body.get("file"):
            ctx.append(f"The author is viewing {body['file']} (cursor at line {body.get('line', '?')}).")
        if body.get("selection"):
            ctx.append(f"Selected text (lines {body.get('selFrom')}-{body.get('selTo')}):\n<<<\n{body['selection']}\n>>>")
        prompt = ("\n".join(ctx) + "\n\n" if ctx else "") + body["prompt"]
        try:
            cmd, prompt = assistant_command(provider, body, prompt)
        except ValueError as e:
            return self._json({"error": str(e)}, 400)
        request_id = body.get("request_id") or str(uuid.uuid4())
        if not isinstance(request_id, str) or len(request_id) > 100:
            return self._json({"error": "Invalid request ID."}, 400)
        run = AssistantRun()
        with assistant_state_lock:
            if request_id in cancelled_requests:
                rejection = "이미 중지한 요청입니다. 다시 전송해 주세요."
            elif active_runs:
                rejection = "이전 AI 작업이 아직 실행/종료 중입니다. 완료 후 다시 전송해 주세요."
            else:
                rejection = None
                active_runs[request_id] = run
        if rejection:
            return self._json({"error": rejection}, 409)
        try:
            self._stream_assistant(cmd, prompt, provider, run)
        finally:
            with assistant_state_lock:
                active_runs.pop(request_id, None)
                run.finished.set()
            self.close_connection = True

    def _stream_assistant(self, cmd, prompt, provider, run):
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()

        def emit(obj):
            self.wfile.write((json.dumps(obj) + "\n").encode())
            self.wfile.flush()

        proc = None
        readers = []
        try:
            if run.cancelled.is_set():
                return
            try:
                proc = subprocess.Popen(cmd, cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True, bufsize=1, start_new_session=True)
            except OSError as e:
                emit({"t": "error", "v": f"`{provider}` CLI not found on PATH." if isinstance(e, FileNotFoundError) else str(e)})
                return
            lines = queue.Queue()
            stderr_tail = deque(maxlen=4)

            def read_stdout():
                try:
                    for line in proc.stdout:
                        lines.put(line)
                finally:
                    lines.put(None)

            def read_stderr():
                for chunk in iter(lambda: proc.stderr.read(1024), ""):
                    stderr_tail.append(chunk)

            for read in (read_stdout, read_stderr):
                thread = threading.Thread(target=read, daemon=True)
                thread.start()
                readers.append(thread)
            try:
                proc.stdin.write(prompt)
                proc.stdin.close()
            except BrokenPipeError:
                pass  # Read the CLI startup error below.
            last_ping = time.monotonic()
            while not run.cancelled.is_set():
                try:
                    line = lines.get(timeout=0.2)
                except queue.Empty:
                    if time.monotonic() - last_ping >= 1:
                        emit({"t": "ping"})  # Detect closed browsers even while the CLI is silent.
                        last_ping = time.monotonic()
                    continue
                if line is None:
                    break
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                for out in (translate_codex(ev) if provider == "codex" else translate(ev)):
                    emit(out)
            if run.cancelled.is_set():
                return
            # stdout EOF does not guarantee the writer has released its thread yet.
            while proc.poll() is None:
                if run.cancelled.wait(0.2):
                    return
                if time.monotonic() - last_ping >= 1:
                    emit({"t": "ping"})
                    last_ping = time.monotonic()
            proc.wait()
            readers[1].join(timeout=2)
            if proc.returncode:
                err = "".join(stderr_tail)[-2000:] or f"{provider} exited ({proc.returncode})."
                emit({"t": "error", "v": err})
        except (BrokenPipeError, ConnectionResetError):
            run.cancelled.set()
        finally:
            if proc is not None:
                if proc.poll() is None or run.cancelled.is_set():
                    stop_process(proc)
                for reader in readers:
                    reader.join(timeout=1)
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    pipe.close()


def assistant_command(provider, body, prompt):
    """Build CLI arguments; send prompt over stdin to avoid shell/argument limits."""
    model = body.get("model") or ""
    effort = body.get("effort") or ""
    if not isinstance(model, str) or len(model) > 200 or model.startswith("-"):
        raise ValueError("Invalid model ID.")
    if effort and effort not in EFFORTS[provider]:
        raise ValueError(f"Unsupported {provider} reasoning effort: {effort}")
    if provider == "codex":
        cmd = ["codex", "exec", "--json", "--cd", str(ROOT), "--sandbox", "workspace-write",
               "-c", 'approval_policy="never"']
        if body.get("model"):
            cmd += ["--model", body["model"]]
        if effort:
            cmd += ["-c", "model_reasoning_effort=" + json.dumps(effort)]
        if body.get("session_id"):
            cmd += ["resume", body["session_id"]]
        return cmd + ["-"], SYSTEM_PROMPT + "\n\n" + prompt
    cmd = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
           "--permission-mode", "acceptEdits",
           "--allowedTools", "Read", "Edit", "Write", "Grep", "Glob",
           "--add-dir", str(ROOT.parent), "--append-system-prompt", SYSTEM_PROMPT]
    if body.get("model"):
        cmd += ["--model", body["model"]]
    if effort:
        cmd += ["--effort", effort]
    if body.get("session_id"):
        cmd += ["--resume", body["session_id"]]
    return cmd, prompt


def translate_codex(ev):
    """Map Codex exec JSONL events to the same UI protocol as Claude."""
    t = ev.get("type")
    if t == "thread.started":
        yield {"t": "session", "v": ev.get("thread_id"), "model": "Codex"}
    elif t == "turn.started":
        yield {"t": "turn"}
    elif t in ("item.started", "item.completed"):
        item = ev.get("item", {})
        kind = item.get("type")
        if t == "item.completed" and kind == "agent_message":
            yield {"t": "text", "v": item.get("text", "")}
        elif t == "item.completed" and kind == "file_change":
            for change in item.get("changes", []):
                yield {"t": "tool", "name": "Edit", "target": change.get("path", "")}
        elif t == "item.started" and kind == "command_execution":
            yield {"t": "tool", "name": "Command", "target": item.get("command", "")}
        elif t == "item.completed" and kind == "error":
            yield {"t": "error", "v": item.get("message", "Codex error")}
    elif t == "turn.completed":
        yield {"t": "done"}
    elif t in ("error", "turn.failed"):
        yield {"t": "error", "v": ev.get("message") or ev.get("error", {}).get("message", "Codex failed")}


def translate(ev):
    """Map Claude CLI stream-json events to compact UI events."""
    t = ev.get("type")
    if t == "system" and ev.get("subtype") == "init":
        yield {"t": "session", "v": ev.get("session_id"), "model": ev.get("model")}
    elif t == "stream_event":
        e = ev.get("event", {})
        if e.get("type") == "content_block_delta" and e.get("delta", {}).get("type") == "text_delta":
            yield {"t": "text", "v": e["delta"]["text"]}
        elif e.get("type") == "message_start":
            yield {"t": "turn"}
    elif t == "assistant":
        for b in ev.get("message", {}).get("content", []):
            if b.get("type") == "tool_use":
                inp = b.get("input", {})
                target = inp.get("file_path") or inp.get("pattern") or inp.get("path") or ""
                yield {"t": "tool", "name": b.get("name"), "target": Path(target).name if "/" in target else target}
    elif t == "result":
        yield {"t": "done", "session": ev.get("session_id"), "cost": ev.get("total_cost_usd"),
               "ms": ev.get("duration_ms"), "error": ev.get("is_error") and ev.get("result")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8878)
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args()
    ALLOWED_HOSTS.add(a.host)
    srv = ThreadingHTTPServer((a.host, a.port), H)
    print(f"Rebuttal Studio → http://localhost:{a.port}   (root: {ROOT}, TeX: {engine() or 'none'})")
    srv.serve_forever()


if __name__ == "__main__":
    main()
