"""Run provider turns and persist messages and resumable session IDs."""

import json
import os
import subprocess
from html import escape
from shutil import which
from tempfile import TemporaryFile
from threading import Thread, Timer
from uuid import UUID, uuid4

import requests
from flask import current_app
from sqlalchemy import select, update

from . import db
from .db_class.workspace import ChatChangeSet, ChatFileChange, ChatMessage, CodexChat, Task, utc_now
from .file_changes import compare, snapshot
from .llm import PROVIDERS, codex_server, kill_process_group, ollama_result


def launch_turn(chat_id, executable, prompt, task_id, previous_status, ollama_url=None):
    app = current_app._get_current_object()
    worker = Thread(
        target=_run_turn,
        args=(app, chat_id, executable, prompt, task_id, previous_status, ollama_url),
        daemon=False,
        name=f"redo-chat-{chat_id}",
    )
    try:
        worker.start()
    except RuntimeError:
        app.logger.exception("Could not start worker for chat %s", chat_id)
        _finish_turn(chat_id, task_id, previous_status, "Could not start this turn. Try again.")


def _run_turn(app, chat_id, executable, prompt, task_id, previous_status, ollama_url):
    with app.app_context():
        chat = db.session.get(CodexChat, chat_id)
        provider_name = PROVIDERS[chat.provider]
        directory = chat.directory if chat.provider != "ollama" else ""
        before = None
        try:
            if directory:
                try:
                    before = snapshot(directory)
                except (OSError, RuntimeError):
                    app.logger.warning("Could not capture initial files for chat %s", chat_id, exc_info=True)
            if chat.provider == "ollama":
                error = _run_ollama(chat, ollama_url)
            elif chat.provider == "codex" and chat.codex_project_id:
                error = _run_desktop(chat, executable, prompt)
            else:
                error = _run_cli(chat, executable, prompt)
        except Exception:
            db.session.rollback()
            app.logger.exception("%s turn failed for chat %s", provider_name, chat_id)
            error = f"Redo could not complete the {provider_name} turn. Check its setup and try again."
        if directory:
            _save_changes(chat_id, directory, before)
        _finish_turn(chat_id, task_id, previous_status, error)


def _save_changes(chat_id, directory, before):
    changes, limited = [], True
    if before is not None:
        try:
            changes, limited = compare(before, snapshot(directory))
        except (OSError, RuntimeError):
            current_app.logger.warning("Could not capture final files for chat %s", chat_id, exc_info=True)
    if changes or limited:
        message_id = db.session.scalar(
            select(ChatMessage.id).where(ChatMessage.chat_id == chat_id)
            .order_by(ChatMessage.id.desc()).limit(1)
        )
        db.session.add(ChatChangeSet(
            chat_id=chat_id, message_id=message_id, limited=limited,
            files=[ChatFileChange(**change) for change in changes],
        ))


def _run_ollama(chat, base_url):
    chat_id = chat.id
    payload = {
        "model": chat.model,
        "messages": [{"role": message.role, "content": message.text} for message in chat.messages],
        "stream": False,
    }
    if chat.effort is not None:
        payload["think"] = chat.effort
    db.session.remove()
    try:
        response = requests.post(
            f"{base_url}/api/chat", json=payload,
            timeout=(5, current_app.config["REDO_LLM_TIMEOUT"]), allow_redirects=False,
        )
    except requests.Timeout:
        return "Ollama reached the turn time limit. Try again."
    except requests.RequestException:
        return "Couldn’t reach Ollama. Check the server URL and make sure Ollama is running."
    data, error = ollama_result(response)
    if error:
        return error
    message = data.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if data.get("done") is not True or not isinstance(content, str) or not content.strip():
        return "Ollama returned no completed reply. Check the model and try again."
    db.session.add(ChatMessage(chat_id=chat_id, role="assistant", text=content, ollama_url=base_url))
    return ""


