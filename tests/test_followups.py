from contextlib import contextmanager
import json
import sys

import pytest

from app import db
from app.db_class.workspace import ChatMessage, ChatModel, CodexChat, Project
from app.followups import suggest_followup


@pytest.fixture
def conversation(app):
    with app.app_context():
        project = Project(name="Example")
        db.session.add(project)
        db.session.flush()
        chat = CodexChat(project_id=project.id, title="Fix", llm=ChatModel(provider="codex", model="sample"))
        chat.messages = [
            ChatMessage(role="user", text="Earlier question"),
            ChatMessage(role="assistant", text="Earlier answer"),
            ChatMessage(role="user", text="Fix the export"),
            ChatMessage(role="assistant", text="Checking"),
            ChatMessage(role="assistant", text="Fixed the CSV header."),
        ]
        db.session.add(chat)
        db.session.commit()
        return chat.id, chat.messages[-1].id


def test_suggestion_is_cached_separately_and_only_for_latest_reply(client, conversation, monkeypatch):
    chat_id, message_id = conversation
    path = f"/workspace/chats/{chat_id}"
    url = f"{path}/messages/{message_id}/suggestion"
    calls = []

    def suggest(*args):
        calls.append(args)
        return "Can you test CSV quoting?"

    monkeypatch.setattr("app.workspace.suggest_followup", suggest)
    original = client.get(path).json
    assert client.post(f"{path}/messages/{message_id-1}/suggestion").json == {"suggestion": None}
    for _ in range(2):
        assert client.post(url).json == {"suggestion": "Can you test CSV quoting?"}
    assert calls == [("codex", "sample", "Fix the export", "Fixed the CSV header.", None)]
    assert client.get(path).json == original


@pytest.mark.parametrize("state", ["running", "failed", "example", "user_last"])
def test_suggestion_skips_unfinished_chats(app, client, conversation, monkeypatch, state):
    chat_id, message_id = conversation
    with app.app_context():
        chat = db.session.get(CodexChat, chat_id)
        if state == "user_last":
            chat.messages[-1].role = "user"
        else:
            chat.state = state
        db.session.commit()
    monkeypatch.setattr("app.workspace.suggest_followup", lambda *args: pytest.fail("unexpected model call"))
    assert client.post(f"/workspace/chats/{chat_id}/messages/{message_id}/suggestion").json == {"suggestion": None}


def test_disable_suggestions(client, conversation, monkeypatch):
    settings = client.get("/workspace").json["llm"]
    assert settings["suggest_followups"] is True
    settings["suggest_followups"] = "false"
    assert client.patch("/workspace/llm/settings", json=settings).status_code == 400
    settings["suggest_followups"] = False
    assert client.patch("/workspace/llm/settings", json=settings).status_code == 200
    assert client.get("/workspace").json["llm"]["suggest_followups"] is False
    monkeypatch.setattr("app.workspace.suggest_followup", lambda *args: pytest.fail("unexpected model call"))
    chat_id, message_id = conversation
    assert client.post(f"/workspace/chats/{chat_id}/messages/{message_id}/suggestion").json == {"suggestion": None}


@pytest.mark.parametrize("isolated", [False, True])
def test_codex_requires_isolation_and_matching_turn(app, monkeypatch, isolated):
    class Server:
        def request(self, method, params):
            if method == "thread/start":
                assert params["ephemeral"] and params["isolatedDynamicTools"]
                assert params["environments"] == params["dynamicTools"] == []
                assert params["model"] == "sample"
                return {"thread": {"id": "test"}, "isolatedDynamicTools": isolated}
            assert isolated and method == "turn/start"
            assert json.loads(params["input"][0]["text"]) == {"user": "question", "assistant": "answer"}
            return {"turn": {"id": "turn"}}

        def event(self):
            return next(events)

    events = iter([
        {"method": "item/completed", "params": {"threadId": "test", "turnId": "turn",
            "item": {"type": "agentMessage", "text": "Can you give an example?"}}},
        {"method": "item/completed", "params": {"threadId": "test", "turnId": "other",
            "item": {"type": "agentMessage", "text": "Wrong turn"}}},
        {"method": "turn/completed", "params": {"threadId": "test", "turn": {"id": "turn", "status": "completed"}}},
    ])

    @contextmanager
    def server(*args, **kwargs):
        yield Server()

    monkeypatch.setattr("app.followups.codex_server", server)
    monkeypatch.setattr("app.followups.executable_for", lambda provider: "codex")
    with app.app_context():
        result = suggest_followup("codex", "sample", "question", "answer")
    assert result == ("Can you give an example?" if isolated else None)


def test_claude_suggestion_uses_separate_tool_free_session(app, tmp_path):
    cli = tmp_path / "claude"
    cli.write_text(f"""#!{sys.executable}
import json, sys
assert '--no-session-persistence' in sys.argv and '--resume' not in sys.argv
assert '--model=sample' in sys.argv and '--strict-mcp-config' in sys.argv
assert sys.argv[sys.argv.index('--tools') + 1] == ''
assert json.load(sys.stdin)['assistant'] == 'answer'
print('Can you show the result?')
""")
    cli.chmod(0o700)
    app.config["REDO_CLAUDE_BIN"] = str(cli)
    with app.app_context():
        assert suggest_followup("claude", "sample", "question", "answer") == "Can you show the result?"


def test_ollama_only_uses_original_server_and_rejects_bad_output(app, client, conversation, monkeypatch):
    chat_id, message_id = conversation
    url = f"/workspace/chats/{chat_id}/messages/{message_id}/suggestion"
    with app.app_context():
        db.session.get(CodexChat, chat_id).llm.provider = "ollama"
        db.session.get(ChatMessage, message_id).ollama_url = "http://old.test"
        db.session.commit()

    replies = iter(["", "a" * 181, "one\ntwo", "Can you show a CSV example?"])

    class Reply:
        ok = True
        status_code = 200

        def json(self):
            return {"done": True, "message": {"content": next(replies)}}

    calls = []

    def post(url, **options):
        assert not options["allow_redirects"]
        assert options["json"]["model"] == "sample"
        calls.append(url)
        return Reply()

    monkeypatch.setattr("app.followups.requests.post", post)
    assert client.post(url).json == {"suggestion": None}
    assert calls == []
    server = client.get("/workspace").json["llm"]["ollama_url"]
    with app.app_context():
        db.session.get(ChatMessage, message_id).ollama_url = server
        db.session.commit()
    for _ in range(3):
        assert client.post(url).json == {"suggestion": None}
    assert client.post(url).json == {"suggestion": "Can you show a CSV example?"}
    assert calls == [server + "/api/chat"] * 4
