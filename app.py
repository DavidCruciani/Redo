from app import create_app, db
import argparse
from flask import render_template, request, Response
import json
import os
from app.utils.init_db import create_admin
from app.db_class.workspace import CodexChat
from sqlalchemy import inspect, update


parser = argparse.ArgumentParser()
parser.add_argument("-i", "--init_db", help="Initialise the db if it not exist", action="store_true")
parser.add_argument("-r", "--recreate_db", help="Delete and initialise the db", action="store_true")
parser.add_argument("-d", "--delete_db", help="Delete the db", action="store_true")
args = parser.parse_args()

os.environ.setdefault('FLASKENV', 'development')

app = create_app()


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
        if not any(column["name"] == "updated_at" for column in inspector.get_columns("task")):
            connection.exec_driver_sql("ALTER TABLE task ADD COLUMN updated_at TIMESTAMP")
        if not any(column["name"] == "unread_completion_id" for column in inspector.get_columns("codex_chat")):
            connection.exec_driver_sql("ALTER TABLE codex_chat ADD COLUMN unread_completion_id VARCHAR(32)")


@app.errorhandler(404)
def error_page_not_found(e):
    if request.path.startswith('/api/'):
        return Response(json.dumps({"status": "error", "reason": "404 Not Found"}, indent=2, sort_keys=True), mimetype='application/json'), 404
    return render_template('404.html'), 404
    

if args.init_db:
    with app.app_context():
        initialize_database()
        create_admin()
elif args.recreate_db:
    with app.app_context():
        db.drop_all()
        db.create_all()
elif args.delete_db:
    with app.app_context():
        db.drop_all()
else:
    with app.app_context():
        initialize_database()
        db.session.execute(
            update(CodexChat).where(CodexChat.state == "running")
            .values(state="failed", error="Redo restarted before this turn finished.")
        )
        db.session.commit()
    host = app.config.get("FLASK_URL")
    app.run(
        host=host,
        port=app.config.get("FLASK_PORT"),
        debug=app.debug,
        use_debugger=app.debug and host in ("127.0.0.1", "::1", "localhost"),
        use_reloader=False,  # Keep the process running while Codex edits project files.
    )

