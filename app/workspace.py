import re
from datetime import datetime
from functools import lru_cache
from os import scandir
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

from flask import Blueprint, abort, jsonify, request
from flask_wtf.csrf import CSRFError, generate_csrf
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from werkzeug.exceptions import HTTPException

from . import codex_desktop, db
from .chat_runner import launch_turn
from .followups import suggest_followup
from .db_class.workspace import (
    ChatChangeSet, ChatEffort, ChatFileChange, ChatMessage, ChatModel, CodexChat,
    Project, PROJECT_COLORS, Task, TASK_STATUSES, iso_time, utc_now,
)
from .llm import (
    PROVIDERS, available_models, executable_for, list_ollama_models, llm_settings, ollama_url, settings_data,
    ollama_efforts, valid_effort,
)


workspace_blueprint = Blueprint("workspace", __name__, url_prefix="/workspace")
DIRECTORY_LIMIT = 4096
TASK_TITLE_LIMIT = 160


@workspace_blueprint.before_request
def require_local():
    # A browser must reach this local application directly. Don't trust proxy headers.
    local = {"127.0.0.1", "::1"}
    host = urlsplit(f"//{request.host}").hostname
    if request.remote_addr not in local or host not in local | {"localhost"}:
        abort(403, "Open Redo directly on localhost.")


@workspace_blueprint.errorhandler(HTTPException)
def workspace_error(error):
    return jsonify(error=error.description), error.code


@workspace_blueprint.errorhandler(CSRFError)
def workspace_csrf_error(error):
    return jsonify(error=error.description, code="csrf_failed"), error.code


@workspace_blueprint.get("/csrf-token")
def workspace_csrf_token():
    response = jsonify(csrf_token=generate_csrf())
    response.cache_control.no_store = True
    return response


def _payload():
    data = request.get_json()
    if not isinstance(data, dict):
        abort(400, "Expected a JSON object.")
    return data


def _text(data, key, limit, required=False, trim=True):
    value = data.get(key, "")
    if not isinstance(value, str) or len(value) > limit:
        abort(400, f"{key.capitalize()} must be {limit} characters or fewer.")
    if trim:
        value = value.strip()
    if required and not value:
        abort(400, f"Enter a {key}.")
    return value


def _directory(value):
    if not value:
        abort(400, "Set a local folder in project settings before starting this chat.")
    for candidate in (value, value.strip()):
        try:
            folder = Path(candidate).expanduser()
            if folder.is_absolute() and folder.is_dir():
                return str(folder.resolve())
        except (OSError, ValueError, RuntimeError):
            continue
    abort(400, "Enter the absolute path to an existing local folder.")


@workspace_blueprint.get("/folders")
def browse_folders():
    path = request.args.get("path", "")
    if len(path) > DIRECTORY_LIMIT:
        abort(400, "The folder path is too long.")
    folder = Path(_directory(path or str(Path.home())))
    show_hidden = request.args.get("hidden") == "1"
    children = []
    try:
        with scandir(folder) as entries:
            for entry in entries:
                if not show_hidden and entry.name.startswith("."):
                    continue
                try:
                    if entry.is_dir():
                        children.append({"name": entry.name, "path": entry.path})
                except OSError:
                    continue
    except PermissionError:
        abort(403, "Redo can’t read this folder.")
    except OSError:
        abort(400, "Redo couldn’t open this folder.")

    return jsonify(
        path=str(folder),
        breadcrumbs=[
            {"name": ancestor.name or ancestor.anchor, "path": str(ancestor)}
            for ancestor in (*reversed(folder.parents), folder)
        ],
        parent=str(folder.parent) if folder.parent != folder else None,
        folders=sorted(children, key=lambda child: child["name"].casefold()),
    )


@workspace_blueprint.get("")
def workspace_data():
    projects = db.session.scalars(select(Project).order_by(Project.id)).all()
    project_id = request.args.get("project", type=int)
    project = next((project for project in projects if project.id == project_id), None)
    if project is None and projects:
        project = projects[0]
    tasks, chats = [], []
    if project:
        tasks = db.session.scalars(
            select(Task).where(Task.project_id == project.id).order_by(Task.created_at.desc(), Task.id.desc())
        ).all()
        chats = db.session.scalars(
            select(CodexChat).where(CodexChat.project_id == project.id)
            .order_by(CodexChat.updated_at.desc(), CodexChat.id.desc())
        ).all()
    state = dict(
        projects=[item.as_dict() for item in projects],
        project=project.as_dict() if project else None,
        tasks=[task.as_dict() for task in tasks],
        chats=[chat.as_dict() for chat in chats],
        llm=settings_data(llm_settings()),
    )
    if request.args.get("view") == "responses":
        state["response_groups"] = _task_response_groups()
    return jsonify(state)


