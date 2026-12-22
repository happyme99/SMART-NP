"""Assistant protocol and HTTP integration checks (no model calls)."""
import io
import json
import threading
import tempfile
import time
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

import server


class FakeProcess:
    def __init__(self, events, stderr="", returncode=0):
        self.stdin = io.StringIO()
        self.stdout = io.StringIO("".join(json.dumps(e) + "\n" for e in events))
        self.stderr = io.StringIO(stderr)
        self.returncode = returncode

    def wait(self, timeout=None):
        return self.returncode

    def poll(self):
        return self.returncode


class AssistantTests(unittest.TestCase):
    def test_stop_reaps_writer_before_resume_and_blocks_duplicates(self):
        # A real, silent subprocess holds an OS file lock like a Codex writer.
        with tempfile.TemporaryDirectory() as directory:
            script = '''import fcntl,json,os,sys,time
lock=open(sys.argv[1],"w")
fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
print(json.dumps({"type":"thread.started","thread_id":"locked-thread"}),flush=True)
time.sleep(60)
'''
            httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.H)
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{httpd.server_port}"

            def post(path, body):
                return urllib.request.urlopen(urllib.request.Request(
                    base + path, data=json.dumps(body).encode(),
                    headers={"Content-Type": "application/json"}), timeout=10)

            cmd = [sys.executable, "-u", "-c", script, str(Path(directory) / "writer.lock")]
            try:
                with patch.object(server, "assistant_command", return_value=(cmd, "check")):
                    for request_id in ("writer-first", "writer-resume"):
                        with post("/api/codex", {"prompt": "check", "request_id": request_id,
                                                  "session_id": "locked-thread"}) as response:
                            self.assertEqual(json.loads(response.readline())["t"], "session")
                            with self.assertRaises(urllib.error.HTTPError) as duplicate:
                                post("/api/codex", {"prompt": "duplicate"})
                            self.assertEqual(duplicate.exception.code, 409)
                            with post("/api/assistant/stop", {"request_id": request_id}) as stopped:
                                self.assertTrue(json.load(stopped)["stopped"])
                            response.read()
                            self.assertFalse(server.active_runs)
                    # A stop arriving before its original request must also win.
                    with post("/api/assistant/stop", {"request_id": "stop-before-start"}) as stopped:
                        self.assertTrue(json.load(stopped)["stopped"])
                    with self.assertRaises(urllib.error.HTTPError) as cancelled:
                        post("/api/codex", {"prompt": "late", "request_id": "stop-before-start"})
                    self.assertEqual(cancelled.exception.code, 409)
                    # A closed tab releases the slot even when stdout stays silent.
                    response = post("/api/codex", {"prompt": "check", "request_id": "closed-browser"})
                    self.assertEqual(json.loads(response.readline())["t"], "session")
                    response.close()
                    deadline = time.monotonic() + 7
                    while server.active_runs and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertFalse(server.active_runs)
            finally:
                with server.assistant_state_lock:
                    runs = list(server.active_runs.values())
                    for run in runs:
                        run.cancelled.set()
                for run in runs:
                    run.finished.wait(8)
                httpd.shutdown()
                httpd.server_close()
                thread.join()

    def post(self, provider, body, process=None, error=None):
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.H)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.object(server.subprocess, "Popen", return_value=process, side_effect=error) as popen:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{httpd.server_port}/api/{provider}",
                    data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=5) as response:
                    events = [json.loads(line) for line in response]
                return events, popen.call_args
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join()

    def test_codex_route_and_resume(self):
        events, call = self.post("codex", {"prompt": "polish", "session_id": "thread-1"}, FakeProcess([
            {"type": "thread.started", "thread_id": "thread-1"},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "rebutal.tex"}]}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "수정 완료"}},
            {"type": "turn.completed"},
        ]))
        self.assertEqual([e["t"] for e in events], ["session", "turn", "tool", "text", "done"])
        self.assertEqual(events[0]["v"], "thread-1")
        self.assertEqual(events[2]["target"], "rebutal.tex")
        self.assertEqual(call.args[0][-3:], ["resume", "thread-1", "-"])
        self.assertEqual(call.kwargs["cwd"], server.ROOT)

    def test_claude_compatibility(self):
        events, call = self.post("claude", {"prompt": "check"}, FakeProcess([
            {"type": "system", "subtype": "init", "session_id": "claude-1"},
            {"type": "result", "session_id": "claude-1"},
        ]))
        self.assertEqual([e["t"] for e in events], ["session", "done"])
        self.assertEqual(call.args[0][0], "claude")

    def test_missing_cli_and_nonzero_exit(self):
        events, _ = self.post("codex", {"prompt": "check"}, error=FileNotFoundError())
        self.assertIn("`codex` CLI not found", events[0]["v"])
        events, _ = self.post("codex", {"prompt": "check"}, FakeProcess([], "login required", 1))
        self.assertEqual(events, [{"t": "error", "v": "login required"}])

    def test_command_and_failure_events(self):
        cmd, prompt = server.assistant_command("codex", {"model": "test-model"}, "selected passage")
        self.assertEqual(cmd[:3], ["codex", "exec", "--json"])
        self.assertIn("workspace-write", cmd)
        self.assertIn("test-model", cmd)
        self.assertTrue(prompt.endswith("selected passage"))
        self.assertIn(server.SYSTEM_PROMPT, prompt)
        self.assertEqual(list(server.translate_codex({"type": "turn.failed", "error": {"message": "failed"}})),
                         [{"t": "error", "v": "failed"}])

    def test_model_and_effort_overrides(self):
        for provider in ("codex", "claude"):
            with self.subTest(provider=provider):
                events, call = self.post(provider, {
                    "prompt": "check", "model": "chosen-model", "effort": "high", "session_id": "session-1",
                }, FakeProcess([]))
                cmd = call.args[0]
                self.assertEqual(cmd[cmd.index("--model") + 1], "chosen-model")
                if provider == "codex":
                    self.assertIn('model_reasoning_effort="high"', cmd)
                    self.assertEqual(cmd[-3:], ["resume", "session-1", "-"])
                else:
                    self.assertEqual(cmd[cmd.index("--effort") + 1], "high")
                    self.assertEqual(cmd[-2:], ["--resume", "session-1"])
                default_cmd, _ = server.assistant_command(provider, {}, "check")
                self.assertNotIn("--model", default_cmd)
                self.assertNotIn("--effort", default_cmd)
                self.assertFalse(any("model_reasoning_effort" in arg for arg in default_cmd))
        with self.assertRaises(ValueError):
            server.assistant_command("codex", {"effort": "invalid"}, "check")
        with self.assertRaises(ValueError):
            server.assistant_command("claude", {"effort": "ultra"}, "check")

    def test_default_settings_exclude_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / "config.toml").write_text('model="configured-model"\nmodel_reasoning_effort="high"\nsecret="private"\n')
            (home / "models_cache.json").write_text(json.dumps({"models": [
                {"slug": "available-model", "visibility": "list"},
                {"slug": "hidden-model", "visibility": "hide"},
            ]}))
            with patch.dict(server.os.environ, {"CODEX_HOME": directory}):
                settings = server.assistant_settings()
            self.assertEqual(settings["codex"]["model"], "configured-model")
            self.assertEqual(settings["codex"]["effort"], "high")
            self.assertEqual(settings["codex"]["models"], ["configured-model", "available-model"])
            self.assertNotIn("private", json.dumps(settings))


if __name__ == "__main__":
    unittest.main()
