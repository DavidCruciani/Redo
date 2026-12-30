import subprocess
import sys
from re import search

import pytest

from app import create_app, db
from app.chat_runner import _finish_turn, _run_turn
from app.db_class.workspace import ChatMessage, CodexChat, Project, Task
from config import config


@pytest.fixture(autouse=True)
def disable_desktop_notifications(monkeypatch):
    monkeypatch.setattr("app.chat_runner.which", lambda _command: None)


def test_chat_followup_can_refresh_a_lost_csrf_session(monkeypatch, tmp_path):
    database_uri = f"sqlite:///{tmp_path / 'sessions.sqlite'}"
    monkeypatch.setenv("FLASKENV", "development")
    monkeypatch.setattr(config["development"], "SQLALCHEMY_DATABASE_URI", database_uri)
    monkeypatch.setattr("app.workspace.launch_turn", lambda *args: None)
    app = create_app()
    app.config["REDO_CODEX_BIN"] = sys.executable
    with app.app_context():
        db.create_all()

    client = app.test_client()
    home = client.get("/")
    page_token = search(r'name="csrf-token" content="([^"]+)"', home.text)[1]
    headers = {"X-CSRFToken": page_token}
    client.set_cookie("session", "another-local-app")
    project = client.post("/workspace/projects", headers=headers, json={
        "name": "Project", "directory": str(tmp_path),
    })
    assert project.status_code == 201
    chat = client.post(f"/workspace/projects/{project.json['id']}/chats", headers=headers, json={"prompt": "First turn"})
    assert chat.status_code == 201
    chat_id = chat.json["id"]
    with app.app_context():
        _finish_turn(chat_id, None, None, "")

    chat_url = f"/workspace/chats/{chat_id}"
    followup = {"prompt": "Follow-up"}
    client.delete_cookie(app.config["SESSION_COOKIE_NAME"])
    rejected = client.post(chat_url + "/messages", headers=headers, json=followup)
    assert rejected.status_code == 400
    assert rejected.json["code"] == "csrf_failed"
    assert client.get("/workspace/csrf-token", base_url="http://example.test").status_code == 403

    refreshed = client.get("/workspace/csrf-token")
    assert refreshed.status_code == 200
    assert refreshed.cache_control.no_store
    headers["X-CSRFToken"] = refreshed.json["csrf_token"]
    assert client.post(chat_url + "/messages", headers=headers, json=followup).status_code == 202
    messages = client.get(chat_url).json["messages"]
    assert [message["text"] for message in messages] == ["First turn", followup["prompt"]]


def test_folder_browser_navigates_and_saves_a_local_directory(client, tmp_path):
    child = tmp_path / "My project "
    child.mkdir()
    (tmp_path / ".hidden").mkdir()
    (tmp_path / "notes.txt").write_text("Local notes")
    (child / "src").mkdir()

    response = client.get("/workspace/folders", query_string={"path": str(tmp_path)})
    assert response.status_code == 200
    directory = response.get_json()
    assert directory["parent"] == str(tmp_path.parent)
    assert directory["breadcrumbs"][-1]["path"] == str(tmp_path)
    assert directory["folders"] == [{"name": child.name, "path": str(child)}]
    assert client.get("/workspace/folders", query_string={"path": str(tmp_path / "notes.txt")}).status_code == 400

    visible = client.get("/workspace/folders", query_string={"path": str(tmp_path), "hidden": "1"}).get_json()
    assert [entry["name"] for entry in visible["folders"]] == [".hidden", child.name]
    nested = client.get("/workspace/folders", query_string={"path": directory["folders"][0]["path"]}).get_json()
    assert nested["parent"] == str(tmp_path)
    assert nested["folders"] == [{"name": "src", "path": str(child / "src")}]

    project = client.post("/workspace/projects", json={"name": "Project", "directory": nested["path"]})
    assert project.status_code == 201
    assert project.get_json()["directory"] == str(child)