def _task_response_groups():
    has_response = select(ChatMessage.id).where(
        ChatMessage.chat_id == CodexChat.id,
        ChatMessage.role == "assistant",
        func.trim(ChatMessage.text, " \t\r\n") != "",
    ).exists()
    rows = db.session.execute(
        select(Project, Task.id, Task.title, Task.status, CodexChat.id, CodexChat.title)
        .join(Task, Task.project_id == Project.id)
        .join(CodexChat, (CodexChat.id == Task.chat_id) & (CodexChat.project_id == Project.id))
        .where(has_response)
        .order_by(func.lower(Project.name), Project.id, CodexChat.updated_at.desc(), Task.id.desc())
    )
    groups = {}
    for project, task_id, title, status, chat_id, chat_title in rows:
        group = groups.setdefault(project.id, {"project": project.as_dict(), "tasks": []})
        group["tasks"].append({
            "id": task_id, "title": title, "status": status,
            "chat_id": chat_id, "chat_title": chat_title,
        })
    return list(groups.values())


@workspace_blueprint.patch("/llm/settings")
def save_llm_settings():
    data = _payload()
    provider = _text(data, "provider", 12)
    if provider not in PROVIDERS:
        abort(400, "Choose Codex, Claude Code, or Ollama.")
    models = data.get("models")
    if not isinstance(models, dict):
        abort(400, "Provide model names keyed by provider.")
    models = {key: _text(models, key, 160) for key in PROVIDERS}
    if provider == "ollama" and not models["ollama"]:
        abort(400, "Choose an Ollama model.")

    settings = llm_settings()
    if "suggest_followups" in data:
        if type(data["suggest_followups"]) is not bool:
            abort(400, "Choose whether to suggest follow-ups.")
        settings.suggest_followups = data["suggest_followups"]
    efforts = data.get("efforts", {})
    if not isinstance(efforts, dict):
        abort(400, "Provide effort levels keyed by provider.")
    selections = {}
    for key, model in models.items():
        existing_effort = settings.effort_for(key) if model == settings.model_for(key) else None
        effort = efforts.get(key, existing_effort)
        if not valid_effort(key, effort):
            abort(400, f"Choose a valid effort level for {PROVIDERS[key]}.")
        selections[key] = {"model": model, "effort": effort}

    settings.provider = provider
    settings.models = selections
    settings.ollama_url = ollama_url(_text(data, "ollama_url", 2048))
    db.session.add(settings)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        abort(409, "Settings changed in another window. Reload and try again.")
    return jsonify(settings_data(settings))


@workspace_blueprint.post("/llm/ollama/models")
def discover_ollama_models():
    base_url = ollama_url(_text(_payload(), "ollama_url", 2048))
    return jsonify(models=list_ollama_models(base_url))


@workspace_blueprint.post("/llm/ollama/efforts")
def discover_ollama_efforts():
    data = _payload()
    base_url = ollama_url(_text(data, "ollama_url", 2048))
    model = _text(data, "model", 160, required=True)
    return jsonify(efforts=ollama_efforts(base_url, model))


@workspace_blueprint.post("/llm/models")
def discover_models():
    data = _payload()
    provider = _text(data, "provider", 12)
    if provider not in PROVIDERS:
        abort(400, "Choose Codex, Claude Code, or Ollama.")
    base_url = ollama_url(_text(data, "ollama_url", 2048)) if provider == "ollama" else None
    models, notice = available_models(provider, base_url)
    return jsonify(models=models, notice=notice)


