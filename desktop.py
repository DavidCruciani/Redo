"""Linux desktop entry point for Redo."""

import argparse
from contextlib import contextmanager, ExitStack
import errno
from functools import cache
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import socket
import sys
import threading

from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parent
ICON = ROOT / "app/static/image/redo.svg"
APP_ID = "io.github.DavidCruciani.Redo"
HOST = "127.0.0.1"


def install_launcher():
    # Keep the venv interpreter path intact, even when it is a symlink.
    def quoted(value):
        value = re.sub(r'(["`$\\])', r'\\\1', str(value)).replace("%", "%%")
        return '"' + value.replace("\\", "\\\\") + '"'

    data = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share"
    entry = Path(data) / "applications" / f"{APP_ID}.desktop"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text(f"""[Desktop Entry]
Type=Application
Name=Redo
Comment=Organize project tasks and AI chats
Exec={quoted(sys.executable)} {quoted(ROOT / 'desktop.py')}
Icon={ICON}
Terminal=false
Categories=Development;ProjectManagement;
StartupNotify=true
""", encoding="utf-8")
    print(f"Installed {entry}")


def check_workspace(app, port):
    # Recognize a running browser instance without sending it our secret or
    # running crash recovery against an active workspace.
    connection = HTTPConnection(HOST, port, timeout=3)
    try:
        connection.request("GET", "/workspace/csrf-token")
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError
        token = json.loads(response.read(8192))["csrf_token"]
        key = app.config.get("WTF_CSRF_SECRET_KEY", app.secret_key)
        URLSafeTimedSerializer(key, salt="wtf-csrf-token").loads(token, max_age=60)
    except (HTTPException, OSError, BadData, ValueError, TypeError, KeyError) as error:
        raise RuntimeError(
            f"Port {port} is busy. Redo could not verify the running workspace. "
            "Close the other server or choose another REDO_PORT."
        ) from error
    finally:
        connection.close()


@contextmanager
def workspace_server(app):
    from app.startup import running_workspace

    port = app.config["FLASK_PORT"]
    try:
        listener = socket.create_server((HOST, port))
    except OSError as error:
        if error.errno != errno.EADDRINUSE:
            raise
        check_workspace(app, port)
        yield f"http://{HOST}:{port}"
        return

    app.debug = False
    with listener:
        server = make_server(HOST, port, app, threaded=True, fd=listener.fileno())
    with server, running_workspace(app):
        thread = threading.Thread(target=server.serve_forever, name="redo-server")
        thread.start()
        try:
            yield f"http://{HOST}:{server.port}"
        finally:
            server.shutdown()
            thread.join()


@cache
def load_gtk():
    # Debian and Ubuntu ship PyGObject for the system Python outside the venv.
    if Path("/usr/lib/python3/dist-packages").is_dir():
        sys.path.append("/usr/lib/python3/dist-packages")
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        gi.require_version("WebKit2", "4.1")
        from gi.repository import Gdk, Gio, GLib, Gtk, WebKit2
    except (ImportError, ValueError) as error:
        raise SystemExit(
            "Redo needs PyGObject, GTK 3 and WebKitGTK 4.1. On Ubuntu, use a venv "
            "created with /usr/bin/python3 and install python3-gi gir1.2-gtk-3.0 "
            "gir1.2-webkit2-4.1."
        ) from error
    return Gdk, Gio, GLib, Gtk, WebKit2


def show_error(Gtk, message, parent=None):
    dialog = Gtk.MessageDialog(
        transient_for=parent, modal=True, message_type=Gtk.MessageType.ERROR,
        buttons=Gtk.ButtonsType.CLOSE, text="Redo",
    )
    dialog.format_secondary_text(message)
    dialog.run()
    dialog.destroy()