def _run_desktop(chat, executable, prompt):
    chat_id, title, directory = chat.id, chat.title, chat.directory
    thread_id, project_id, effort = chat.session_id, chat.codex_project_id, chat.effort
    options = {"cwd": directory, "approvalPolicy": "never", "sandbox": "workspace-write"}
    if chat.model:
        options["model"] = chat.model
    db.session.remove()
    try:
        with codex_server(executable, current_app.config["REDO_LLM_TIMEOUT"], directory, shared=True) as server:
            if thread_id:
                result = server.request("thread/resume", {
                    **options, "threadId": thread_id, "excludeTurns": True,
                })
                if result["thread"]["id"] != thread_id:
                    return "Codex could not resume the linked chat."
                if (result["thread"].get("status") or {}).get("type") == "active":
                    return "ChatGPT is already working on this chat. Wait for it to finish."
                if result.get("sandbox", {}).get("type") in ("dangerFullAccess", "externalSandbox"):
                    return "Codex could not apply Redo’s workspace sandbox to this chat."
            else:
                result = server.request("thread/start", {**options, "projectId": project_id})
                if result["thread"].get("projectId") != project_id:
                    return "Codex could not assign the chat. Check the ChatGPT project link."
                thread_id = str(UUID(result["thread"]["id"]))
                _record_session(chat_id, thread_id)
                server.request("thread/name/set", {"threadId": thread_id, "name": title})

            params = {"threadId": thread_id, "input": [{"type": "text", "text": prompt}]}
            if effort is not None:
                params["effort"] = effort
            turn_id = server.request("turn/start", params)["turn"]["id"]
            while True:
                try:
                    event = server.event()
                except TimeoutError:
                    # The shared service outlives this connection. Stop only our turn.
                    server.send({"id": "interrupt", "method": "turn/interrupt",
                                 "params": {"threadId": thread_id, "turnId": turn_id}})
                    return "Codex reached the turn time limit. Send a follow-up to continue."
                data = event.get("params") or {}
                if data.get("threadId") != thread_id:
                    continue
                if event.get("method") == "item/completed" and data.get("turnId") == turn_id:
                    item = data["item"]
                    if item["type"] == "agentMessage" and item.get("text"):
                        db.session.add(ChatMessage(chat_id=chat_id, role="assistant", text=item["text"]))
                        db.session.commit()
                elif event.get("method") == "turn/completed" and data["turn"]["id"] == turn_id:
                    turn = data["turn"]
                    if turn["status"] == "completed":
                        return ""
                    error = turn.get("error") or {}
                    return (error.get("message") or "Codex stopped before finishing this turn.")[:2000]
    except (OSError, ValueError):
        return "Codex couldn’t complete the linked turn. Check the project, CLI and sign-in, then retry."


def _run_cli(chat, executable, prompt):
    chat_id, directory = chat.id, chat.directory
    provider_name = PROVIDERS[chat.provider]
    if chat.provider == "claude":
        command = [
            executable, "--print", "--output-format", "stream-json", "--verbose",
            "--permission-mode", "acceptEdits",
        ]
        if chat.model:
            command.append(f"--model={chat.model}")
        if chat.effort is not None:
            command.append(f"--effort={chat.effort}")
        if chat.session_id:
            command.extend(["--resume", chat.session_id])
        read_events = _read_claude_events
    else:
        command = [
            executable, "-a", "never", "exec", "--sandbox", "workspace-write",
            "--skip-git-repo-check", "--json",
        ]
        if chat.model:
            command.append(f"--model={chat.model}")
        if chat.effort is not None:
            command.extend(["-c", f"model_reasoning_effort={json.dumps(chat.effort)}"])
        if chat.session_id:
            command.extend(["resume", chat.session_id])
        command.append("-")
        read_events = _read_codex_events

    db.session.remove()
    with TemporaryFile(mode="w+t", encoding="utf-8") as instructions, TemporaryFile() as stderr:
        instructions.write(prompt)
        instructions.seek(0)
        with subprocess.Popen(
            command, cwd=directory, stdin=instructions, stdout=subprocess.PIPE,
            stderr=stderr, encoding="utf-8", errors="replace", start_new_session=True,
        ) as process:
            timed_out = False

            def stop_process():
                nonlocal timed_out
                if process.poll() is None:
                    timed_out = True
                    kill_process_group(process)

            timer = Timer(current_app.config["REDO_LLM_TIMEOUT"], stop_process)
            timer.daemon = True
            timer.start()
            try:
                completed, error = read_events(_json_events(process.stdout), chat_id)
                return_code = process.wait()
            finally:
                timer.cancel()
                if process.poll() is None:
                    kill_process_group(process)

        if timed_out:
            return f"{provider_name} reached the turn time limit. Send a follow-up to continue."
        if return_code == 0 and completed:
            return ""
        stderr.seek(max(0, stderr.seek(0, os.SEEK_END) - 3000))
        diagnostics = stderr.read().decode("utf-8", errors="replace").strip()
        return error or diagnostics[-1000:] or f"{provider_name} exited early. Check its sign-in and try again."