@workspace_blueprint.post("/projects")
@workspace_blueprint.patch("/projects/<int:project_id>")
def save_project(project_id=None):
    data = _payload()
    name = _text(data, "name", 100, required=True)
    description = _text(data, "description", 300)
    directory = _text(data, "directory", DIRECTORY_LIMIT, trim=False)
    directory = _directory(directory) if directory.strip() else ""
    color = data.get("color", "pine")
    if color not in PROJECT_COLORS:
        abort(400, "Choose a project color.")

    project = Project() if project_id is None else db.get_or_404(Project, project_id)
    if "codex_project_id" in data:
        selected = data["codex_project_id"]
        if selected is not None and selected != project.codex_project_id:
            selected = _text(data, "codex_project_id", 36, required=True)
            with codex_desktop.desktop() as server:
                if not any(item["id"] == selected for item in codex_desktop.projects(server)):
                    abort(400, "Choose an available ChatGPT project.")
        project.codex_project_id = selected
    project.name, project.description, project.directory, project.color = name, description, directory, color
    db.session.add(project)
    db.session.commit()
    return jsonify(project.as_dict()), 201 if project_id is None else 200


@workspace_blueprint.get("/codex/projects")
def desktop_projects():
    with codex_desktop.desktop() as server:
        return jsonify(codex_desktop.projects(server))


def _linked_project(project_id):
    project = db.get_or_404(Project, project_id)
    if not project.codex_project_id:
        abort(409, "Link a ChatGPT project in project settings first.")
    return project


@workspace_blueprint.get("/projects/<int:project_id>/codex/threads")
def desktop_threads(project_id):
    project = _linked_project(project_id)
    with codex_desktop.desktop() as server:
        threads = codex_desktop.threads(server, project.codex_project_id)
    return jsonify(list(threads.values()))


@workspace_blueprint.post("/projects/<int:project_id>/codex/sync")
def sync_desktop(project_id):
    data = _payload()
    linked_id = _linked_project(project_id).codex_project_id
    chat_id = data.get("chat_id")
    if type(chat_id) is not int:
        abort(400, "Choose a linked chat.")
    chat = db.get_or_404(CodexChat, chat_id)
    if (chat.project_id != project_id or chat.codex_project_id != linked_id
            or chat.provider != "codex" or not chat.session_id):
        abort(409, "This chat is no longer linked to that project.")
    thread_id = chat.session_id
    with codex_desktop.desktop() as server:
        threads = codex_desktop.threads(server, linked_id)
        result = {"threads": list(threads.values())}
        thread = threads.get(thread_id)
        if not thread:
            return jsonify(**result, unavailable=True)
        if chat.state == "running":
            return jsonify(**result, chat=chat.as_dict(include_messages=True))
        # An item revision catches multiple replies in the same second. Read it
        # before fetching history so a concurrent append triggers another sync.
        page = server.request("thread/turns/list", {
            "threadId": thread_id, "limit": 1, "itemsView": "notLoaded",
        })
        revision = page.get("itemsRevision")
        result.update(revision=revision, active=thread["active"])
        if revision and revision == data.get("revision") and chat.title == thread["title"]:
            return jsonify(result)
        history = list(codex_desktop.messages(server, thread_id))
    db.session.expire_all()
    saved = _save_desktop_thread(project_id, linked_id, thread, history)
    return jsonify(**result, chat=saved.as_dict(include_messages=True))


def _desktop_history(linked_id, thread_id):
    with codex_desktop.desktop() as server:
        thread = codex_desktop.threads(server, linked_id, thread_id).get(thread_id)
        if not thread:
            abort(404, "This chat is no longer available in the linked ChatGPT project.")
        return thread, list(codex_desktop.messages(server, thread_id))


@workspace_blueprint.post("/projects/<int:project_id>/codex/threads/<uuid:thread_id>")
def open_desktop_thread(project_id, thread_id):
    linked_id = _linked_project(project_id).codex_project_id
    thread_id = str(thread_id)
    thread, history = _desktop_history(linked_id, thread_id)
    chat = _save_desktop_thread(project_id, linked_id, thread, history)
    result = chat.as_dict(include_messages=True)
    if thread["active"]:
        result["desktop_active"] = True
    return jsonify(result)


