from app import create_app, db
import argparse
from flask import render_template, request, Response
import json
import os
from app.utils.init_db import create_admin
from app.db_class.workspace import CodexChat
from sqlalchemy import update


parser = argparse.ArgumentParser()
parser.add_argument("-i", "--init_db", help="Initialise the db if it not exist", action="store_true")
parser.add_argument("-r", "--recreate_db", help="Delete and initialise the db", action="store_true")
parser.add_argument("-d", "--delete_db", help="Delete the db", action="store_true")
args = parser.parse_args()

os.environ.setdefault('FLASKENV', 'development')

app = create_app()

@app.errorhandler(404)
def error_page_not_found(e):
    if request.path.startswith('/api/'):
        return Response(json.dumps({"status": "error", "reason": "404 Not Found"}, indent=2, sort_keys=True), mimetype='application/json'), 404
    return render_template('404.html'), 404
    

if args.init_db:
    with app.app_context():
        db.create_all()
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
        db.create_all()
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

