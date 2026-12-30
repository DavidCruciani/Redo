import os
import socket
import sys
from urllib.parse import urlsplit

import pytest

import desktop
from app import create_app, db
from app.db_class.workspace import CodexChat, Project
from app.startup import running_workspace
from config import config


def test_install_launcher_uses_current_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(sys, "executable", "/my folder/100%/env/bin/python")
    desktop.install_launcher()
    entry = (tmp_path / "applications" / f"{desktop.APP_ID}.desktop").read_text()
    assert f'Exec="/my folder/100%%/env/bin/python" "{desktop.ROOT}/desktop.py"' in entry
    assert f"Icon={desktop.ICON}" in entry
    assert desktop.ICON.is_file()
    assert "Terminal=false" in entry


@pytest.fixture
def desktop_app(tmp_path, monkeypatch):
    monkeypatch.setenv("FLASKENV", "testing")
    monkeypatch.setattr(config["testing"], "SQLALCHEMY_DATABASE_URI", f"sqlite:///{tmp_path}/redo.sqlite")
    app = create_app()
    app.config.update(FLASK_PORT=0, SECRET_KEY=os.urandom(32), DEBUG=True)
    yield app
    with app.app_context():
        db.engine.dispose()


def test_server_ownership_and_reuse(desktop_app):
    app = desktop_app
    with desktop.workspace_server(app) as origin:
        assert not app.debug
        assert urlsplit(origin).hostname == "127.0.0.1"
        port = urlsplit(origin).port
        app.config["FLASK_PORT"] = port
        with app.app_context():
            project = Project(name="Desktop")
            db.session.add(project)
            db.session.flush()
            chat = CodexChat(title="Active", project_id=project.id, state="running")
            db.session.add(chat)
            db.session.commit()
            chat_id = chat.id

        with desktop.workspace_server(app) as attached:
            assert attached == origin
        desktop.check_workspace(app, port)
        with app.app_context():
            assert db.session.get(CodexChat, chat_id).state == "running"

    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", port), timeout=1)
    with running_workspace(app), app.app_context():
        assert db.session.get(CodexChat, chat_id).state == "failed"


def test_rejects_unrelated_listener(desktop_app):
    with desktop.workspace_server(desktop_app) as origin:
        port = urlsplit(origin).port
        other = create_app()
        other.config.update(SECRET_KEY=os.urandom(32), FLASK_PORT=port)
        with pytest.raises(RuntimeError, match="could not verify"):
            with desktop.workspace_server(other):
                pytest.fail("Attached to the wrong workspace")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux desktop workspace lock")
def test_second_server_cannot_recover_live_turns(desktop_app):
    with running_workspace(desktop_app):
        with pytest.raises(RuntimeError, match="already running"):
            with running_workspace(desktop_app):
                pytest.fail("Acquired a second lock")