def _save_desktop_thread(project_id, linked_id, thread, history):
    thread_id = thread["id"]
    # Serialize concurrent opens in SQLite and recheck the link after the CLI calls.
    claim = db.session.execute(
        update(Project).where(Project.id == project_id, Project.codex_project_id == linked_id)
        .values(codex_project_id=linked_id)
    )
    if not claim.rowcount:
        abort(409, "The project link changed. Refresh and try again.")
    chat = next((item for item in db.session.scalars(
        select(CodexChat).where(CodexChat.project_id == project_id, CodexChat.session_id == thread_id)
    ) if item.provider == "codex"), None)
    if chat is None:
        effort = thread["effort"]
        chat = CodexChat(
            project_id=project_id, directory=thread["directory"], session_id=thread_id,
            llm=ChatModel(provider="codex", model=thread["model"],
                          reasoning=ChatEffort(value=effort) if effort else None),
        )
    elif chat.state == "running":
        abort(409, "Wait for the current Redo turn to finish.")

    # Keep local message IDs intact for tasks, unread results and file diffs.
    existing = [(message.role, message.text) for message in chat.messages]
    if existing != history[:len(existing)]:
        abort(409, "The chat histories differ. Redo kept its copy. Open ChatGPT to see the latest messages.")
    chat.messages.extend(ChatMessage(role=role, text=text) for role, text in history[len(existing):])
    chat.codex_project_id = linked_id
    chat.title = thread["title"]
    chat.updated_at = datetime.fromisoformat(thread["updated_at"]).replace(tzinfo=None)
    db.session.add(chat)
    db.session.commit()
    return chat


@workspace_blueprint.post("/projects/<int:project_id>/tasks")
def create_task(project_id):
    db.get_or_404(Project, project_id)
    data = _payload()
    task = Task(
        project_id=project_id, title=_text(data, "title", TASK_TITLE_LIMIT, required=True),
        description=_text(data, "description", 16000),
    )
    _apply_task_fields(task, data)
    db.session.add(task)
    _commit_task()
    return jsonify(task.as_dict()), 201


@workspace_blueprint.post("/projects/<int:project_id>/tasks/bulk")
def create_tasks(project_id):
    db.get_or_404(Project, project_id)
    text = _text(_payload(), "text", 160000, trim=False)
    titles = []
    skipped = 0
    for number, line in enumerate(text.splitlines(), start=1):
        title = re.sub(r"^\\?[-*+](?:\s+|$)", "", line.strip())
        checkbox = re.match(r"^\[([ xX])\]\s*", title)
        if checkbox:
            if checkbox[1].lower() == "x":
                skipped += 1
                continue
            title = title[checkbox.end():]
        if not title:
            continue
        if len(title) > TASK_TITLE_LIMIT:
            abort(400, f"Line {number} exceeds {TASK_TITLE_LIMIT} characters. Shorten it and try again.")
        titles.append(title)

    if not titles:
        abort(400, "No tasks to add. Enter a title or an unchecked item.")

    # The workspace displays the newest tasks first.
    db.session.add_all(Task(project_id=project_id, title=title) for title in reversed(titles))
    db.session.commit()
    return jsonify(added=len(titles), skipped=skipped), 201


@workspace_blueprint.patch("/tasks/<int:task_id>")
def edit_task(task_id):
    task = db.get_or_404(Task, task_id)
    data = _payload()
    if "title" in data:
        task.title = _text(data, "title", TASK_TITLE_LIMIT, required=True)
    if "description" in data:
        task.description = _text(data, "description", 16000)
    _apply_task_fields(task, data)
    _commit_task()
    return jsonify(task.as_dict())


@workspace_blueprint.delete("/tasks/<int:task_id>")
def delete_task(task_id):
    statement = delete(Task).where(Task.id == task_id)
    expected_creation = request.args.get("created_at")
    if expected_creation is not None:
        # Match the stored timestamp exactly, including dates from before the schema update.
        stored_timestamp = Task.created_at.cast(db.String)
        task = db.session.execute(
            select(Task.created_at, stored_timestamp.label("stored_timestamp")).where(Task.id == task_id)
        ).one_or_none()
        if task is None:
            return jsonify(deleted=True)
        created_at, stored_value = task
        if iso_time(created_at) != expected_creation:
            abort(409, "That task has been replaced. Refresh the project before deleting it.")
        statement = statement.where(stored_timestamp == stored_value)
    db.session.execute(statement)
    db.session.commit()
    return jsonify(deleted=True)


