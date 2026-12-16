import sys


def test_codex_catalog_reads_pages(app, client, tmp_path):
    cli = tmp_path / "codex-fixture"
    cli.write_text(f"""#!{sys.executable}
import json
import sys

assert sys.argv[1:] == ["app-server"]
request = json.loads(sys.stdin.readline())
assert request["method"] == "initialize"
print(json.dumps({{"id": request["id"], "result": {{}}}}), flush=True)
assert json.loads(sys.stdin.readline())["method"] == "initialized"
for cursor, model, next_cursor in [(None, "first", "next"), ("next", "second", None)]:
    request = json.loads(sys.stdin.readline())
    assert request["method"] == "model/list"
    assert request["params"]["cursor"] == cursor
    assert request["params"]["includeHidden"] is False
    print(json.dumps({{"id": request["id"], "result": {{
        "data": [{{"model": model, "displayName": model.title(),
                  "supportedReasoningEfforts": [{{"reasoningEffort": "high"}}],
                  "isDefault": cursor is None}}],
        "nextCursor": next_cursor,
    }}}}), flush=True)
""")
    cli.chmod(0o700)
    app.config["REDO_CODEX_BIN"] = str(cli)
    response = client.post("/workspace/llm/models", json={"provider": "codex"})
    assert response.status_code == 200
    assert response.json == {
        "models": [
            {"id": "first", "label": "First", "efforts": ["high"], "is_default": True},
            {"id": "second", "label": "Second", "efforts": ["high"]},
        ],
        "notice": "",
    }


def test_claude_catalog_uses_model_metadata_and_falls_back_to_aliases(app, client, tmp_path):
    cli = tmp_path / "claude-fixture"
    cli.write_text(f"""#!{sys.executable}
import json
import sys

assert "--no-session-persistence" in sys.argv
request = json.loads(sys.stdin.readline())
assert request["type"] == "control_request" and request["request"]["subtype"] == "initialize"
print(json.dumps({{"type": "control_response", "response": {{
    "request_id": request["request_id"], "subtype": "success",
    "response": {{"models": [{{"value": "custom", "displayName": "Configured Claude",
                              "supportedEffortLevels": ["low", "high"]}}]}},
}}}}), flush=True)
""")
    cli.chmod(0o700)
    app.config["REDO_CLAUDE_BIN"] = str(cli)
    response = client.post("/workspace/llm/models", json={"provider": "claude"})
    assert response.status_code == 200
    assert response.json == {
        "models": [{"id": "custom", "label": "Configured Claude", "efforts": ["low", "high"]}],
        "notice": "",
    }

    app.config["REDO_CLAUDE_BIN"] = str(tmp_path / "unavailable")
    response = client.post("/workspace/llm/models", json={"provider": "claude"})
    assert response.status_code == 200
    assert any(model["id"] == "sonnet" and "high" in model["efforts"] for model in response.json["models"])
    assert "Showing Claude aliases" in response.json["notice"]


def test_ollama_efforts_come_from_model_metadata(client, monkeypatch):
    class OllamaMetadata:
        ok = True
        status_code = 200

        def __init__(self, data):
            self.data = data

        def json(self):
            return self.data

    responses = {
        "named": {"thinking": {"values": ["low", "focused"]}},
        "boolean": {"capabilities": ["completion", "thinking"]},
        "plain": {"thinking": {"values": [False]}},
    }

    def show(url, *, json, **options):
        assert url.endswith("/api/show")
        return OllamaMetadata(responses[json["model"]])

    monkeypatch.setattr("app.llm.requests.post", show)
    for model, efforts in (("named", ["low", "focused"]), ("boolean", [True, False]), ("plain", [])):
        response = client.post("/workspace/llm/ollama/efforts", json={
            "ollama_url": "http://127.0.0.1:11434", "model": model,
        })
        assert response.status_code == 200
        assert response.json == {"efforts": efforts}
