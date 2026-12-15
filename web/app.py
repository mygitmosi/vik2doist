import os
import socket

import requests
import urllib3.util.connection as urllib3_cn
from flask import g, jsonify, redirect, render_template, request, session, url_for
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from web.common import (
    LANG_COOKIE_NAME,
    admin_required,
    build_nav_links,
    config_db,
    create_shared_app,
    format_duration_ms,
    login_required,
)
from web.i18n import format_interval_label, get_action_labels, get_lang

app = create_shared_app(__name__, default_active_page="overview")


def _configure_ipv4_fallback():
    """Force IPv4 in urllib3 when the container/host has no IPv6 route (prevents Errno 101)."""
    mode = (os.environ.get("FORCE_IPV4") or "auto").strip().lower()
    if mode in ("0", "false", "no"):
        return
    force = mode in ("1", "true", "yes")
    if not force:
        try:
            probe = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
            try:
                probe.connect(("2001:4860:4860::8888", 53))
            finally:
                probe.close()
        except OSError:
            force = True
    if force:
        urllib3_cn.allowed_gai_family = lambda: socket.AF_INET


def _build_http_session():
    retry = Retry(
        total=3,
        connect=3,
        read=2,
        status=3,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET", "HEAD", "OPTIONS"]),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(pool_connections=4, pool_maxsize=4, max_retries=retry)
    http = requests.Session()
    http.mount("https://", adapter)
    http.mount("http://", adapter)
    return http


_configure_ipv4_fallback()

DIRECTION_LABELS = {
    "todoist_to_vikunja": "TD → VK",
    "vikunja_to_todoist": "VK → TD",
    "system": "SYSTEM",
}


def _page_ctx(active_page):
    return {
        "active_page": active_page,
        "nav_links": build_nav_links(active_page, g.user, g.tr),
        "action_labels": get_action_labels(g.lang),
        "direction_labels": DIRECTION_LABELS,
    }


def _can_access_approval(approval):
    """Allow access to the owning user, any admin, or directly via the unguessable token link."""
    if not g.user:
        return True
    if g.user["role"] == "admin":
        return True
    return int(g.user["id"]) == int(approval["user_id"])


# ---------------------------------------------------------------------------
# Authentication pages
# ---------------------------------------------------------------------------


@app.route("/login", methods=["GET", "POST"])
def login_page():
    if g.user:
        return redirect("/")
    error = None
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        conn = config_db.open_db()
        try:
            user = config_db.authenticate_user(conn, username, password)
        finally:
            conn.close()
        if user:
            session["user_id"] = user["id"]
            next_url = request.args.get("next") or "/"
            if not next_url.startswith("/") or next_url.startswith("//"):
                next_url = "/"
            resp = redirect(next_url)
            resp.set_cookie(LANG_COOKIE_NAME, user["language"], max_age=365 * 24 * 3600, samesite="Lax")
            return resp
        error = g.tr["login_invalid"]
    return render_template("login.html", error=error)


@app.post("/logout")
def logout_page():
    session.pop("user_id", None)
    return redirect(url_for("login_page"))


# ---------------------------------------------------------------------------
# Portal pages (Overview, Configuration, Sync Status, Users/Account, Approval)
# ---------------------------------------------------------------------------


@app.get("/")
@login_required
def overview_page():
    conn = config_db.open_db()
    try:
        data = config_db.get_overview_data(conn, g.user["id"], activity_limit=50, activity_offset=0)
    finally:
        conn.close()
    return render_template("overview.html", overview=data, **_page_ctx("overview"))


@app.get("/config")
@login_required
def config_page():
    conn = config_db.open_db()
    try:
        settings = config_db.load_settings(conn, g.user["id"])
    finally:
        conn.close()
    return render_template(
        "config.html",
        settings=settings,
        min_interval=config_db.MIN_SYNC_INTERVAL,
        max_interval=config_db.MAX_SYNC_INTERVAL,
        **_page_ctx("config"),
    )


@app.get("/status")
@login_required
def status_page():
    conn = config_db.open_db()
    try:
        uid = g.user["id"]
        settings = config_db.load_settings(conn, uid)
        status = config_db.get_sync_status(conn, uid)
        stats = config_db.get_task_stats(conn, uid)
        logs = config_db.get_sync_logs(conn, uid, limit=50)
    finally:
        conn.close()
    return render_template(
        "status.html",
        settings=settings,
        status=status,
        stats=stats,
        logs=logs,
        **_page_ctx("status"),
    )


@app.get("/users")
@login_required
def users_page():
    conn = config_db.open_db()
    try:
        users = config_db.list_users(conn) if g.user["role"] == "admin" else []
    finally:
        conn.close()
    return render_template("users.html", users=users, **_page_ctx("users"))


@app.get("/approval/<token>")
def approval_page(token):
    conn = config_db.open_db()
    try:
        approval = config_db.get_approval_by_token(conn, token)
    finally:
        conn.close()
    if not approval or not _can_access_approval(approval):
        return render_template("approval.html", approval=None, **_page_ctx("overview")), 404
    return render_template("approval.html", approval=approval, **_page_ctx("overview"))


# ---------------------------------------------------------------------------
# API: Approvals
# ---------------------------------------------------------------------------


@app.post("/api/approval/<token>/<decision>")
def decide_approval(token, decision):
    if decision not in ("approve", "reject"):
        return jsonify({"ok": False, "error": "Invalid decision."}), 400

    conn = config_db.open_db()
    try:
        approval = config_db.get_approval_by_token(conn, token)
        if not approval or not _can_access_approval(approval):
            return jsonify({"ok": False, "error": "Approval token not found."}), 404
        if approval["status"] == "executed":
            return jsonify({"ok": False, "error": "These changes have already been executed."}), 400
        if approval["status"] == "expired":
            return jsonify({"ok": False, "error": "This approval request has expired."}), 400

        uid = approval["user_id"]
        new_status = "approved" if decision == "approve" else "rejected"
        updated = config_db.set_approval_status(conn, token, new_status)
        config_db.request_immediate_sync(conn, uid)

        if new_status == "approved":
            msg = f"Approved {approval['change_count']} planned changes — sync triggered."
            config_db.append_sync_log(conn, uid, "INFO", msg)
            config_db.record_activity_event(
                conn,
                uid,
                action="approval",
                direction="system",
                task_title=f"{approval['change_count']} changes approved",
                details="Approved via review link",
            )
        else:
            msg = f"Prevented {approval['change_count']} planned changes via review link."
            config_db.append_sync_log(conn, uid, "WARNING", msg)
            config_db.record_activity_event(
                conn,
                uid,
                action="approval",
                direction="system",
                task_title=f"{approval['change_count']} changes prevented",
                details="Rejected via review link",
            )

        return jsonify({"ok": True, "approval": updated, "message": msg})
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# API: Overview & Activities
# ---------------------------------------------------------------------------


@app.get("/api/overview")
@login_required
def api_overview():
    action = (request.args.get("action") or "all").strip()
    query = (request.args.get("q") or "").strip()
    try:
        limit = max(1, min(500, int(request.args.get("limit", 50))))
    except ValueError:
        limit = 50
    try:
        offset = max(0, int(request.args.get("offset", 0)))
    except ValueError:
        offset = 0

    conn = config_db.open_db()
    try:
        data = config_db.get_overview_data(
            conn,
            g.user["id"],
            activity_limit=limit,
            activity_offset=offset,
            activity_action=action,
            activity_query=query,
        )
        data["sync_interval_label"] = format_interval_label(data["sync_interval"], g.lang)
        data["avg_duration_label"] = format_duration_ms(data["metrics"]["avg_duration_ms"])
        data["last_duration_label"] = format_duration_ms(data["metrics"]["last_duration_ms"])
        return jsonify(data)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# API: Per-user Configuration & Connection Tests
# ---------------------------------------------------------------------------


@app.get("/api/config")
@login_required
def get_config():
    conn = config_db.open_db()
    try:
        return jsonify(config_db.load_settings(conn, g.user["id"]))
    finally:
        conn.close()


@app.post("/api/config")
@login_required
def save_config():
    data = request.get_json(silent=True) or {}

    raw_url = str(data.get("VIKUNJA_URL", "")).strip().rstrip("/")
    if raw_url and not (raw_url.startswith("http://") or raw_url.startswith("https://")):
        return jsonify({"ok": False, "error": "Vikunja URL must start with http:// or https://."}), 400

    try:
        interval = int(data.get("SYNC_INTERVAL", config_db.DEFAULT_SYNC_INTERVAL))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Invalid sync interval."}), 400

    if interval < config_db.MIN_SYNC_INTERVAL or interval > config_db.MAX_SYNC_INTERVAL:
        return jsonify({
            "ok": False,
            "error": (
                f"Sync interval must be between {config_db.MIN_SYNC_INTERVAL}s "
                f"and {config_db.MAX_SYNC_INTERVAL // 60}m."
            ),
        }), 400

    raw_t_ids = data.get("TODOIST_PROJECT_IDS")
    if raw_t_ids is None:
        raw_t_ids = [data.get("TODOIST_PROJECT_ID", "")] if data.get("TODOIST_PROJECT_ID") else []
    t_ids = [str(x).strip() for x in raw_t_ids if str(x).strip()]

    raw_v_ids = data.get("VIKUNJA_PROJECT_IDS")
    if raw_v_ids is None:
        raw_v_ids = [data.get("VIKUNJA_PROJECT_ID", "")] if data.get("VIKUNJA_PROJECT_ID") else []
    v_ids = []
    for x in raw_v_ids:
        val = str(x).strip()
        if not val:
            continue
        if not val.isdigit():
            return jsonify({"ok": False, "error": "Invalid Vikunja project selection."}), 400
        v_ids.append(val)

    mirror_all = bool(data.get("MIRROR_ALL_PROJECTS", False))
    if not t_ids and not v_ids:
        mirror_all = True

    approval_enabled = bool(data.get("APPROVAL_ENABLED", True))
    try:
        approval_threshold = int(data.get("APPROVAL_THRESHOLD", config_db.DEFAULT_APPROVAL_THRESHOLD))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Threshold must be a positive integer."}), 400
    if approval_threshold < 1 or approval_threshold > 1000:
        return jsonify({"ok": False, "error": "Threshold must be between 1 and 1000."}), 400

    approval_target = str(data.get("APPROVAL_INBOX_TARGET", "both")).strip().lower()
    if approval_target not in config_db.VALID_INBOX_TARGETS:
        approval_target = "both"

    web_base_url = str(data.get("WEB_BASE_URL", "")).strip().rstrip("/")
    if web_base_url and not (web_base_url.startswith("http://") or web_base_url.startswith("https://")):
        return jsonify({"ok": False, "error": "Web UI base URL must start with http:// or https://."}), 400

    updates = {
        "TODOIST_TOKEN": str(data.get("TODOIST_TOKEN", "")).strip(),
        "TODOIST_PROJECT_IDS": t_ids,
        "VIKUNJA_URL": raw_url,
        "VIKUNJA_TOKEN": str(data.get("VIKUNJA_TOKEN", "")).strip(),
        "VIKUNJA_PROJECT_IDS": v_ids,
        "MIRROR_ALL_PROJECTS": mirror_all,
        "APPROVAL_ENABLED": approval_enabled,
        "APPROVAL_THRESHOLD": approval_threshold,
        "APPROVAL_INBOX_TARGET": approval_target,
        "WEB_BASE_URL": web_base_url or config_db.DEFAULT_WEB_BASE_URL,
        "SYNC_INTERVAL": interval,
    }

    conn = config_db.open_db()
    try:
        uid = g.user["id"]
        saved = config_db.save_settings(conn, updates, uid)
        if data.get("trigger_sync", True):
            config_db.request_immediate_sync(conn, uid)
        mode_desc = (
            "1:1 all projects"
            if saved["MIRROR_ALL_PROJECTS"]
            else f"{len(saved['TODOIST_PROJECT_IDS'])} Todoist / {len(saved['VIKUNJA_PROJECT_IDS'])} Vikunja project(s)"
        )
        msg = f"Configuration saved ({mode_desc}, interval: {saved['SYNC_INTERVAL']}s)"
        config_db.append_sync_log(conn, uid, "INFO", msg)
        config_db.record_activity_event(
            conn,
            uid,
            action="config",
            direction="system",
            task_title="Configuration updated",
            details=msg,
        )
        return jsonify({"ok": True, "settings": saved})
    finally:
        conn.close()


@app.post("/api/test/todoist")
@login_required
def test_todoist():
    data = request.get_json(silent=True) or {}
    token = str(data.get("token", "")).strip()
    if not token:
        return jsonify({"ok": False, "error": "Todoist API token is required."}), 400

    try:
        projects = []
        cursor = None
        with _build_http_session() as http:
            while True:
                params = {"limit": 200}
                if cursor:
                    params["cursor"] = cursor
                r = http.get(
                    "https://api.todoist.com/api/v1/projects",
                    headers={"Authorization": f"Bearer {token}"},
                    params=params,
                    timeout=10,
                )
                if r.status_code in (401, 403):
                    return jsonify({"ok": False, "error": "Todoist token invalid or unauthorized."}), 400
                r.raise_for_status()
                payload = r.json()
                for p in payload.get("results", []):
                    if p.get("is_archived") or p.get("is_deleted"):
                        continue
                    projects.append({
                        "id": str(p["id"]),
                        "name": (p.get("name") or "").strip() or "Unnamed Project",
                        "is_inbox": bool(p.get("inbox_project") or p.get("is_inbox_project")),
                    })
                cursor = payload.get("next_cursor")
                if not cursor:
                    break
        return jsonify({"ok": True, "projects": projects})
    except requests.RequestException as exc:
        return jsonify({"ok": False, "error": f"Todoist unreachable: {exc}"}), 502


@app.post("/api/test/vikunja")
@login_required
def test_vikunja():
    data = request.get_json(silent=True) or {}
    url = str(data.get("url", "")).strip().rstrip("/")
    token = str(data.get("token", "")).strip()
    if not url or not token:
        return jsonify({"ok": False, "error": "Vikunja URL and API token are required."}), 400
    if not (url.startswith("http://") or url.startswith("https://")):
        return jsonify({"ok": False, "error": "Vikunja URL must start with http:// or https://."}), 400

    try:
        projects = []
        page = 1
        with _build_http_session() as http:
            while True:
                r = http.get(
                    f"{url}/api/v1/projects",
                    headers={"Authorization": f"Bearer {token}"},
                    params={"per_page": 100, "page": page},
                    timeout=10,
                )
                if r.status_code in (401, 403):
                    return jsonify({"ok": False, "error": "Vikunja token invalid or unauthorized."}), 400
                r.raise_for_status()
                batch = r.json() or []
                for p in batch:
                    pid = p.get("id")
                    if not isinstance(pid, int) or pid <= 0 or p.get("is_archived"):
                        continue
                    projects.append({
                        "id": str(pid),
                        "name": (p.get("title") or "").strip() or "Unnamed Project",
                    })
                total_pages = int(r.headers.get("X-Pagination-Total-Pages") or 1)
                if page >= total_pages or not batch:
                    break
                page += 1
        return jsonify({"ok": True, "projects": projects})
    except requests.RequestException as exc:
        return jsonify({"ok": False, "error": f"Vikunja unreachable: {exc}"}), 502


# ---------------------------------------------------------------------------
# API: User Management & Account Password
# ---------------------------------------------------------------------------


@app.post("/api/account/password")
@login_required
def api_change_own_password():
    data = request.get_json(silent=True) or {}
    current_pw = data.get("current_password") or ""
    new_pw = data.get("new_password") or ""
    conn = config_db.open_db()
    try:
        verified = config_db.authenticate_user(conn, g.user["username"], current_pw)
        if not verified:
            return jsonify({"ok": False, "error": "Current password is incorrect."}), 400
        try:
            config_db.update_user(conn, g.user["id"], password=new_pw)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True})
    finally:
        conn.close()


