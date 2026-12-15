import os
import sys
from functools import wraps

from flask import Flask, g, jsonify, redirect, request, send_from_directory, session, url_for
from jinja2 import ChoiceLoader, FileSystemLoader

# Allow importing shared config_db module from the project root
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import config_db  # noqa: E402
from web.i18n import (  # noqa: E402
    format_interval_label,
    get_action_labels,
    get_lang,
    get_translations,
)

WEB_DIR = os.path.dirname(os.path.abspath(__file__))
SHARED_DIR = os.path.join(WEB_DIR, "shared")
SHARED_STATIC_DIR = os.path.join(SHARED_DIR, "static")
SHARED_TEMPLATES_DIR = os.path.join(SHARED_DIR, "templates")
PAGE_TEMPLATES_DIR = os.path.join(WEB_DIR, "templates")

LANG_COOKIE_NAME = "vik2doist_lang"


def format_duration_ms(ms):
    ms = int(ms or 0)
    if ms < 1000:
        return f"{ms} ms"
    return f"{ms / 1000:.2f} s"


def build_nav_links(active_page, user, tr):
    is_admin = bool(user and user.get("role") == "admin")
    return [
        {
            "id": "overview",
            "label": tr["nav_overview"],
            "href": "/",
            "active": active_page == "overview",
        },
        {
            "id": "config",
            "label": tr["nav_config"],
            "href": "/config",
            "active": active_page == "config",
        },
        {
            "id": "status",
            "label": tr["nav_status"],
            "href": "/status",
            "active": active_page == "status",
        },
        {
            "id": "users",
            "label": tr["nav_users"] if is_admin else tr["nav_account"],
            "href": "/users",
            "active": active_page == "users",
        },
    ]


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not getattr(g, "user", None):
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "Authentication required."}), 401
            return redirect(url_for("login_page", next=request.full_path.rstrip("?")))
        return fn(*args, **kwargs)
    return wrapper


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = getattr(g, "user", None)
        if not user:
            return jsonify({"ok": False, "error": "Authentication required."}), 401
        if user.get("role") != "admin":
            return jsonify({"ok": False, "error": "Administrator privileges required."}), 403
        return fn(*args, **kwargs)
    return wrapper


def create_shared_app(import_name, default_active_page="overview"):
    app = Flask(
        import_name,
        static_folder=SHARED_STATIC_DIR,
        static_url_path="/static",
    )
    app.jinja_loader = ChoiceLoader([
        FileSystemLoader(PAGE_TEMPLATES_DIR),
        FileSystemLoader(SHARED_TEMPLATES_DIR),
    ])

    # Load or create a persistent signing key in SQLite so sessions survive restarts
    conn = config_db.open_db()
    try:
        app.secret_key = os.environ.get("SECRET_KEY") or config_db.get_or_create_secret_key(conn)
    finally:
        conn.close()

    @app.before_request
    def load_request_context():
        g.user = None
        uid = session.get("user_id")
        if uid is not None:
            db = config_db.open_db()
            try:
                user = config_db.get_user_by_id(db, uid)
                if user and user["is_active"]:
                    g.user = user
                else:
                    session.pop("user_id", None)
            finally:
                db.close()

        cookie_lang = request.cookies.get(LANG_COOKIE_NAME)
        if g.user:
            g.lang = get_lang(g.user.get("language") or cookie_lang)
        else:
            g.lang = get_lang(cookie_lang or "de")
        g.tr = get_translations(g.lang)

    @app.context_processor
    def inject_globals():
        lang = getattr(g, "lang", "de")
        tr = getattr(g, "tr", get_translations(lang))
        user = getattr(g, "user", None)
        return {
            "active_page": default_active_page,
            "current_user": user,
            "lang": lang,
            "tr": tr,
            "action_labels": get_action_labels(lang),
            "nav_links": build_nav_links(default_active_page, user, tr),
            "format_interval_label": lambda sec: format_interval_label(sec, lang),
            "format_duration_ms": format_duration_ms,
        }

    @app.get("/favicon.ico")
    def favicon():
        return send_from_directory(SHARED_STATIC_DIR, "favicon.ico", mimetype="image/x-icon")

    @app.get("/health")
    def health():
        return jsonify({"ok": True, "service": "vik2doist-web"})

    @app.post("/api/language")
    def api_set_language():
        data = request.get_json(silent=True) or {}
        new_lang = get_lang(data.get("language"))
        if g.user:
            db = config_db.open_db()
            try:
                config_db.update_user(db, g.user["id"], language=new_lang)
            finally:
                db.close()
        resp = jsonify({"ok": True, "language": new_lang})
        resp.set_cookie(LANG_COOKIE_NAME, new_lang, max_age=365 * 24 * 3600, samesite="Lax")
        return resp

    @app.get("/api/status")
    @login_required
    def api_status():
        db = config_db.open_db()
        try:
            uid = g.user["id"]
            settings = config_db.load_settings(db, uid)
            status = config_db.get_sync_status(db, uid)
            stats = config_db.get_task_stats(db, uid)
            logs = config_db.get_sync_logs(db, uid, limit=50)
            return jsonify({
                "status": status,
                "stats": stats,
                "sync_interval": settings["SYNC_INTERVAL"],
                "sync_interval_label": format_interval_label(settings["SYNC_INTERVAL"], g.lang),
                "logs": logs,
            })
        finally:
            db.close()

    @app.post("/api/sync-now")
    @login_required
    def api_sync_now():
        db = config_db.open_db()
        try:
            config_db.request_immediate_sync(db, g.user["id"])
            return jsonify({"ok": True, "message": g.tr["js_sync_requested"]})
        finally:
            db.close()

    return app
