from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from flask_wtf import CSRFProtect
from flask_migrate import Migrate
from flask_login import LoginManager
from flask_session import Session

from config import config as Config
import os
from pathlib import Path
from secrets import token_hex


db = SQLAlchemy()
csrf = CSRFProtect()
migrate = Migrate()
login_manager = LoginManager()
sess = Session()

def create_app():
    app = Flask(__name__)
    config_name = os.environ.get("FLASKENV", "default")

    app.config["SESSION_COOKIE_NAME"] = "redo_session"
    app.config.from_object(Config[config_name])

    Config[config_name].init_app(app)
    if not app.config.get("SECRET_KEY") or app.config["SECRET_KEY"] == "SECRET_KEY_ENV_VAR_SET":
        instance = Path(app.instance_path)
        instance.mkdir(mode=0o700, parents=True, exist_ok=True)
        secret = instance / "redo-secret"
        try:
            with open(secret, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as file:
                file.write(token_hex(32))
        except FileExistsError:
            pass
        app.secret_key = secret.read_text().strip()

    app.config.setdefault("REDO_CODEX_BIN", os.environ.get("REDO_CODEX_BIN", "codex"))
    app.config.setdefault("REDO_CLAUDE_BIN", os.environ.get("REDO_CLAUDE_BIN", "claude"))
    app.config.setdefault("REDO_OLLAMA_URL", os.environ.get("REDO_OLLAMA_URL", "http://127.0.0.1:11434"))
    app.config.setdefault("REDO_LLM_TIMEOUT", app.config.get("REDO_CODEX_TIMEOUT", 900))
    app.config.setdefault("WTF_CSRF_TIME_LIMIT", 8 * 60 * 60)

    db.init_app(app)
    csrf.init_app(app)
    migrate.init_app(app, db, render_as_batch=True)
    login_manager.login_view = "account.login"
    login_manager.init_app(app)
    if not app.testing or app.config.get("SESSION_TYPE"):
        app.config["SESSION_SQLALCHEMY"] = db
        sess.init_app(app)

    from .home import home_blueprint
    from .account.account import account_blueprint
    from .workspace import workspace_blueprint
    app.register_blueprint(home_blueprint, url_prefix="/")
    app.register_blueprint(account_blueprint, url_prefix="/account")
    app.register_blueprint(workspace_blueprint)

    from .api import api_blueprint
    csrf.exempt(api_blueprint)
    app.register_blueprint(api_blueprint)

    @app.context_processor
    def inject_layout():
        from flask import session
        if session.get('ui_version') == 2:
            layout = 'base_2.html'
        elif session.get('ui_version') == 3:
            layout = 'base_3.html'
        else:
            layout = 'base.html'
        return dict(base_layout=layout)

    return app
    