@app.get("/api/users")
@admin_required
def api_list_users():
    conn = config_db.open_db()
    try:
        return jsonify({"ok": True, "users": config_db.list_users(conn)})
    finally:
        conn.close()


@app.post("/api/users")
@admin_required
def api_create_user():
    data = request.get_json(silent=True) or {}
    conn = config_db.open_db()
    try:
        try:
            user = config_db.create_user(
                conn,
                username=data.get("username", ""),
                password=data.get("password", ""),
                display_name=data.get("display_name", ""),
                role=data.get("role", "user"),
                language=get_lang(data.get("language") or g.lang),
            )
            config_db.seed_settings_for_user(conn, user["id"], use_env_defaults=False)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "user": user}), 201
    finally:
        conn.close()


@app.patch("/api/users/<int:user_id>")
@admin_required
def api_update_user(user_id):
    data = request.get_json(silent=True) or {}
    conn = config_db.open_db()
    try:
        target = config_db.get_user_by_id(conn, user_id)
        if not target:
            return jsonify({"ok": False, "error": "User not found."}), 404
        if user_id == g.user["id"] and data.get("is_active") is False:
            return jsonify({"ok": False, "error": "You cannot disable your own account."}), 400
        try:
            updated = config_db.update_user(
                conn,
                user_id,
                display_name=data.get("display_name"),
                role=data.get("role"),
                is_active=data.get("is_active"),
                password=data.get("password") or None,
                language=data.get("language"),
            )
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "user": updated})
    finally:
        conn.close()


@app.delete("/api/users/<int:user_id>")
@admin_required
def api_delete_user(user_id):
    if user_id == g.user["id"]:
        return jsonify({"ok": False, "error": "You cannot delete your own account."}), 400
    conn = config_db.open_db()
    try:
        target = config_db.get_user_by_id(conn, user_id)
        if not target:
            return jsonify({"ok": False, "error": "User not found."}), 404
        config_db.delete_user(conn, user_id)
        return jsonify({"ok": True})
    finally:
        conn.close()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
