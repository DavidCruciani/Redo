"""Workspace setup shared by the browser and desktop launchers."""

from contextlib import contextmanager, ExitStack
import sys

from sqlalchemy import inspect, update

from . import db
from .db_class.workspace import CodexChat


def initialize_database():
    db.create_all()
    with db.engine.begin() as connection:
        inspector = inspect(connection)
        if not any(column["name"] == "suggest_followups" for column in inspector.get_columns("llm_settings")):
            connection.exec_driver_sql("ALTER TABLE llm_settings ADD COLUMN suggest_followups BOOLEAN NOT NULL DEFAULT 1")
        message_columns = {column["name"] for column in inspector.get_columns("chat_message")}
        if "suggestion" not in message_columns:
            connection.exec_driver_sql("ALTER TABLE chat_message ADD COLUMN suggestion VARCHAR(180)")
        if "ollama_url" not in message_columns:
            connection.exec_driver_sql("ALTER TABLE chat_message ADD COLUMN ollama_url VARCHAR(2048)")
        for table in ("project", "codex_chat"):
            if not any(column["name"] == "codex_project_id" for column in inspector.get_columns(table)):
                connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN codex_project_id VARCHAR(36)")
        if not any(column["name"] == "updated_at" for column in inspector.get_columns("task")):
            connection.exec_driver_sql("ALTER TABLE task ADD COLUMN updated_at TIMESTAMP")
        if not any(column["name"] == "unread_completion_id" for column in inspector.get_columns("codex_chat")):
            connection.exec_driver_sql("ALTER TABLE codex_chat ADD COLUMN unread_completion_id VARCHAR(32)")
        if not any(column["name"] == "message_id" for column in inspector.get_columns("chat_change_set")):
            connection.exec_driver_sql(
                "ALTER TABLE chat_change_set ADD COLUMN message_id INTEGER REFERENCES chat_message (id)"
            )


@contextmanager
def running_workspace(app):
    with ExitStack() as stack:
        with app.app_context():
            # Only the owning server may recover interrupted turns, even if a
            # second launcher tries a different port for the same database.
            url = db.engine.url
            if sys.platform == "linux" and url.get_backend_name() == "sqlite" and url.database not in (None, "", ":memory:"):
                import fcntl
                lock = stack.enter_context(open(url.database + ".lock", "a"))
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    raise RuntimeError("This Redo workspace is already running. Use the existing server.") from error
            initialize_database()
            db.session.execute(
                update(CodexChat).where(CodexChat.state == "running")
                .values(state="failed", error="Redo restarted before this turn finished.")
            )
            db.session.commit()
        yield