def test_task_responses_include_only_tasks_with_assistant_replies_across_projects(app, client):
    response_url = "/workspace?view=responses"
    assert client.get(response_url).json["response_groups"] == []

    with app.app_context():
        zulu, alpha, empty = Project(name="Zulu"), Project(name="alpha"), Project(name="Empty")
        db.session.add_all([zulu, alpha, empty])
        db.session.flush()

        def chat(project, title, *messages):
            return CodexChat(project_id=project.id, title=title, messages=[
                ChatMessage(role=role, text=text) for role, text in messages
            ])

        answered = chat(alpha, "Conversation", ("user", "Please review"),
                        ("assistant", "Looks good"), ("assistant", "One more thing"))
        closed = chat(zulu, "Closed conversation", ("assistant", "Finished"))
        waiting = chat(empty, "Waiting", ("user", "Can you help?"), ("assistant", " \t\n"))
        db.session.add_all([
            Task(project_id=alpha.id, title="Review notes", chat=answered),
            Task(project_id=zulu.id, title="Archived task", status="closed", chat=closed),
            Task(project_id=empty.id, title="Waiting for a reply", status="review", chat=waiting),
            Task(project_id=alpha.id, title="No linked chat"),
            chat(empty, "Standalone chat", ("assistant", "An unlinked reply")),
        ])
        db.session.flush()
        waiting_project_id, answered_chat_id = empty.id, answered.id
        db.session.commit()

    state = client.get(f"{response_url}&project={waiting_project_id}").json
    assert state["project"]["id"] == waiting_project_id
    groups = state["response_groups"]
    assert [group["project"]["name"] for group in groups] == ["alpha", "Zulu"]
    assert [[task["title"] for task in group["tasks"]] for group in groups] == [["Review notes"], ["Archived task"]]
    assert groups[0]["tasks"][0]["chat_id"] == answered_chat_id
    assert groups[1]["tasks"][0]["status"] == "closed"
    assert client.get("/responses").status_code == 200


def test_bulk_tasks_keep_input_order_and_skip_checked_items(client):
    project = client.post("/workspace/projects", json={"name": "Project"}).json
    tasks_url = f"/workspace/projects/{project['id']}/tasks"
    client.post(tasks_url, json={"title": "Existing"})
    text = (
        "  Plain title  \r\n\r\n"
        "- [ ] Add title on tasks notes collapse part even if it is open\r\n"
        "- [x] move task on multiple page is not possible\r\n"
        "  * [X] Also done\n\\- [ ] Escaped bullet\n\\- [x] Done\n"
        "- [ ]\n- Ordinary bullet\nKeep [x] inside a title\n"
        "- [ ] " + "a" * 160
    )
    response = client.post(tasks_url + "/bulk", json={"text": text})
    assert response.status_code == 201
    assert response.json == {"added": 6, "skipped": 3}
    tasks = client.get(f"/workspace?project={project['id']}").json["tasks"]
    assert [task["title"] for task in tasks] == [
        "Plain title", "Add title on tasks notes collapse part even if it is open",
        "Escaped bullet", "Ordinary bullet", "Keep [x] inside a title", "a" * 160, "Existing",
    ]
    assert all(task["status"] == "created" and task["chat_id"] is None for task in tasks)


def test_bulk_tasks_validate_all_lines_before_saving(client):
    project = client.post("/workspace/projects", json={"name": "Project"}).json
    url = f"/workspace/projects/{project['id']}/tasks/bulk"
    checked = client.post(url, json={"text": "- [x] Done\n\n- [X] Also done"})
    assert checked.status_code == 400
    assert "No tasks to add" in checked.json["error"]
    invalid = client.post(url, json={"text": "\nValid\n- [ ] " + "a" * 161})
    assert invalid.status_code == 400
    assert "Line 3" in invalid.json["error"]
    assert client.get(f"/workspace?project={project['id']}").json["tasks"] == []


