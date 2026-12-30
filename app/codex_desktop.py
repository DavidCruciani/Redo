"""Local ChatGPT desktop projects and their Codex conversations."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from uuid import UUID

from flask import abort, current_app

from .llm import codex_server, executable_for


@contextmanager
def desktop():
    executable = executable_for("codex")
    if not executable:
        abort(503, "Install the Codex CLI to connect to ChatGPT desktop.")
    try:
        with codex_server(executable, timeout=20, shared=True) as server:
            yield server
    except (OSError, ValueError, KeyError, TypeError):
        abort(502, "Couldn’t load local ChatGPT data. Check your Codex CLI version and sign-in.")


def projects(server):
    return [
        {"id": str(UUID(project["id"])), "name": project["name"],
         "roots": [root["path"] for root in project["roots"]]}
        for page in server.pages("project/list", limit=100) for project in page
    ]


def _desktop_assignments(home, project_id):
    # Some desktop versions migrated the projects but still store membership
    # against legacy IDs. Never infer membership from cwd (roots can overlap).
    if not home:
        return set()
    path = Path(home) / ".codex-global-state.sqlite"
    if not path.is_file():
        return set()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as connection:
        settings = {key: json.loads(value) for key, value in connection.execute(
            """SELECT key, value FROM settings WHERE scope = 'global' AND key IN (
                'app-server-project-id-by-legacy-project-id-by-host',
                'thread-project-assignments', 'thread-project-membership-host-ids'
            )"""
        )}
    mapping = settings.get("app-server-project-id-by-legacy-project-id-by-host", {}).get(f"local:{home}", {})
    hosts = settings.get("thread-project-membership-host-ids", {})
    return {
        thread_id for thread_id, link in settings.get("thread-project-assignments", {}).items()
        if isinstance(link, dict) and link.get("projectKind") == "local"
        and hosts.get(thread_id, "local") == "local"
        and mapping.get(link.get("projectId")) == project_id
    }


def threads(server, project_id, thread_id=None):
    try:
        assigned = _desktop_assignments(server.home, project_id)
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError):
        current_app.logger.warning("Could not read legacy ChatGPT desktop project assignments.")
        assigned = set()
    if thread_id:
        filters = [{"includedThreadIds": [thread_id]}]
    else:
        ids = sorted(assigned)
        filters = [{"projectId": project_id}]
        filters.extend({"includedThreadIds": ids[i:i+100]} for i in range(0, len(ids), 100))

    results = {}
    for query in filters:
        for page in server.pages("thread/list", limit=100, currentAccountOnly=True,
                                 archived=False, useStateDbOnly=True, **query):
            for thread in page:
                identifier = str(UUID(thread["id"]))
                owner = thread.get("projectId")
                if owner != project_id and (owner is not None or identifier not in assigned):
                    continue
                title = (thread.get("name") or thread.get("preview") or "").strip() or "Untitled chat"
                results[identifier] = {
                    "id": identifier, "title": title.splitlines()[0][:160],
                    "active": (thread.get("status") or {}).get("type") == "active",
                    "directory": thread["cwd"], "model": thread.get("model") or "",
                    "effort": thread.get("reasoningEffort"),
                    "updated_at": datetime.fromtimestamp(thread["updatedAt"], timezone.utc).isoformat(),
                }
    return results


def messages(server, thread_id):
    for page in server.pages("thread/items/list", threadId=thread_id, sortDirection="asc",
                             limit=100, deferImages=True):
        for entry in page:
            item = entry["item"]
            if item["type"] == "userMessage":
                text = "\n".join(part["text"] for part in item["content"] if part["type"] == "text")
                yield "user", text or "[Attachment]"
            elif item["type"] == "agentMessage" and item.get("text"):
                yield "assistant", item["text"]
