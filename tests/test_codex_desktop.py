import json
import sqlite3
import sys
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app import db
from app.chat_runner import _run_turn
from app.db_class.workspace import ChatMessage, CodexChat
from app.llm import codex_server


def test_shared_server_never_replays_turn_after_disconnect(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    socket = MagicMock()
    socket.recv.side_effect = [
        json.dumps({"id": 1, "result": {"codexHome": str(tmp_path)}}),
        json.dumps({"method": "thread/started", "params": {}}),
        ConnectionResetError("disconnected"),
    ]
    connect = MagicMock(return_value=socket)
    monkeypatch.setattr("app.llm.unix_connect", connect)
    with pytest.raises(ConnectionResetError):
        with codex_server("/missing", shared=True) as server:
            server.request("turn/start", {"threadId": "example"})
    assert connect.call_args.args[0] == str(tmp_path / "app-server-control/app-server-control.sock")
    assert [json.loads(call.args[0])["method"] for call in socket.send.call_args_list] == [
        "initialize", "initialized", "turn/start",
    ]


@pytest.fixture
def desktop(app, client, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    folder = tmp_path / "work"
    folder.mkdir()
    project_id, other, thread_id, legacy, unrelated = [str(uuid4()) for _ in range(5)]
    with sqlite3.connect(home / ".codex-global-state.sqlite") as connection:
        connection.execute("CREATE TABLE settings (scope TEXT, key TEXT, value TEXT)")
        settings = {
            "app-server-project-id-by-legacy-project-id-by-host": {f"local:{home}": {"old": project_id}},
            "thread-project-assignments": {
                key: {"projectId": "old", "projectKind": "local"} for key in (legacy, unrelated)
            },
        }
        connection.executemany("INSERT INTO settings VALUES ('global', ?, ?)",
                               [(key, json.dumps(value)) for key, value in settings.items()])

    executable = tmp_path / "codex"
    executable.write_text(f"""#!{sys.executable}
import json, sys, os
from pathlib import Path
assert sys.argv[1:] == ["app-server"]
home = Path({str(home)!r})
folder = {str(folder)!r}
project, other, thread, legacy, unrelated = {project_id!r}, {other!r}, {thread_id!r}, {legacy!r}, {unrelated!r}
""" + '''
def emit(**event):
    print(json.dumps(event), flush=True)

for line in sys.stdin:
    request = json.loads(line)
    method, params = request["method"], request["params"]
    if method == "initialize":
        result = {"codexHome": str(home)}
    elif method == "initialized":
        continue
    elif method == "project/list":
        result = {"data": [{"id": project, "name": "Sample", "roots": [{"path": folder}]}]}
    elif method == "thread/list":
        assert params["currentAccountOnly"] and not params["archived"]
        ids = params.get("includedThreadIds", [thread] if not (home / "archived").exists() else [])
        result = {"data": [
            {"id": key, "projectId": {thread: project, unrelated: other, legacy: None}[key],
             "name": "Original" if key == thread else "Earlier chat", "cwd": folder,
             "status": {"type": "active" if (home / "active").exists() else "idle"},
             "updatedAt": 1797340106, "model": "sample", "reasoningEffort": "high"}
            for key in ids
        ]}
    elif method == "thread/turns/list":
        assert params["limit"] == 1 and params["itemsView"] == "notLoaded"
        result = {"itemsRevision": "r2" if (home / "more").exists() else "r1"}
    elif method == "thread/items/list":
        assert not (home / "skip-history").exists()
        assert params["threadId"] != unrelated
        if not params["cursor"]:
            result = {"data": [{"item": {"type": "userMessage", "content": [
                {"type": "text", "text": "Question"}, {"type": "image", "url": "private"}
            ]}}, {"item": {"type": "commandExecution", "command": "private"}}], "nextCursor": "page2"}
        else:
            assert params["cursor"] == "page2"
            result = {"data": [{"item": {"type": "agentMessage", "text": "Answer"}}]}
            if (home / "more").exists():
                result["data"].append({"item": {"type": "agentMessage", "text": "Extra"}})
    elif method in ("thread/start", "thread/resume"):
        assert params["sandbox"] == "workspace-write" and params["approvalPolicy"] == "never"
        assert os.getcwd() == params["cwd"] == folder
        if method == "thread/start":
            assert params["projectId"] == project
        else:
            assert params["threadId"] in (thread, legacy)
        result = {"thread": {"id": params.get("threadId", thread), "projectId": project}}
    elif method == "thread/name/set":
        assert params == {"threadId": thread, "name": "New task"}
        result = {}
    elif method == "turn/start":
        if params["threadId"] == legacy:
            assert params["effort"] == "high"
        emit(id=request["id"], result={"turn": {"id": "turn"}})
        emit(method="item/completed", params={"threadId": params["threadId"], "turnId": "turn",
             "item": {"type": "agentMessage", "text": "Done"}})
        emit(method="turn/completed", params={"threadId": params["threadId"],
             "turn": {"id": "turn", "status": "completed"}})
        continue
    else:
        raise AssertionError(method)
    emit(id=request["id"], result=result)
''')
    executable.chmod(0o700)
    app.config["REDO_CODEX_BIN"] = str(executable)
    monkeypatch.setattr("app.chat_runner.which", lambda _: None)
    monkeypatch.setattr("app.workspace.launch_turn", lambda *args: _run_turn(app, *args))
    data = {"name": "Local", "directory": str(folder), "codex_project_id": project_id}
    project = client.post("/workspace/projects", json=data)
    assert project.status_code == 201
    return f"/workspace/projects/{project.json['id']}", data, home, thread_id, legacy, unrelated


def test_project_link_and_membership(client, desktop):
    url, data, _, thread, legacy, unrelated = desktop
    assert client.get("/workspace/codex/projects").json == [
        {"name": "Sample", "id": data["codex_project_id"], "roots": [data["directory"]]}
    ]
    assert client.patch(url, json={**data, "codex_project_id": str(uuid4())}).status_code == 400
    assert client.patch(url, json={"name": "Renamed"}).json["codex_project_id"] == data["codex_project_id"]
    threads = url + "/codex/threads"
    assert {t["id"] for t in client.get(threads).json} == {thread, legacy}
    assert client.post(f"{threads}/{unrelated}").status_code == 404
    assert client.get("/workspace").json["chats"] == []
    assert client.patch(url, json={**data, "codex_project_id": None}).json["codex_project_id"] is None
    assert client.get(threads).status_code == 409


def test_open_and_refresh_preserves_local_ids_and_task(client, desktop):
    url, _, home, thread, *_ = desktop
    path = f"{url}/codex/threads/{thread}"
    chat = client.post(path).json
    assert [item["text"] for item in chat["messages"]] == ["Question", "Answer"]
    task = client.post(url + "/tasks", json={"title": "Check", "chat_id": chat["id"]}).json
    (home / "more").touch()
    stale = client.post(f"/workspace/chats/{chat['id']}/messages", json={"prompt": "Continue"})
    assert stale.status_code == 409
    assert "Review the latest messages" in stale.json["error"]
    updated = client.post(path).json
    assert updated["messages"][:-1] == chat["messages"]
    assert updated["messages"][-1]["text"] == "Extra"
    assert updated["task_id"] == task["id"]
    assert client.post(path).json == updated
    assert len(client.get("/workspace").json["chats"]) == 1
    (home / "more").unlink()
    assert client.post(path).status_code == 409
    assert client.get(f"/workspace/chats/{chat['id']}").json == updated


def test_resume_imported_chat(client, desktop):
    url, _, _, _, legacy, _ = desktop
    chat = client.post(f"{url}/codex/threads/{legacy}").json
    path = f"/workspace/chats/{chat['id']}"
    assert client.post(path + "/messages", json={"prompt": "Continue"}).status_code == 202
    result = client.get(path).json
    assert result["codex_thread_id"] == legacy
    assert result["state"] == "idle"
    assert [item["text"] for item in result["messages"]] == ["Question", "Answer", "Continue", "Done"]


def test_auto_sync_checks_revisions_and_keeps_chat_identity(client, desktop):
    url, _, home, thread, legacy, _ = desktop
    chat = client.post(f"{url}/codex/threads/{thread}").json
    path = url + "/codex/sync"
    payload = {"chat_id": chat["id"]}
    first = client.post(path, json=payload).json
    assert first["revision"] == "r1"
    assert first["chat"] == chat
    assert {t["id"] for t in first["threads"]} == {thread, legacy}
    payload["revision"] = first["revision"]
    (home / "skip-history").touch()
    (home / "active").touch()
    unchanged = client.post(path, json=payload).json
    assert "chat" not in unchanged and unchanged["active"]
    (home / "skip-history").unlink()
    assert client.post(f"/workspace/chats/{chat['id']}/messages", json={"prompt": "wait"}).status_code == 409
    (home / "active").unlink()
    (home / "more").touch()
    updated = client.post(path, json=payload).json
    assert updated["revision"] == "r2" and not updated["active"]
    assert updated["chat"]["id"] == chat["id"]
    assert updated["chat"]["messages"][:-1] == chat["messages"]
    assert updated["chat"]["messages"][-1]["text"] == "Extra"
    (home / "archived").touch()
    assert client.post(path, json=payload).json["unavailable"]
    assert client.get(f"/workspace/chats/{chat['id']}").json == updated["chat"]


def test_auto_sync_rejects_different_project(client, desktop):
    url, data, _, thread, *_ = desktop
    chat = client.post(f"{url}/codex/threads/{thread}").json
    other = client.post("/workspace/projects", json=data).json
    response = client.post(f"/workspace/projects/{other['id']}/codex/sync", json={"chat_id": chat["id"]})
    assert response.status_code == 409


@pytest.mark.parametrize("submitted", [True, False])
def test_retry_keeps_desktop_and_local_prompts_in_order(app, client, desktop, submitted):
    url, _, _, _, legacy, _ = desktop
    data = client.post(f"{url}/codex/threads/{legacy}").json
    with app.app_context():
        chat = db.session.get(CodexChat, data["id"])
        chat.state = "failed"
        if not submitted:
            chat.messages.append(ChatMessage(role="user", text="Continue"))
        db.session.commit()
    path = f"/workspace/chats/{data['id']}"
    assert client.post(path + "/messages", json={"retry": True}).status_code == 202
    expected = ["Question", "Answer", "Question" if submitted else "Continue", "Done"]
    assert [item["text"] for item in client.get(path).json["messages"]] == expected


def test_linked_task_starts_desktop_thread(app, client, desktop):
    url, data, _, thread, *_ = desktop
    task = client.post(url + "/tasks", json={"title": "New task"}).json
    result = client.post(f"/workspace/tasks/{task['id']}/run").json
    chat = client.get(f"/workspace/chats/{result['id']}").json
    assert chat["codex_thread_id"] == thread
    assert chat["codex_project_id"] == data["codex_project_id"]
    assert chat["state"] == "idle"
    assert chat["messages"][-1]["text"] == "Done"
    assert client.get("/workspace").json["tasks"][0]["status"] == "review"
    app.config["REDO_CODEX_BIN"] = "/missing"
    assert client.get(url + "/codex/threads").status_code == 503
    assert client.get(f"/workspace/chats/{result['id']}").json == chat