def _json_events(lines):
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            yield event


def _record_session(chat_id, value):
    if not isinstance(value, str):
        return
    try:
        session_id = str(UUID(value))
    except ValueError:
        return
    chat = db.session.get(CodexChat, chat_id)
    chat.session_id = session_id
    db.session.commit()


def _read_codex_events(events, chat_id):
    completed = False
    error = ""
    for event in events:
        event_type = event.get("type")
        if event_type == "thread.started":
            _record_session(chat_id, event.get("thread_id"))
        elif event_type == "item.completed":
            item = event.get("item", {})
            if item.get("type") == "agent_message" and item.get("text"):
                db.session.add(ChatMessage(chat_id=chat_id, role="assistant", text=item["text"]))
                db.session.commit()
        elif event_type == "turn.completed":
            completed = True
        elif event_type == "turn.failed":
            error = event.get("error", {}).get("message", "")[:2000]
        elif event_type == "error" and not error:
            error = event.get("message", "")[:2000]
    return completed, error


def _read_claude_events(events, chat_id):
    completed = False
    error = ""
    for event in events:
        event_type = event.get("type")
        if event_type == "system" and event.get("subtype") == "init":
            _record_session(chat_id, event.get("session_id"))
        elif event_type == "result":
            _record_session(chat_id, event.get("session_id"))
            result = event.get("result")
            if event.get("subtype") == "success" and not event.get("is_error"):
                if isinstance(result, str) and result.strip():
                    db.session.add(ChatMessage(chat_id=chat_id, role="assistant", text=result))
                    db.session.commit()
                    completed = True
                else:
                    error = "Claude Code returned an empty reply."
            else:
                errors = [value for value in (event.get("errors") or []) if isinstance(value, str)]
                error = ("\n".join(errors) or (result if isinstance(result, str) else ""))[:2000]
    return completed, error


def _finish_turn(chat_id, task_id, previous_status, error):
    chat = db.session.get(CodexChat, chat_id)
    chat.state = "failed" if error else "idle"
    chat.error = error
    chat.updated_at = utc_now()
    notification = None
    if task_id is not None:
        chat.unread_completion_id = uuid4().hex
        if not error or previous_status:
            db.session.execute(
                update(Task)
                .where(Task.id == task_id, Task.chat_id == chat_id, Task.status == "ongoing")
                .values(status=(previous_status or "ongoing") if error else "review")
            )
        task = chat.task
        title = task.title if task and task.id == task_id else chat.title
        provider = PROVIDERS[chat.provider]
        summary = f"{provider} task failed" if error else f"{provider} finished a task"
        notification = (summary, title)

    db.session.commit()
    if notification:
        _notify_desktop(*notification)


def _notify_desktop(summary, title):
    notifier = which("notify-send")
    if not notifier:
        return

    body = escape(title.replace("\0", "\ufffd"), quote=False)
    try:
        subprocess.run(
            [notifier, "--app-name=Redo", "--", summary, body],
            check=True, timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        current_app.logger.warning("Could not send the Redo desktop notification.")
