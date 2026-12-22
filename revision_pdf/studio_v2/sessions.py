"""Read user-visible CLI conversations without exposing tool or reasoning records."""
import json
import os
import re
import uuid
from collections import deque
from functools import lru_cache
from itertools import islice
from pathlib import Path


def candidates(provider, project):
    if provider == "codex":
        home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
        return (home / "sessions").rglob("*.jsonl")
    if provider == "claude":
        home = Path(os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude")))
        prefix = re.sub(r"[^a-zA-Z0-9]", "-", str(project))
        return (p for d in (home / "projects").glob(prefix + "*") for p in d.glob("*.jsonl"))
    raise ValueError("Unknown assistant provider.")


def records(path):
    with path.open(errors="replace") as source:
        for line in source:
            try:
                record = json.loads(line)
            except ValueError:
                continue  # A running CLI may not have finished its final line.
            if isinstance(record, dict):
                yield record


def message_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict)
                         and b.get("type") in ("text", "input_text", "output_text"))
    return ""


def parse(path, provider, project, detailed=False):
    result = {"id": None, "cwd": None, "title": "", "model": None, "effort": None}
    messages = deque(maxlen=200)
    count = 0
    stream = records(path)
    for record in stream if detailed else islice(stream, 300):
        kind = record.get("type")
        message = None
        if provider == "codex":
            payload = record.get("payload", {})
            if kind == "session_meta":
                if isinstance(payload.get("source"), dict):
                    return None  # Subagent conversations are not standalone author chats.
                result.update(id=payload.get("id"), cwd=payload.get("cwd"))
            elif kind == "turn_context":
                result.update(model=payload.get("model"), effort=payload.get("effort"))
            elif kind == "response_item" and payload.get("type") == "message":
                role = payload.get("role")
                if role == "user" or (role == "assistant" and payload.get("channel") in (None, "final", "commentary")):
                    message = {"role": role, "text": message_text(payload.get("content"))}
        else:
            if record.get("isSidechain"):
                continue
            result["id"] = result["id"] or record.get("sessionId")
            result["cwd"] = result["cwd"] or record.get("cwd")
            if kind in ("user", "assistant") and not record.get("isMeta"):
                payload = record.get("message", {})
                message = {"role": kind, "text": message_text(payload.get("content"))}
                if kind == "assistant" and payload.get("model"):
                    result["model"] = payload["model"]
        if result["cwd"]:
            try:
                if not Path(result["cwd"]).resolve().is_relative_to(project.resolve()):
                    return None
            except (OSError, ValueError):
                return None
        if message and message["text"].strip():
            text = message["text"].strip()
            if message["role"] == "user" and text.startswith(("<environment_context>", "<permissions instructions>", "<skill>")):
                continue
            # Studio embeds its instructions in the Codex user prompt.
            if text.startswith('You are embedded in "Rebuttal Studio"'):
                marker = "After editing, say in one or two lines what you changed and where."
                if marker in text:
                    text = text.split(marker, 1)[1].strip()
            message["text"] = text[:16000]
            messages.append(message)
            count += 1
            if message["role"] == "user" and not result["title"]:
                result["title"] = re.sub(r"\s+", " ", text)[:110]
        if not detailed and result["id"] and result["cwd"] and result["title"]:
            break
    if not result["id"] or not result["cwd"]:
        return None
    try:
        uuid.UUID(result["id"])
    except (ValueError, TypeError):
        return None
    result["title"] = result["title"] or result["id"]
    result["updated"] = path.stat().st_mtime
    if detailed:
        result.update(messages=list(messages), truncated=count > len(messages))
    return result


@lru_cache(maxsize=512)
def summary(path, provider, project, mtime, size):
    return parse(path, provider, project)


def list_sessions(provider, project):
    titles = {}
    if provider == "codex":
        home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
        try:
            titles = {r["id"]: r.get("thread_name") for r in records(home / "session_index.jsonl") if r.get("id")}
        except OSError:
            pass
    found = {}
    for path in candidates(provider, project):
        try:
            stat = path.stat()
            info = summary(path, provider, project, stat.st_mtime_ns, stat.st_size)
            if info:
                info = dict(info)
                info["title"] = titles.get(info["id"]) or info["title"]
                if info["id"] not in found or info["updated"] > found[info["id"]]["updated"]:
                    found[info["id"]] = info
        except (OSError, ValueError, TypeError):
            continue
    return sorted(found.values(), key=lambda s: s["updated"], reverse=True)[:100]


def load_session(provider, session_id, project):
    try:
        uuid.UUID(session_id)
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Invalid session ID.") from None
    for path in candidates(provider, project):
        if session_id not in path.name:
            continue
        info = parse(path, provider, project, detailed=True)
        if info and info["id"] == session_id:
            return info
    raise FileNotFoundError("이 프로젝트의 세션을 찾을 수 없습니다.")