def test_task_run_reuses_its_chat_and_preserves_a_manual_close(app, client, monkeypatch, tmp_path):
    app.config["REDO_CODEX_BIN"] = sys.executable
    turns = []
    monkeypatch.setattr("app.workspace.launch_turn", lambda *args: turns.append(args))
    project = client.post("/workspace/projects", json={
        "name": "Project", "directory": str(tmp_path),
    }).get_json()
    tasks_path = f"/workspace/projects/{project['id']}/tasks"
    task = client.post(tasks_path, json={"title": "Write the README", "description": "Include setup instructions."}).get_json()
    task_path = f"/workspace/tasks/{task['id']}"

    first_run = client.post(task_path + "/run")
    second_run = client.post(task_path + "/run")
    assert first_run.status_code == 201
    assert second_run.status_code == 200
    chat_id = first_run.get_json()["id"]
    assert second_run.get_json()["id"] == chat_id
    assert len(turns) == 1
    assert turns[0][2] == "Write the README\n\nInclude setup instructions."

    state_url = f"/workspace?project={project['id']}"
    running_task = client.get(state_url).get_json()["tasks"][0]
    assert running_task["status"] == "ongoing"
    assert running_task["updated_at"] > task["updated_at"]

    with app.app_context():
        _finish_turn(chat_id, task["id"], "created", "")

    reviewed_task = client.get(state_url).get_json()["tasks"][0]
    assert reviewed_task["status"] == "review"
    assert reviewed_task["updated_at"] > running_task["updated_at"]
    assert client.post(f"/workspace/chats/{chat_id}/messages", json={"prompt": "Add usage examples."}).status_code == 202
    client.patch(task_path, json={"status": "closed"})
    with app.app_context():
        _finish_turn(chat_id, task["id"], "review", "")
    saved_task = client.get(state_url).get_json()["tasks"][0]
    assert saved_task["chat_id"] == chat_id
    assert saved_task["status"] == "closed"


def test_task_turns_notify_the_desktop_when_they_finish(app, client, monkeypatch, tmp_path):
    app.config["REDO_CODEX_BIN"] = sys.executable
    monkeypatch.setattr("app.workspace.launch_turn", lambda *args: None)
    monkeypatch.setattr("app.chat_runner.which", lambda command: "/usr/bin/" + command)
    notifications = []

    def send_notification(command, **_kwargs):
        notifications.append(command[3:])
        if command[3] == "Codex finished a task":
            raise OSError("Desktop notification service is unavailable")

    monkeypatch.setattr("app.chat_runner.subprocess.run", send_notification)
    project_id = client.post("/workspace/projects", json={"name": "Project", "directory": str(tmp_path)}).json["id"]
    task_id = client.post(f"/workspace/projects/{project_id}/tasks", json={"title": "Review <docs> & examples"}).json["id"]
    run_url = f"/workspace/tasks/{task_id}/run"
    chat_id = client.post(run_url).json["id"]
    chat_url = f"/workspace/chats/{chat_id}"
    assert client.post(run_url).status_code == 200
    assert notifications == []

    with app.app_context():
        _finish_turn(chat_id, task_id, "created", "Provider failed")
    assert notifications == [["Codex task failed", "Review &lt;docs&gt; &amp; examples"]]
    assert client.get(chat_url).json["state"] == "failed"

    assert client.post(chat_url + "/messages", json={"retry": True}).status_code == 202
    with app.app_context():
        _finish_turn(chat_id, task_id, "created", "")
    assert notifications[-1] == ["Codex finished a task", "Review &lt;docs&gt; &amp; examples"]
    assert len(notifications) == 2
    assert client.get(chat_url).json["state"] == "idle"
    assert client.get(f"/workspace?project={project_id}").json["tasks"][0]["status"] == "review"


