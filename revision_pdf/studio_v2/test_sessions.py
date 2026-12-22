"""Session listing/loading regression checks; synthetic logs only."""
import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from sessions import list_sessions, load_session


def write_log(path, entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n{partial")


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.project = self.home / "project"
        self.project.mkdir()
        self.env = patch.dict(os.environ, {"CODEX_HOME": str(self.home / "codex"),
                                          "CLAUDE_CONFIG_DIR": str(self.home / "claude")})
        self.env.start()
        self.addCleanup(self.env.stop)

    def codex(self, cwd=None, extra=None):
        session_id = str(uuid.uuid4())
        path = self.home / "codex/sessions/2026/12/21" / f"rollout-{session_id}.jsonl"
        write_log(path, [
            {"type": "session_meta", "payload": {"id": session_id, "cwd": str(cwd or self.project), "source": "exec",
                                                   "base_instructions": "private system instructions"}},
            {"type": "response_item", "payload": {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "private developer instructions"}]}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Earlier question"}]}},
            {"type": "turn_context", "payload": {"model": "chosen-model", "effort": "high"}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant", "channel": "analysis", "content": [{"type": "output_text", "text": "private reasoning"}]}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant", "channel": "final", "content": [{"type": "output_text", "text": "Earlier answer"}]}},
        ] + (extra or []))
        return session_id

    def test_codex_list_and_load(self):
        session_id = self.codex()
        excluded = self.codex(self.home / "other-project")
        (self.home / "codex/session_index.jsonl").write_text(json.dumps({"id": session_id, "thread_name": "Named session"}))
        items = list_sessions("codex", self.project)
        self.assertEqual([s["id"] for s in items], [session_id])
        self.assertEqual(items[0]["title"], "Named session")
        detail = load_session("codex", session_id, self.project)
        self.assertEqual(detail["messages"], [{"role": "user", "text": "Earlier question"}, {"role": "assistant", "text": "Earlier answer"}])
        self.assertEqual((detail["model"], detail["effort"]), ("chosen-model", "high"))
        self.assertNotIn("private", json.dumps(detail))
        with self.assertRaises(FileNotFoundError):
            load_session("codex", excluded, self.project)
        with self.assertRaises(ValueError):
            load_session("codex", "../../config.toml", self.project)
        with self.assertRaises(ValueError):
            list_sessions("unknown", self.project)

    def test_claude_history_omits_tools_and_thinking(self):
        import re
        session_id = str(uuid.uuid4())
        folder = re.sub(r"[^a-zA-Z0-9]", "-", str(self.project))
        path = self.home / "claude/projects" / folder / f"{session_id}.jsonl"
        write_log(path, [
            {"type": "session-owner", "sessionId": session_id, "credential": "private credential"},
            {"type": "user", "sessionId": session_id, "cwd": str(self.project), "message": {"content": "Question"}},
            {"type": "assistant", "message": {"model": "claude-model", "content": [
                {"type": "thinking", "thinking": "private reasoning"}, {"type": "text", "text": "Answer"}, {"type": "tool_use", "name": "Read"}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "private tool output"}]}},
            {"type": "user", "isMeta": True, "message": {"content": "private metadata"}},
        ])
        self.assertEqual(list_sessions("claude", self.project)[0]["id"], session_id)
        result = load_session("claude", session_id, self.project)
        self.assertEqual(result["model"], "claude-model")
        self.assertEqual(result["messages"], [{"role": "user", "text": "Question"}, {"role": "assistant", "text": "Answer"}])
        self.assertNotIn("private", json.dumps(result))

    def test_history_is_bounded(self):
        session_id = self.codex(extra=[{"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": str(i)}]}} for i in range(250)])
        result = load_session("codex", session_id, self.project)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["messages"]), 200)
        self.assertEqual(result["messages"][-1]["text"], "249")


if __name__ == "__main__":
    unittest.main()