def open_window(application, origin):
    Gdk, Gio, GLib, Gtk, WebKit2 = load_gtk()
    window = Gtk.ApplicationWindow(application=application, title="Redo")
    window.set_default_size(1200, 800)
    window.set_icon_from_file(str(ICON))
    view = WebKit2.WebView.new_with_context(WebKit2.WebContext.new_ephemeral())
    window.add(view)

    def choose_folder(_manager, value, reply):
        if not view.get_uri().startswith(origin + "/"):
            return False
        dialog = Gtk.FileChooserDialog(
            title="Choose project folder", transient_for=window, modal=True,
            action=Gtk.FileChooserAction.SELECT_FOLDER,
        )
        dialog.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Select", Gtk.ResponseType.ACCEPT)
        dialog.set_default_response(Gtk.ResponseType.ACCEPT)
        current = Path(value.to_string())
        if current.is_absolute() and current.is_dir():
            dialog.set_current_folder(str(current))
        try:
            path = dialog.get_filename() if dialog.run() == Gtk.ResponseType.ACCEPT else ""
            reply.return_value(value.new_string(value.get_context(), path or ""))
        finally:
            dialog.destroy()
        return True

    def navigation(view, decision, kind):
        if kind not in (WebKit2.PolicyDecisionType.NAVIGATION_ACTION, WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION):
            return False
        action = decision.get_navigation_action()
        uri = action.get_request().get_uri()
        if uri.startswith(origin + "/"):
            if kind == WebKit2.PolicyDecisionType.NAVIGATION_ACTION:
                return False
            decision.ignore()
            view.load_uri(uri)
            return True
        decision.ignore()
        if action.is_user_gesture() and re.fullmatch(r"codex://threads/[a-zA-Z0-9-]+", uri):
            try:
                Gio.AppInfo.launch_default_for_uri(uri, None)
            except GLib.Error as error:
                show_error(Gtk, error.message, window)
        return True

    def shortcut(_window, event):
        key = Gdk.keyval_name(event.keyval)
        if event.state & Gdk.ModifierType.CONTROL_MASK:
            if key in ("q", "w"):
                window.close()
            elif key in ("plus", "equal", "minus", "0"):
                zoom = view.get_zoom_level() + (-0.1 if key == "minus" else 0.1)
                view.set_zoom_level(1 if key == "0" else min(2, max(0.6, zoom)))
            elif key == "r":
                view.reload()
            else:
                return False
        elif event.state & Gdk.ModifierType.MOD1_MASK and key in ("Left", "Right"):
            if key == "Left":
                view.go_back()
            else:
                view.go_forward()
        else:
            return False
        return True

    def close_when_idle():
        if window.get_visible():
            return False
        if any(t.name.startswith("redo-chat-") for t in threading.enumerate()):
            return True
        window.destroy()
        return False

    def close(_window, _event):
        # Keep the application activatable while a local provider finishes.
        window.hide()
        GLib.timeout_add(500, close_when_idle)
        return True

    window.connect("delete-event", close)
    window.connect("key-press-event", shortcut)
    manager = view.get_user_content_manager()
    if hasattr(manager, "register_script_message_handler_with_reply"):
        manager.connect("script-message-with-reply-received::redoFolder", choose_folder)
        manager.register_script_message_handler_with_reply("redoFolder", None)
    view.connect("notify::title", lambda view, _: window.set_title(view.get_title() or "Redo"))
    view.connect("decide-policy", navigation)
    view.load_uri(origin + "/")
    window.show_all()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", action="store_true", help="Add Redo to the applications menu")
    args = parser.parse_args()
    os.chdir(ROOT)
    _, _, GLib, Gtk, _ = load_gtk()
    if args.install:
        install_launcher()
        return 0
    if not Gtk.init_check()[0]:
        raise SystemExit("Open Redo from a graphical desktop session.")
    GLib.set_application_name("Redo")
    GLib.set_prgname(APP_ID)
    application = Gtk.Application(application_id=APP_ID)
    # Desktop launchers often start without the shell's user-local tools.
    os.environ["PATH"] = os.pathsep.join([*os.get_exec_path(), str(Path.home() / ".local/bin")])
    with ExitStack() as stack:
        failed = False

        def activate(app):
            nonlocal failed
            windows = app.get_windows()
            if windows:
                windows[0].present()
                return
            try:
                from app import create_app
                origin = stack.enter_context(workspace_server(create_app()))
                open_window(app, origin)
            except Exception as error:
                failed = True
                show_error(Gtk, str(error))
                app.quit()

        application.connect("activate", activate)
        status = application.run([])
        return 1 if failed else status


if __name__ == "__main__":
    sys.exit(main())