def test_unread_task_results_accumulate_across_projects_and_acknowledge_one_version(app, client, monkeypatch, tmp_path):
    app.config["REDO_CODEX_BIN"] = sys.executable
    monkeypatch.setattr("app.workspace.launch_turn", lambda *args: None)
    unread_url = "/workspace/task-completions"

    def run_task(project_name):
        project = client.post("/workspace/projects", json={"name": project_name, "directory": str(tmp_path)}).json
        task = client.post(f"/workspace/projects/{project['id']}/tasks", json={"title": "Review the docs"}).json
        chat = client.post(f"/workspace/tasks/{task['id']}/run").json
        return project["id"], task["id"], chat["id"]

    first_project, first_task, first_chat = run_task("First project")
    second_project, second_task, second_chat = run_task("Second project")
    assert client.get(unread_url).json == []

    with app.app_context():
        _finish_turn(first_chat, first_task, "created", "Provider failed")
        _finish_turn(second_chat, second_task, "created", "")
    assert {(item["chat_id"], item["project_id"]) for item in client.get(unread_url).json} == {
        (first_chat, first_project), (second_chat, second_project),
    }

    chat_url = f"/workspace/chats/{first_chat}"
    old_completion = client.get(chat_url).json["unread_completion_id"]
    assert client.post(chat_url + "/messages", json={"retry": True}).status_code == 202
    with app.app_context():
        _finish_turn(first_chat, first_task, "created", "")
    new_completion = client.get(chat_url).json["unread_completion_id"]
    assert new_completion and new_completion != old_completion

    seen_url = chat_url + "/completion/seen"
    assert len(client.post(seen_url, json={"completion_id": old_completion}).json) == 2
    other_result = [{"chat_id": second_chat, "project_id": second_project}]
    assert client.post(seen_url, json={"completion_id": new_completion}).json == other_result
    assert client.post(seen_url, json={"completion_id": new_completion}).json == other_result
    assert client.get(chat_url).json["unread_completion_id"] is None


def test_task_details_dates_track_edits_but_not_noop_saves(client):
    project = client.post("/workspace/projects", json={"name": "Task metadata"}).get_json()
    task = client.post(f"/workspace/projects/{project['id']}/tasks", json={"title": "Original title"}).get_json()
    assert task["created_at"] == task["updated_at"]

    url = f"/workspace/tasks/{task['id']}"
    saved = client.patch(url, json={"title": "Edited title", "description": "More context"}).get_json()
    assert saved["created_at"] == task["created_at"]
    assert saved["updated_at"] > task["updated_at"]

    noop = client.patch(url, json={"title": saved["title"], "status": saved["status"]}).get_json()
    assert noop["updated_at"] == saved["updated_at"]


def test_deleting_task_leaves_its_running_chat_and_rejects_stale_requests(app, client, monkeypatch, tmp_path):
    app.config["REDO_CODEX_BIN"] = sys.executable
    monkeypatch.setattr("app.workspace.launch_turn", lambda *args: None)
    project = client.post("/workspace/projects", json={"name": "Deletion", "directory": str(tmp_path)}).json
    project_id = project["id"]
    tasks_url = f"/workspace/projects/{project_id}/tasks"
    task = client.post(tasks_url, json={"title": "Remove this task"}).json
    task_url = f"/workspace/tasks/{task['id']}"
    chat_id = client.post(task_url + "/run").json["id"]

    creation = {"created_at": task["created_at"]}
    assert client.delete(task_url, query_string=creation).json == {"deleted": True}
    assert client.delete(task_url, query_string=creation).json == {"deleted": True}
    state_url = f"/workspace?project={project_id}"
    assert client.get(state_url).json["tasks"] == []

    with app.app_context():
        _finish_turn(chat_id, task["id"], "created", "")
    chat = client.get(f"/workspace/chats/{chat_id}").json
    assert chat["task_id"] is None
    assert chat["state"] == "idle"
    assert chat["messages"][-1]["text"] == task["title"]

    replacement = client.post(tasks_url, json={"title": "Keep this task"}).json
    stale = client.delete(f"/workspace/tasks/{replacement['id']}", query_string=creation)
    assert stale.status_code == 409
    assert client.get(state_url).json["tasks"] == [replacement]


def run_turn_inline(app, monkeypatch):
    # Execute the worker in this test's database transaction.
    monkeypatch.setattr("app.workspace.launch_turn", lambda *args: _run_turn(app, *args))