def _apply_task_fields(task, data):
    if "status" in data:
        status = data["status"]
        if status not in TASK_STATUSES:
            abort(400, "Choose a valid task status.")
        task.status = status
    if "chat_id" in data:
        chat_id = data["chat_id"]
        if chat_id is not None:
            if type(chat_id) is not int:
                abort(400, "Choose a chat from this project.")
            chat = db.session.get(CodexChat, chat_id)
            if chat is None or chat.project_id != task.project_id:
                abort(400, "Choose a chat from this project.")
        task.chat_id = chat_id


def _commit_task():
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        abort(409, "That chat is already linked to another task.")


@workspace_blueprint.post("/tasks/<int:task_id>/run")
def run_task(task_id):
    task = db.get_or_404(Task, task_id)
    if task.chat_id:
        return jsonify(db.session.get(CodexChat, task.chat_id).as_dict()), 200
    prompt = task.title
    if task.description:
        prompt += f"\n\n{task.description}"
    chat = _new_chat(db.session.get(Project, task.project_id), task.title)
    claim = db.session.execute(
        update(Task).where(Task.id == task_id, Task.chat_id.is_(None)).values(chat_id=chat.id)
    )
    if not claim.rowcount:
        db.session.rollback()
        return jsonify(db.get_or_404(Task, task_id).chat.as_dict()), 200
    return _queue_turn(chat, task, prompt, 201)


@workspace_blueprint.post("/projects/<int:project_id>/chats")
def create_chat(project_id):
    project = db.get_or_404(Project, project_id)
    prompt = _text(_payload(), "prompt", 16384, required=True)
    chat = _new_chat(project, prompt.splitlines()[0][:100])
    return _queue_turn(chat, None, prompt, 201)


def _new_chat(project, title):
    settings = llm_settings()
    provider = settings.provider
    effort = settings.effort_for(provider)
    chat = CodexChat(
        project_id=project.id, title=title,
        codex_project_id=project.codex_project_id if provider == "codex" else None,
        directory="" if provider == "ollama" else project.directory,
        llm=ChatModel(
            provider=provider, model=settings.model_for(provider),
            reasoning=ChatEffort(value=effort) if effort is not None else None,
        ),
    )
    db.session.add(chat)
    db.session.flush()
    return chat


@workspace_blueprint.get("/chats/<int:chat_id>")
def read_chat(chat_id):
    return jsonify(db.get_or_404(CodexChat, chat_id).as_dict(include_messages=True))


@lru_cache(maxsize=128)
def _suggestion_lock(message_id):
    return Lock()


@workspace_blueprint.post("/chats/<int:chat_id>/messages/<int:message_id>/suggestion")
def chat_suggestion(chat_id, message_id):
    # Two tabs may open the same reply before the first result is cached.
    with _suggestion_lock(message_id):
        return jsonify(suggestion=_suggestion_for_reply(chat_id, message_id))


def _suggestion_for_reply(chat_id, message_id):
    chat = db.get_or_404(CodexChat, chat_id)
    settings = llm_settings()
    if chat.state != "idle" or not settings.suggest_followups:
        return None
    latest = select(ChatMessage).where(ChatMessage.chat_id == chat_id).order_by(ChatMessage.id.desc())
    message = db.session.scalar(latest.limit(1))
    if (not message or message.id != message_id or message.role != "assistant"
            or not message.text.strip()):
        return None
    if message.suggestion:
        return message.suggestion
    prompt = db.session.scalar(latest.where(ChatMessage.role == "user").limit(1))
    if not prompt:
        return None
    provider, model = chat.provider, chat.model
    base_url = None
    if provider == "ollama":
        base_url = ollama_url(settings.ollama_url)
        # Never automatically send saved replies to a different Ollama server.
        if message.ollama_url != base_url:
            return None
    question, answer = prompt.text, message.text
    db.session.remove()
    suggestion = suggest_followup(provider, model, question, answer, base_url)
    if suggestion:
        db.session.execute(update(ChatMessage).where(ChatMessage.id == message_id).values(suggestion=suggestion))
        db.session.commit()
    return suggestion


@workspace_blueprint.get("/task-completions")
def unread_task_completions():
    chats = db.session.execute(
        select(CodexChat.id, CodexChat.project_id).where(CodexChat.unread_completion_id.is_not(None))
    )
    return jsonify([{"chat_id": chat_id, "project_id": project_id} for chat_id, project_id in chats])


