"""Provider discovery and settings shared by the workspace and chat runner."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
from shutil import which
import signal
import subprocess
from tempfile import TemporaryDirectory
from threading import Timer
from time import monotonic
from urllib.parse import urlsplit

import requests
from flask import abort, current_app
from websockets.exceptions import WebSocketException
from websockets.sync.client import unix_connect

from . import db
from .db_class.workspace import LLMSettings


PROVIDERS = {"codex": "Codex", "claude": "Claude Code", "ollama": "Ollama"}
CLI_EFFORTS = {
    "codex": ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"),
    "claude": ("low", "medium", "high", "xhigh", "max"),
}
CLAUDE_ALIASES = [
    {"id": name.lower(), "label": name, "efforts": list(CLI_EFFORTS["claude"])}
    for name in ("Sonnet", "Opus", "Haiku", "Fable")
]


def executable_for(provider):
    return which(current_app.config[f"REDO_{provider.upper()}_BIN"])


def llm_settings():
    saved = db.session.get(LLMSettings, 1)
    if saved is not None:
        return saved
    return LLMSettings(
        id=1, provider="codex", models={provider: "" for provider in PROVIDERS},
        ollama_url=current_app.config["REDO_OLLAMA_URL"],
        suggest_followups=True,
    )


def settings_data(settings):
    return {
        "provider": settings.provider,
        "models": {provider: settings.model_for(provider) for provider in PROVIDERS},
        "efforts": {provider: settings.effort_for(provider) for provider in PROVIDERS},
        "ollama_url": settings.ollama_url,
        "suggest_followups": settings.suggest_followups,
        "providers": [
            {
                "id": provider, "label": label,
                "available": None if provider == "ollama" else bool(executable_for(provider)),
                "efforts": list(CLI_EFFORTS.get(provider, ())),
            }
            for provider, label in PROVIDERS.items()
        ],
    }


def ollama_url(value):
    try:
        parts = urlsplit(value)
        if (
            parts.scheme in ("http", "https") and parts.hostname and parts.username is None
            and parts.password is None and not parts.query and not parts.fragment
            and not any(character.isspace() for character in value)
            and parts.port != 0
        ):
            return value.rstrip("/")
    except ValueError:
        pass
    abort(400, "Enter an HTTP or HTTPS Ollama server URL, such as http://127.0.0.1:11434.")


def ollama_result(response):
    try:
        data = response.json()
    except ValueError:
        return None, "Ollama returned an unreadable response."
    if not isinstance(data, dict):
        return None, "Ollama returned an unexpected response."
    if response.ok and response.status_code < 300 and not data.get("error"):
        return data, ""
    error = data.get("error")
    if isinstance(error, str) and error:
        return None, error[:1000]
    return None, f"Ollama returned HTTP {response.status_code}."


def list_ollama_models(base_url):
    try:
        response = requests.get(f"{base_url}/api/tags", timeout=(3, 5), allow_redirects=False)
    except requests.RequestException:
        abort(502, "Couldn’t reach Ollama. Check the server URL and make sure Ollama is running.")
    data, error = ollama_result(response)
    if error:
        abort(502, error)
    models = data.get("models")
    if not isinstance(models, list):
        abort(502, "The server didn’t return an Ollama model list.")
    return sorted({
        item["name"] for item in models
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    }, key=str.casefold)


def valid_effort(provider, value):
    if value is None:
        return True
    if provider == "ollama":
        return isinstance(value, bool) or (
            isinstance(value, str) and 0 < len(value) <= 64 and value == value.strip()
            and value.isprintable()
        )
    return isinstance(value, str) and value in CLI_EFFORTS[provider]


def ollama_efforts(base_url, model):
    try:
        response = requests.post(
            f"{base_url}/api/show", json={"model": model}, timeout=(3, 5), allow_redirects=False,
        )
    except requests.RequestException:
        abort(502, "Couldn’t reach Ollama to load this model’s effort choices.")
    data, error = ollama_result(response)
    if error:
        abort(502, error)
    thinking = data.get("thinking")
    values = thinking.get("values") if isinstance(thinking, dict) else None
    if isinstance(values, list):
        if values == [False]:
            return []
        return list(dict.fromkeys(value for value in values if value is not None and valid_effort("ollama", value)))
    if "thinking" not in (data.get("capabilities") or ()):
        return []
    if (data.get("details") or {}).get("family") == "gptoss":
        return ["low", "medium", "high"]
    return [True, False]


def available_models(provider, base_url=None):
    if provider == "ollama":
        return [{"id": name, "label": name} for name in list_ollama_models(base_url)], ""

    executable = executable_for(provider)
    if not executable:
        if provider == "claude":
            return CLAUDE_ALIASES, "Install and sign in to Claude Code to load account-specific models. Showing Claude aliases."
        abort(503, "Install and sign in to Codex to load its models.")

    try:
        models = _codex_models(executable) if provider == "codex" else _claude_models(executable)
    except (OSError, ValueError):
        if provider == "claude":
            return CLAUDE_ALIASES, "Couldn’t load the Claude Code catalog. Showing Claude aliases."
        abort(502, "Couldn’t load the Codex catalog. Check your CLI installation and sign-in.")
    return models, ""


def kill_process_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


@contextmanager
def _cli_process(command, timeout=10, cwd=None):
    # Discovery runs independently of the project currently open in Redo.
    with TemporaryDirectory(prefix="redo-cli-") as directory, subprocess.Popen(
        command, cwd=cwd or directory, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", start_new_session=True,
    ) as process:
        timer = Timer(timeout, kill_process_group, (process,))
        timer.daemon = True
        timer.start()
        try:
            yield process
        finally:
            timer.cancel()
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                kill_process_group(process)
                process.wait()


def _send(process, message):
    process.stdin.write(json.dumps(message) + "\n")
    process.stdin.flush()


def _reply(process, matches):
    for line in process.stdout:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and matches(event):
            return event
    raise ValueError("The CLI closed the connection before returning a result.")


class CodexServer:
    def __init__(self, send, receive):
        self.send = send
        self.receive = receive
        self.request_id = 0
        self.home = self.request("initialize", {
            "clientInfo": {"name": "redo", "title": "Redo", "version": "0.1.0"},
            "capabilities": {"experimentalApi": True},
        }).get("codexHome")
        self.send({"method": "initialized", "params": {}})

    def event(self):
        message = self.receive()
        if "id" in message and "method" in message:
            # Interactive requests must never receive silent approval.
            self.send({"id": message["id"], "error": {
                "code": -32601, "message": "Interactive requests are unavailable in Redo.",
            }})
        return message

    def request(self, method, params):
        self.request_id += 1
        self.send({"id": self.request_id, "method": method, "params": params})
        while True:
            event = self.event()
            if "method" not in event and event.get("id") == self.request_id:
                result = event.get("result")
                if not isinstance(result, dict):
                    raise ValueError(f"Codex rejected {method}.")
                return result

    def pages(self, method, **params):
        cursor = None
        seen = set()
        while True:
            page = self.request(method, {**params, "cursor": cursor})
            entries = page.get("data")
            if not isinstance(entries, list):
                raise ValueError("Invalid Codex page.")
            yield entries
            cursor = page.get("nextCursor")
            if not cursor:
                return
            if not isinstance(cursor, str) or cursor in seen:
                raise ValueError("Invalid Codex pagination cursor.")
            seen.add(cursor)


@contextmanager
def codex_server(executable, timeout=10, cwd=None, *, shared=False):
    # Use the running desktop service for linked turns so other connected
    # clients see its notifications. Only fall back before issuing any RPCs.
    if shared:
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        path = home / "app-server-control" / "app-server-control.sock"
        try:
            socket = unix_connect(str(path), open_timeout=2, close_timeout=1, max_size=32 * 1024 * 1024)
        except (OSError, WebSocketException):
            socket = None
        if socket is not None:
            deadline = monotonic() + timeout

            def receive():
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError
                return json.loads(socket.recv(timeout=remaining))

            try:
                with socket:
                    yield CodexServer(lambda data: socket.send(json.dumps(data)), receive)
            except WebSocketException as exc:
                raise OSError("Lost the shared Codex connection.") from exc
            return
    with _cli_process([executable, "app-server"], timeout, cwd) as process:
        yield CodexServer(lambda data: _send(process, data), lambda: _reply(process, lambda event: True))


def _codex_models(executable):
    models = {}
    with codex_server(executable) as server:
        for entries in server.pages("model/list", limit=50, includeHidden=False):
            models.update(_model_options(entries, "model"))
    return list(models.values())


def _claude_models(executable):
    command = [
        executable, "--print", "--input-format", "stream-json", "--output-format", "stream-json",
        "--verbose", "--no-session-persistence", "--tools", "",
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "user",
    ]
    with _cli_process(command) as process:
        request_id = "redo-models"
        _send(process, {
            "type": "control_request", "request_id": request_id, "request": {"subtype": "initialize"},
        })
        event = _reply(process, lambda event: event.get("type") == "control_response")
        response = event.get("response")
        if (
            not isinstance(response, dict) or response.get("subtype") != "success"
            or response.get("request_id") != request_id or not isinstance(response.get("response"), dict)
        ):
            raise ValueError("Claude Code rejected model discovery.")
        return list(_model_options(response["response"].get("models"), "value").values())


def _model_options(entries, value_field):
    if not isinstance(entries, list):
        raise ValueError("The CLI did not return model entries.")
    models = {}
    for item in entries:
        if not isinstance(item, dict) or item.get("hidden"):
            continue
        model_id = item.get(value_field)
        if not isinstance(model_id, str) or not model_id or len(model_id) > 160:
            continue
        label = item.get("displayName")
        model = {"id": model_id, "label": label if isinstance(label, str) and label else model_id}
        if value_field == "model":
            levels = item.get("supportedReasoningEfforts")
            if isinstance(levels, list):
                model["efforts"] = [
                    level["reasoningEffort"] for level in levels
                    if isinstance(level, dict) and isinstance(level.get("reasoningEffort"), str)
                    and valid_effort("codex", level["reasoningEffort"])
                ]
            if item.get("isDefault") is True:
                model["is_default"] = True
        else:
            levels = item.get("supportedEffortLevels")
            if item.get("supportsEffort") is False:
                model["efforts"] = []
            elif isinstance(levels, list):
                model["efforts"] = [
                    level for level in levels if isinstance(level, str) and valid_effort("claude", level)
                ]
            elif item.get("supportsEffort") is True:
                model["efforts"] = ["low", "medium", "high"]
            if model_id == "default":
                model["is_default"] = True
        models[model_id] = model
    return models