def set_provider(client, provider, efforts=None, **models):
    settings = {
        "provider": provider, "models": models, "ollama_url": "http://127.0.0.1:11434",
    }
    if efforts is not None:
        settings["efforts"] = efforts
    response = client.patch("/workspace/llm/settings", json=settings)
    assert response.status_code == 200
    return response.get_json()


def test_ollama_task_keeps_model_and_history_after_default_changes(app, client, monkeypatch):
    run_turn_inline(app, monkeypatch)
    requests_sent = []

    class OllamaReply:
        ok = True
        status_code = 200

        def json(self):
            return {"done": True, "message": {"role": "assistant", "content": "Ollama reply"}}

    def post(url, **options):
        requests_sent.append((url, options["json"]))
        return OllamaReply()

    monkeypatch.setattr("app.chat_runner.requests.post", post)
    saved = set_provider(client, "ollama", efforts={"ollama": False}, ollama="example:local")
    assert saved["efforts"]["ollama"] is False
    project = client.post("/workspace/projects", json={"name": "Text tasks"}).get_json()
    task = client.post(f"/workspace/projects/{project['id']}/tasks", json={"title": "Explain the design"}).get_json()
    run = client.post(f"/workspace/tasks/{task['id']}/run")
    assert run.status_code == 201
    chat_url = f"/workspace/chats/{run.get_json()['id']}"
    set_provider(client, "claude", ollama="different:local", claude="sonnet")

    assert client.post(chat_url + "/messages", json={"prompt": "And the trade-offs?"}).status_code == 202
    assert requests_sent[-1] == ("http://127.0.0.1:11434/api/chat", {
        "model": "example:local", "stream": False, "think": False,
        "messages": [
            {"role": "user", "content": "Explain the design"},
            {"role": "assistant", "content": "Ollama reply"},
            {"role": "user", "content": "And the trade-offs?"},
        ],
    })
    chat = client.get(chat_url).get_json()
    assert (chat["provider"], chat["model"], chat["state"]) == ("ollama", "example:local", "idle")
    assert chat["effort"] is False
    assert chat["messages"][-1]["text"] == "Ollama reply"
    assert client.get(f"/workspace?project={project['id']}").json["tasks"][0]["status"] == "review"


def test_claude_code_resumes_its_session(app, client, monkeypatch, tmp_path):
    run_turn_inline(app, monkeypatch)
    cli = tmp_path / "claude-fixture"
    cli.write_text(f"""#!{sys.executable}
import json
import sys

session = "11111111-2222-4333-8444-555555555555"
args = sys.argv[1:]
assert "--print" in args and "--model=sonnet" in args and "--effort=high" in args
prompt = sys.stdin.read()
if prompt == "Second turn":
    assert args[args.index("--resume") + 1] == session
else:
    assert prompt == "First turn" and "--resume" not in args
print(json.dumps({{"type": "system", "subtype": "init", "session_id": session}}))
print(json.dumps({{"type": "result", "subtype": "success", "session_id": session, "result": prompt + " answered"}}))
""")
    cli.chmod(0o700)
    app.config["REDO_CLAUDE_BIN"] = str(cli)
    set_provider(client, "claude", efforts={"claude": "high"}, claude="sonnet")
    project = client.post("/workspace/projects", json={"name": "Claude project", "directory": str(tmp_path)}).get_json()
    run = client.post(f"/workspace/projects/{project['id']}/chats", json={"prompt": "First turn"})
    assert run.status_code == 201
    chat_url = f"/workspace/chats/{run.get_json()['id']}"
    assert client.post(chat_url + "/messages", json={"prompt": "Second turn"}).status_code == 202

    chat = client.get(chat_url).get_json()
    assert (chat["provider"], chat["model"], chat["state"]) == ("claude", "sonnet", "idle")
    assert chat["effort"] == "high"
    assert [message["text"] for message in chat["messages"] if message["role"] == "assistant"] == [
        "First turn answered", "Second turn answered",
    ]