@workspace_blueprint.post("/chats/<int:chat_id>/completion/seen")
def acknowledge_task_completion(chat_id):
    completion_id = _text(_payload(), "completion_id", 32, required=True)
    db.session.execute(
        update(CodexChat)
        .where(CodexChat.id == chat_id, CodexChat.unread_completion_id == completion_id)
        .values(unread_completion_id=None)
    )
    db.session.commit()
    return unread_task_completions()


@workspace_blueprint.get("/chats/<int:chat_id>/changes/<int:file_id>")
def read_file_change(chat_id, file_id):
    file = db.session.scalar(
        select(ChatFileChange).join(ChatChangeSet)
        .where(ChatFileChange.id == file_id, ChatChangeSet.chat_id == chat_id)
    )
    if file is None:
        abort(404, "File change not found.")
    return jsonify(file.as_dict(include_patch=True))


@workspace_blueprint.post("/chats/<int:chat_id>/messages")
def send_message(chat_id):
    chat = db.get_or_404(CodexChat, chat_id)
    if chat.state == "running":
        abort(409, "There’s already a turn running in this chat.")
    if chat.state == "example":
        abort(400, "Start a new chat to run a model in this project.")
    data = _payload()
    reuse_prompt = data.get("retry") is True
    if reuse_prompt:
        if chat.state != "failed":
            abort(409, "Only failed turns can be retried.")
        last_prompt = db.session.scalar(
            select(ChatMessage).where(ChatMessage.chat_id == chat.id, ChatMessage.role == "user")
            .order_by(ChatMessage.id.desc()).limit(1)
        )
        if last_prompt is None:
            abort(400, "Enter a message to continue.")
        prompt = last_prompt.text
    else:
        prompt = _text(data, "prompt", 16384, required=True)
    if (chat.codex_project_id and chat.session_id
            and db.session.get(Project, chat.project_id).codex_project_id == chat.codex_project_id):
        # A user may have continued the thread on desktop while Redo stayed open.
        thread, history = _desktop_history(chat.codex_project_id, chat.session_id)
        if thread["active"]:
            abort(409, "ChatGPT is working on this chat. Wait for it to finish.")
        local = [(message.role, message.text) for message in chat.messages]
        # A retry starts a new desktop turn unless the previous prompt never reached Codex.
        if history == local:
            reuse_prompt = False
        elif not (reuse_prompt and local == history + [("user", prompt)]):
            abort(409, "This chat changed in ChatGPT. Review the latest messages before sending your draft.")
    return _queue_turn(chat, chat.task, prompt, 202, retry=reuse_prompt)


def _prepare_run(chat):
    if chat.provider == "ollama":
        if not chat.model:
            abort(400, "Choose an Ollama model in LLM settings.")
        return None, ollama_url(llm_settings().ollama_url)
    chat.directory = _directory(chat.directory)
    executable = executable_for(chat.provider)
    if not executable:
        if chat.provider == "claude":
            abort(503, "Install Claude Code and run `claude auth login` to start a chat.")
        abort(503, "Install the Codex CLI and sign in with `codex login` to start a chat.")
    return executable, None


def _queue_turn(chat, task, prompt, response_status, retry=False):
    executable, base_url = _prepare_run(chat)
    now = utc_now()
    result = db.session.execute(
        update(CodexChat)
        .where(CodexChat.id == chat.id, CodexChat.state != "running")
        .values(state="running", error="", updated_at=now)
    )
    if not result.rowcount:
        abort(409, "There’s already a turn running in this chat.")

    previous_status = None
    if task and task.status in ("created", "review"):
        advanced = db.session.execute(
            update(Task).where(Task.id == task.id, Task.status == task.status).values(status="ongoing")
            .execution_options(synchronize_session=False)
        )
        if advanced.rowcount:
            previous_status = task.status
    if not retry:
        db.session.add(ChatMessage(chat_id=chat.id, role="user", text=prompt))
    result = chat.as_dict()
    task_id = task.id if task else None
    db.session.commit()
    launch_turn(result["id"], executable, prompt, task_id, previous_status, base_url)
    return jsonify(result), response_status
