// Rebuttal Studio launcher: activity-bar icon -> ensure server is up -> open it in a VS Code tab.
const vscode = require("vscode");
const http = require("http");
const fs = require("fs");
const path = require("path");
const cp = require("child_process");

const cfg = () => vscode.workspace.getConfiguration("rebuttalStudioV2");
const port = () => cfg().get("port");
let proc = null, view = null;

function ping() {
  return new Promise((res) => {
    const r = http.get({ host: "127.0.0.1", port: port(), path: "/api/files", timeout: 800 }, (x) => {
      let b = ""; x.on("data", (c) => (b += c)); x.on("end", () => { try { res(JSON.parse(b)); } catch { res(null); } });
    });
    r.on("error", () => res(null)); r.on("timeout", () => { r.destroy(); res(null); });
  });
}

async function ensureServer(out) {
  let info = await ping();
  if (info) return info;
  const script = cfg().get("serverScript") || (vscode.workspace.workspaceFolders || [])
    .flatMap((f) => ["revision_pdf/studio_v2/server.py", "studio_v2/server.py", "server.py"].map((s) => path.join(f.uri.fsPath, s)))
    .find((p) => fs.existsSync(p));
  if (!script) throw new Error("studio_v2/server.py not found: set rebuttalStudioV2.serverScript.");
  out.appendLine(`Starting ${script} on :${port()}`);
  proc = cp.spawn(cfg().get("python"), [script, "--port", String(port())], { cwd: path.dirname(script), detached: true });
  proc.stdout.on("data", (d) => out.appendLine(String(d).trim()));
  proc.stderr.on("data", (d) => out.appendLine(String(d).trim()));
  proc.on("exit", (c) => { out.appendLine(`server exited (${c})`); proc = null; post(); });
  for (let i = 0; i < 40 && !info; i++) { await new Promise((r) => setTimeout(r, 250)); info = await ping(); }
  if (!info) { out.show(true); throw new Error("Rebuttal Studio server did not start; see Output → Rebuttal Studio."); }
  return info;
}

async function open(out) {
  try {
    await vscode.window.withProgress({ location: { viewId: "rebuttalStudioV2.launcher" } }, () => ensureServer(out));
    const uri = await vscode.env.asExternalUri(vscode.Uri.parse(`http://localhost:${port()}/`));
    await vscode.commands.executeCommand("simpleBrowser.show", uri.toString());
  } catch (e) { vscode.window.showErrorMessage(String(e.message || e)); }
  post();
}

async function restart(out) {
  if (proc) proc.kill();
  else vscode.window.showInformationMessage(`Server on :${port()} was not started by this window; stop it manually if needed.`);
  await new Promise((r) => setTimeout(r, 600));
  await open(out);
}

async function post() {
  if (!view) return;
  const info = await ping();
  view.webview.postMessage({ up: !!info, engine: info && info.engine, port: port() });
}

function html() {
  return `<!DOCTYPE html><html><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline';">
<style>
 body{font-family:var(--vscode-font-family);font-size:13px;color:var(--vscode-foreground);padding:12px 14px}
 .card{border:1px solid var(--vscode-widget-border,#4443);border-radius:8px;padding:14px}
 h3{margin:0 0 2px;font-size:14px} p{margin:0 0 12px;color:var(--vscode-descriptionForeground);line-height:1.45}
 button{width:100%;padding:7px;border:0;border-radius:4px;cursor:pointer;font:inherit;margin-top:6px}
 .pri{background:var(--vscode-button-background);color:var(--vscode-button-foreground)}
 .pri:hover{background:var(--vscode-button-hoverBackground)}
 .sec{background:var(--vscode-button-secondaryBackground);color:var(--vscode-button-secondaryForeground)}
 .st{display:flex;align-items:center;gap:6px;font-size:12px;margin:10px 0 2px;color:var(--vscode-descriptionForeground)}
 .dot{width:8px;height:8px;border-radius:50%;background:#888}.up .dot{background:#3fb950}
 ul{padding-left:16px;margin:14px 0 0;color:var(--vscode-descriptionForeground);font-size:12px;line-height:1.6}
 kbd{font-family:var(--vscode-editor-font-family);font-size:11px;border:1px solid #8885;border-radius:3px;padding:0 3px}
</style></head><body>
<div class="card">
 <h3>✦ Rebuttal Studio v2</h3>
 <p>SMART-NP revision — LaTeX editor, live PDF, Codex and Claude side by side.</p>
 <button class="pri" onclick="send('open')">Open Studio</button>
 <button class="sec" onclick="send('restart')">Restart server</button>
 <div class="st" id="st"><span class="dot"></span><span id="stt">checking…</span></div>
</div>
<ul>
 <li><kbd>Ctrl</kbd>+<kbd>S</kbd> save &amp; compile</li>
 <li><kbd>Ctrl</kbd>+<kbd>L</kbd> ask selected assistant about selection</li>
 <li><kbd>Ctrl</kbd>+<kbd>J</kbd> cursor → PDF · double-click PDF → source</li>
</ul>
<script>
 const vs = acquireVsCodeApi(); const send = (c) => vs.postMessage(c);
 addEventListener('message', (e) => { const m = e.data;
   document.getElementById('st').className = 'st' + (m.up ? ' up' : '');
   document.getElementById('stt').textContent = m.up ? 'Running on :' + m.port + ' · TeX: ' + (m.engine || 'none') : 'Server stopped'; });
 send('status');
</script></body></html>`;
}

function activate(ctx) {
  const out = vscode.window.createOutputChannel("Rebuttal Studio v2");
  ctx.subscriptions.push(
    out,
    vscode.commands.registerCommand("rebuttalStudioV2.open", () => open(out)),
    vscode.commands.registerCommand("rebuttalStudioV2.restart", () => restart(out)),
    vscode.window.registerWebviewViewProvider("rebuttalStudioV2.launcher", {
      resolveWebviewView(v) {
        view = v;
        v.webview.options = { enableScripts: true };
        v.webview.html = html();
        v.webview.onDidReceiveMessage((m) => (m === "open" ? open(out) : m === "restart" ? restart(out) : post()));
        v.onDidChangeVisibility(() => { if (v.visible && cfg().get("openOnClick")) open(out); });
        v.onDidDispose(() => (view = null));
        if (cfg().get("openOnClick")) open(out);
      },
    }),
  );
}
// Server keeps running after the window closes (detached) so open tabs survive reloads.
function deactivate() { if (proc) proc.unref(); }
module.exports = { activate, deactivate };