def test_codex_effort_is_passed_as_a_cli_config_override(app, client, monkeypatch, tmp_path):
    run_turn_inline(app, monkeypatch)
    cli = tmp_path / "codex-fixture"
    cli.write_text(f"""#!{sys.executable}
import json
import sys

args = sys.argv[1:]
assert args[args.index("-c") + 1] == 'model_reasoning_effort="xhigh"'
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "Done"}}}}))
print(json.dumps({{"type": "turn.completed"}}))
""")
    cli.chmod(0o700)
    app.config["REDO_CODEX_BIN"] = str(cli)
    set_provider(client, "codex", efforts={"codex": "xhigh"})
    project = client.post("/workspace/projects", json={"name": "Codex", "directory": str(tmp_path)}).get_json()
    run = client.post(f"/workspace/projects/{project['id']}/chats", json={"prompt": "Run with effort"})
    assert run.status_code == 201
    chat = client.get(f"/workspace/chats/{run.json['id']}").json
    assert chat["state"] == "idle"
    assert chat["effort"] == "xhigh"
    assert chat["messages"][-1]["text"] == "Done"


def test_chat_saves_diffs_by_turn_without_attributing_preexisting_edits(app, client, monkeypatch, tmp_path):
    run_turn_inline(app, monkeypatch)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    source = project_dir / "source.txt"
    source.write_text("original\nold answer\n")
    (project_dir / "obsolete.txt").write_text("old file\n")
    (project_dir / ".gitignore").write_text("ignored.txt\n")
    subprocess.run(["git", "init"], cwd=project_dir, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=project_dir, check=True, capture_output=True)
    source.write_text("preexisting edit\nold answer\n")

    cli = tmp_path / "codex-fixture"
    cli.write_text(f"""#!{sys.executable}
import json
from pathlib import Path
import sys

prompt = sys.stdin.read()
if prompt == "First turn":
    Path("source.txt").write_text("preexisting edit\\nnew answer\\n")
    Path("a new file.txt").write_text("new file\\n")
    Path("obsolete.txt").unlink()
    Path("ignored.txt").write_text("ignored\\n")
    for text in ("Making changes", "First turn finished"):
        print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": text}}}}))
elif prompt == "Second turn":
    Path("source.txt").write_text("preexisting edit\\nsecond answer\\n")
print(json.dumps({{"type": "turn.completed"}}))
""")
    cli.chmod(0o700)
    app.config["REDO_CODEX_BIN"] = str(cli)
    project = client.post("/workspace/projects", json={"name": "Diffs", "directory": str(project_dir)}).json
    response = client.post(f"/workspace/projects/{project['id']}/chats", json={"prompt": "First turn"})
    assert response.status_code == 201
    url = f"/workspace/chats/{response.json['id']}"
    chat = client.get(url).json
    first, = chat["change_sets"]
    assert chat["messages"][-1]["text"] == "First turn finished"
    assert first["message_id"] == chat["messages"][-1]["id"]
    assert not first["limited"]
    files = {file["path"]: file for file in first["files"]}
    assert {path: file["kind"] for path, file in files.items()} == {
        "a new file.txt": "added", "obsolete.txt": "deleted", "source.txt": "modified",
    }
    assert "patch" not in files["source.txt"]
    patch_url = f"{url}/changes/{files['source.txt']['id']}"
    patch = client.get(patch_url).json["patch"]
    assert patch.endswith(" preexisting edit\n-old answer\n+new answer")
    assert client.get(f"/workspace/chats/900/changes/{files['source.txt']['id']}").status_code == 404

    response = client.post(url + "/messages", json={"prompt": "Second turn"})
    assert response.status_code == 202
    chat = client.get(url).json
    latest, earlier = chat["change_sets"]
    assert earlier == first
    assert chat["messages"][-1]["text"] == "Second turn"
    assert latest["message_id"] == chat["messages"][-1]["id"]
    assert len(latest["files"]) == 1
    second_patch = client.get(f"{url}/changes/{latest['files'][0]['id']}").json["patch"]
    assert second_patch.endswith("-new answer\n+second answer")
    assert client.get(patch_url).json["patch"] == patch

    assert client.post(url + "/messages", json={"prompt": "No changes"}).status_code == 202
    assert client.get(url).json["change_sets"] == [latest, earlier]
