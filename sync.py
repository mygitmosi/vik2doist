import hashlib
import json
import logging
import os
import re
import secrets
import signal
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import markdown as md_lib
import requests
import urllib3.util.connection as urllib3_cn
from markdownify import MarkdownConverter
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import config_db

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

TODOIST_API_URL = "https://api.todoist.com/api/v1"
DB_PATH = os.environ.get("DB_PATH") or config_db.DEFAULT_DB_PATH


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
                # UDP connect performs a kernel route lookup without sending any packet
                probe.connect(("2001:4860:4860::8888", 53))
            finally:
                probe.close()
        except OSError:
            force = True
    if force:
        urllib3_cn.allowed_gai_family = lambda: socket.AF_INET
        logging.info("IPv6 route unavailable; preferring IPv4 for outbound HTTP connections")


def _build_http_session():
    """Create a pooled requests.Session with safe retries for transient network errors."""
    retry = Retry(
        total=3,
        connect=3,
        read=2,
        status=3,
        backoff_factor=0.6,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET", "HEAD", "OPTIONS"]),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(pool_connections=10, pool_maxsize=10, max_retries=retry)
    session = requests.Session()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


_configure_ipv4_fallback()

APPROVAL_TASK_PREFIX = "[vik2doist] Freigabe erforderlich:"
DONE_DELETE_CHECK_COOLDOWN = 120
VIKUNJA_ZERO_DATE = "0001-01-01T00:00:00Z"
_HTML_TAG_RE = re.compile(r"<[a-zA-Z][^>]*>")

WRITABLE_VIKUNJA_FIELDS = (
    "title",
    "description",
    "done",
    "due_date",
    "start_date",
    "end_date",
    "priority",
    "repeat_after",
    "repeat_mode",
    "hex_color",
    "percent_done",
    "is_favorite",
    "reminders",
    "bucket_id",
    "position",
)

# Per-user runtime caches (legacy migration check & completed-task deletion cooldown)
_legacy_migrated_users = set()
_done_delete_checked = {}


# ---------------------------------------------------------------------------
# Markdown / HTML conversion
# ---------------------------------------------------------------------------


class _TaskMarkdownConverter(MarkdownConverter):
    def convert_li(self, el, text, parent_tags=None, **kwargs):
        if el.get("data-type") == "taskItem":
            checked = str(el.get("data-checked", "")).lower() == "true"
            marker = "- [x] " if checked else "- [ ] "
            cleaned = text.strip()
            return f"{marker}{cleaned}\n" if cleaned else ""
        return super().convert_li(el, text, parent_tags=parent_tags, **kwargs)

    def convert_label(self, el, text, parent_tags=None, **kwargs):
        if el.parent and el.parent.get("data-type") == "taskItem":
            return ""
        return text


def normalize_markdown(text):
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.split("\n")]
    normalized = "\n".join(lines)
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)
    return normalized.strip()


def to_markdown(text):
    """Convert HTML (e.g., from Vikunja TipTap) into clean normalized Markdown."""
    if not text or not text.strip():
        return ""
    if _HTML_TAG_RE.search(text):
        converted = _TaskMarkdownConverter(
            heading_style="ATX",
            bullets="-",
            escape_asterisks=False,
            escape_underscores=False,
        ).convert(text)
        return normalize_markdown(converted)
    return normalize_markdown(text)


def markdown_to_html(text):
    """Convert Markdown into HTML for Vikunja's TipTap editor."""
    clean_md = to_markdown(text)
    if not clean_md:
        return ""
    return md_lib.markdown(
        clean_md,
        extensions=["fenced_code", "tables", "sane_lists"],
    ).strip()


# ---------------------------------------------------------------------------
# Task detail normalization and mapping
# ---------------------------------------------------------------------------


def parse_iso_utc(ts):
    if not ts or ts.startswith("0001-01-01"):
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_todoist_due(due):
    if not due or not isinstance(due, dict):
        return None
    raw = due.get("datetime") or due.get("date")
    if not raw:
        return None
    raw = str(raw).strip()
    if "T" not in raw:
        return raw[:10]

    s = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return raw[:10]

    if dt.tzinfo is None:
        tz_name = due.get("timezone")
        if tz_name:
            try:
                dt = dt.replace(tzinfo=ZoneInfo(tz_name))
            except ZoneInfoNotFoundError:
                dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.replace(tzinfo=timezone.utc)
    dt_utc = dt.astimezone(timezone.utc).replace(microsecond=0)
    return dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_vikunja_due(due_date):
    dt = parse_iso_utc(due_date)
    if dt is None:
        return None
    dt = dt.replace(microsecond=0)
    if dt.hour == 0 and dt.minute == 0 and dt.second == 0:
        return dt.strftime("%Y-%m-%d")
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_due_to_vikunja(due):
    if not due:
        return VIKUNJA_ZERO_DATE
    if "T" in due:
        return due
    return f"{due}T00:00:00Z"


def apply_due_to_todoist_payload(payload, due, is_update=False, had_due=False):
    if not due:
        if is_update and had_due:
            payload["due_string"] = "no date"
        return
    if "T" in due:
        payload["due_datetime"] = due
    else:
        payload["due_date"] = due


def vikunja_to_todoist_priority(priority):
    try:
        p = int(priority or 0)
    except (TypeError, ValueError):
        return 1
    if p <= 1:
        return 1
    if p >= 4:
        return 4
    return p


def todoist_to_vikunja_priority(priority):
    try:
        p = int(priority or 1)
    except (TypeError, ValueError):
        return 0
    if p <= 1:
        return 0
    return min(p, 4)


def normalize_labels(labels):
    result = set()
    for lbl in labels or []:
        if isinstance(lbl, dict):
            title = (lbl.get("title") or "").strip()
        else:
            title = str(lbl or "").strip()
        if title:
            result.add(title)
    return sorted(result)


def todoist_duration_bounds(t_task):
    """Return (start_date_iso, end_date_iso) if a Todoist task has both due time and duration."""
    due = normalize_todoist_due(t_task.get("due"))
    duration = t_task.get("duration")
    if not due or "T" not in due or not isinstance(duration, dict):
        return None, None
    amount = duration.get("amount")
    unit = duration.get("unit")
    if not isinstance(amount, int) or amount <= 0:
        return None, None
    start_dt = parse_iso_utc(due)
    if start_dt is None:
        return None, None
    if unit == "minute":
        end_dt = start_dt + timedelta(minutes=amount)
    elif unit == "day":
        end_dt = start_dt + timedelta(days=amount)
    else:
        return None, None
    return start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), end_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def extract_todoist_state(t_task):
    return {
        "title": (t_task.get("content") or "").strip(),
        "description": to_markdown(t_task.get("description") or ""),
        "priority": max(1, min(4, int(t_task.get("priority") or 1))),
        "due": normalize_todoist_due(t_task.get("due")),
        "labels": normalize_labels(t_task.get("labels")),
    }


def extract_vikunja_state(v_task):
    return {
        "title": (v_task.get("title") or "").strip(),
        "description": to_markdown(v_task.get("description") or ""),
        "priority": vikunja_to_todoist_priority(v_task.get("priority")),
        "due": normalize_vikunja_due(v_task.get("due_date")),
        "labels": normalize_labels(v_task.get("labels")),
    }


def merge_initial_states(t_state, v_state, t_updated, v_updated):
    """Non-destructive initial merge for mapped tasks that do not have a saved last_state yet."""
    t_newer = (t_updated or datetime.min.replace(tzinfo=timezone.utc)) >= (
        v_updated or datetime.min.replace(tzinfo=timezone.utc)
    )
    merged = {}

    if t_state["title"] == v_state["title"]:
        merged["title"] = t_state["title"]
    else:
        merged["title"] = t_state["title"] if t_newer else v_state["title"]

    if t_state["description"] == v_state["description"]:
        merged["description"] = t_state["description"]
    elif not t_state["description"]:
        merged["description"] = v_state["description"]
    elif not v_state["description"]:
        merged["description"] = t_state["description"]
    else:
        merged["description"] = t_state["description"] if t_newer else v_state["description"]

    if t_state["priority"] == v_state["priority"]:
        merged["priority"] = t_state["priority"]
    elif t_state["priority"] == 1:
        merged["priority"] = v_state["priority"]
    elif v_state["priority"] == 1:
        merged["priority"] = t_state["priority"]
    else:
        merged["priority"] = t_state["priority"] if t_newer else v_state["priority"]

    if t_state["due"] == v_state["due"]:
        merged["due"] = t_state["due"]
    elif t_state["due"] is None:
        merged["due"] = v_state["due"]
    elif v_state["due"] is None:
        merged["due"] = t_state["due"]
    else:
        merged["due"] = t_state["due"] if t_newer else v_state["due"]

    merged["labels"] = sorted(set(t_state["labels"]) | set(v_state["labels"]))
    return merged


def get_vikunja_parent_id(v_task):
    rel = v_task.get("related_tasks") or {}
    parents = rel.get("parenttask") or []
    if parents and isinstance(parents, list) and isinstance(parents[0], dict):
        return parents[0].get("id")
    return None


def get_vikunja_subtask_ids(v_task):
    rel = v_task.get("related_tasks") or {}
    subs = rel.get("subtask") or []
    return {s["id"] for s in subs if isinstance(s, dict) and "id" in s}


def order_vikunja_tasks_parents_first(vikunja_tasks):
    """Order Vikunja tasks topologically so parent tasks are created before subtasks."""
    remaining = dict(vikunja_tasks)
    ordered = []
    seen = set()
    while remaining:
        progressed = False
        for v_id in list(remaining.keys()):
            parent_id = get_vikunja_parent_id(remaining[v_id])
            if parent_id is None or parent_id in seen or parent_id not in remaining:
                ordered.append((v_id, remaining.pop(v_id)))
                seen.add(v_id)
                progressed = True
        if not progressed:
            for v_id, v in remaining.items():
                ordered.append((v_id, v))
            break
    return ordered


def _cached_task_title(last_state_json, fallback):
    if last_state_json:
        try:
            title = json.loads(last_state_json).get("title")
            if title:
                return title
        except (ValueError, TypeError, AttributeError):
            pass
    return str(fallback)


def compute_plan_hash(operations):
    canonical = sorted(
        (
            op.get("action", ""),
            op.get("direction", ""),
            op.get("project_label", ""),
            op.get("title", ""),
        )
        for op in operations
    )
    raw = json.dumps(canonical, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Isolated per-user sync engine
# ---------------------------------------------------------------------------


class UserSyncContext:
    """Encapsulates all credentials, configuration, and API calls for a single user."""

    def __init__(self, conn, user_id, username, cfg):
        self.conn = conn
        self.user_id = int(user_id)
        self.username = username
        self.todoist_token = cfg["TODOIST_TOKEN"]
        self.todoist_project_ids = list(cfg["TODOIST_PROJECT_IDS"])
        self.vikunja_url = cfg["VIKUNJA_URL"]
        self.vikunja_token = cfg["VIKUNJA_TOKEN"]
        self.vikunja_project_ids = [int(v) for v in cfg["VIKUNJA_PROJECT_IDS"] if str(v).isdigit()]
        self.mirror_all_projects = bool(cfg["MIRROR_ALL_PROJECTS"])
        self.approval_enabled = bool(cfg["APPROVAL_ENABLED"])
        self.approval_threshold = int(cfg["APPROVAL_THRESHOLD"])
        self.approval_inbox_target = cfg["APPROVAL_INBOX_TARGET"]
        self.web_base_url = cfg["WEB_BASE_URL"]
        self.sync_interval = int(cfg["SYNC_INTERVAL"])

        self.todoist_headers = {"Authorization": f"Bearer {self.todoist_token}"}
        self.vikunja_headers = {"Authorization": f"Bearer {self.vikunja_token}"}
        self.http = _build_http_session()

    def missing_fields(self):
        missing = []
        if not self.todoist_token:
            missing.append("TODOIST_TOKEN")
        if not self.vikunja_url:
            missing.append("VIKUNJA_URL")
        if not self.vikunja_token:
            missing.append("VIKUNJA_TOKEN")
        return missing

    # --- Todoist API v1 ---

    def fetch_todoist_id_mappings(self, obj_name, obj_ids):
        mappings = {}
        for i in range(0, len(obj_ids), 50):
            chunk = ",".join(obj_ids[i:i + 50])
            r = self.http.get(
                f"{TODOIST_API_URL}/id_mappings/{obj_name}/{chunk}",
                headers=self.todoist_headers,
                timeout=15,
            )
            r.raise_for_status()
            for entry in r.json():
                old_id = str(entry.get("old_id", ""))
                new_id = str(entry.get("new_id", ""))
                if old_id and new_id and old_id != new_id:
                    mappings[old_id] = new_id
        return mappings

    def migrate_legacy_todoist_ids(self):
        if self.user_id in _legacy_migrated_users:
            return

        legacy_proj_ids = [pid for pid in self.todoist_project_ids if pid.isdigit()]
        if legacy_proj_ids:
            proj_map = self.fetch_todoist_id_mappings("projects", legacy_proj_ids)
            if proj_map:
                updated_ids = [proj_map.get(pid, pid) for pid in self.todoist_project_ids]
                logging.info("[%s] Migrated legacy Todoist project IDs: %s", self.username, proj_map)
                self.todoist_project_ids = updated_ids
                config_db.save_settings(self.conn, {"TODOIST_PROJECT_IDS": updated_ids}, self.user_id)

        cur = self.conn.cursor()
        rows = cur.execute(
            "SELECT todoist_id FROM task_map WHERE user_id = ?",
            (self.user_id,),
        ).fetchall()
        legacy_ids = [r[0] for r in rows if r[0].isdigit()]
        if legacy_ids:
            task_map = self.fetch_todoist_id_mappings("tasks", legacy_ids)
            migrated = 0
            for old_id, new_id in task_map.items():
                exists = cur.execute(
                    "SELECT 1 FROM task_map WHERE user_id = ? AND todoist_id = ?",
                    (self.user_id, new_id),
                ).fetchone()
                if not exists:
                    cur.execute(
                        "UPDATE task_map SET todoist_id = ? WHERE user_id = ? AND todoist_id = ?",
                        (new_id, self.user_id, old_id),
                    )
                    migrated += 1
            if migrated:
                self.conn.commit()
                logging.info("[%s] Migrated %d legacy Todoist task IDs to API v1", self.username, migrated)

        _legacy_migrated_users.add(self.user_id)

    def get_todoist_projects(self):
        projects = {}
        cursor = None
        while True:
            params = {"limit": 200}
            if cursor:
                params["cursor"] = cursor
            r = self.http.get(
                f"{TODOIST_API_URL}/projects",
                headers=self.todoist_headers,
                params=params,
                timeout=15,
            )
            r.raise_for_status()
            data = r.json()
            for p in data.get("results", []):
                if p.get("is_archived") or p.get("is_deleted"):
                    continue
                projects[str(p["id"])] = p
            cursor = data.get("next_cursor")
            if not cursor:
                break
        return projects

    def create_todoist_project(self, name):
        r = self.http.post(
            f"{TODOIST_API_URL}/projects",
            headers=self.todoist_headers,
            json={"name": name},
            timeout=15,
        )
        r.raise_for_status()
        return r.json()

    def get_todoist_tasks(self, project_id=None):
        tasks = {}
        cursor = None
        while True:
            params = {"limit": 200}
            if project_id:
                params["project_id"] = project_id
            if cursor:
                params["cursor"] = cursor
            r = self.http.get(
                f"{TODOIST_API_URL}/tasks",
                headers=self.todoist_headers,
                params=params,
                timeout=15,
            )
            r.raise_for_status()
            data = r.json()
            for t in data.get("results", []):
                tasks[str(t["id"])] = t
            cursor = data.get("next_cursor")
            if not cursor:
                break
        return tasks

    def create_todoist_task(self, state, project_id=None, parent_id=None):
        payload = {
            "content": state["title"],
            "description": to_markdown(state["description"]),
            "priority": state["priority"],
            "labels": state["labels"],
        }
        if project_id:
            payload["project_id"] = project_id
        if parent_id:
            payload["parent_id"] = parent_id
        apply_due_to_todoist_payload(payload, state["due"], is_update=False)
        r = self.http.post(
            f"{TODOIST_API_URL}/tasks",
            headers=self.todoist_headers,
            json=payload,
            timeout=15,
        )
        r.raise_for_status()
        return r.json()

    def update_todoist_task(self, todoist_id, state, current_task):
        payload = {
            "content": state["title"],
            "description": to_markdown(state["description"]),
            "priority": state["priority"],
            "labels": state["labels"],
        }
        had_due = bool(current_task and current_task.get("due"))
        apply_due_to_todoist_payload(payload, state["due"], is_update=True, had_due=had_due)
        r = self.http.post(
            f"{TODOIST_API_URL}/tasks/{todoist_id}",
            headers=self.todoist_headers,
            json=payload,
            timeout=15,
        )
        r.raise_for_status()
        return r.json()

    def get_todoist_task(self, todoist_id):
        """Return (status, task_or_None) where status is 'active', 'completed', or 'deleted'."""
        r = self.http.get(
            f"{TODOIST_API_URL}/tasks/{todoist_id}",
            headers=self.todoist_headers,
            timeout=15,
        )
        if r.status_code == 404:
            return "deleted", None
        r.raise_for_status()
        data = r.json()
        if data.get("is_deleted"):
            return "deleted", None
        if data.get("checked") or data.get("completed_at"):
            return "completed", data
        return "active", data

    def delete_todoist_task(self, todoist_id):
        r = self.http.delete(
            f"{TODOIST_API_URL}/tasks/{todoist_id}",
            headers=self.todoist_headers,
            timeout=15,
        )
        if r.status_code == 404:
            return
        r.raise_for_status()

    def close_todoist_task(self, todoist_id):
        r = self.http.post(
            f"{TODOIST_API_URL}/tasks/{todoist_id}/close",
            headers=self.todoist_headers,
            timeout=15,
        )
        r.raise_for_status()

    def reopen_todoist_task(self, todoist_id):
        r = self.http.post(
            f"{TODOIST_API_URL}/tasks/{todoist_id}/reopen",
            headers=self.todoist_headers,
            timeout=15,
        )
        if r.status_code == 404:
            logging.warning("[%s] Todoist task %s could not be reopened (404/deleted)", self.username, todoist_id)
            return False
        r.raise_for_status()
        return True

    def get_todoist_comments(self, todoist_task_id):
        comments = []
        cursor = None
        while True:
            params = {"task_id": todoist_task_id, "limit": 200}
            if cursor:
                params["cursor"] = cursor
            r = self.http.get(
                f"{TODOIST_API_URL}/comments",
                headers=self.todoist_headers,
                params=params,
                timeout=15,
            )
            r.raise_for_status()
            data = r.json()
            comments.extend(data.get("results", []))
            cursor = data.get("next_cursor")
            if not cursor:
                break
        return comments

    def create_todoist_comment(self, todoist_task_id, content):
        payload = {"task_id": todoist_task_id, "content": to_markdown(content)}
        r = self.http.post(
            f"{TODOIST_API_URL}/comments",
            headers=self.todoist_headers,
            json=payload,
            timeout=15,
        )
        r.raise_for_status()
        return r.json()

    # --- Vikunja API v1 ---

    def get_vikunja_projects(self):
        projects = {}
        page = 1
        while True:
            r = self.http.get(
                f"{self.vikunja_url}/api/v1/projects",
                headers=self.vikunja_headers,
                params={"per_page": 50, "page": page},
                timeout=15,
            )
            r.raise_for_status()
            batch = r.json() or []
            for p in batch:
                pid = p.get("id")
                if not isinstance(pid, int) or pid <= 0 or p.get("is_archived"):
                    continue
                projects[pid] = p
            total_pages = int(r.headers.get("X-Pagination-Total-Pages") or 1)
            if page >= total_pages or not batch:
                break
            page += 1
        return projects

    def create_vikunja_project(self, title):
        r = self.http.put(
            f"{self.vikunja_url}/api/v1/projects",
            headers=self.vikunja_headers,
            json={"title": title},
            timeout=15,
        )
        r.raise_for_status()
        return r.json()

    def get_vikunja_tasks(self, project_id):
        tasks = {}
        page = 1
        while True:
            r = self.http.get(
                f"{self.vikunja_url}/api/v1/projects/{project_id}/tasks",
                headers=self.vikunja_headers,
                params={"per_page": 50, "page": page},
                timeout=15,
            )
            r.raise_for_status()
            batch = r.json() or []
            for t in batch:
                tasks[t["id"]] = t
            total_pages = int(r.headers.get("X-Pagination-Total-Pages") or 1)
            if page >= total_pages or not batch:
                break
            page += 1
        return tasks

    def get_vikunja_labels(self):
        labels = {}
        page = 1
        while True:
            r = self.http.get(
                f"{self.vikunja_url}/api/v1/labels",
                headers=self.vikunja_headers,
                params={"per_page": 50, "page": page},
                timeout=15,
            )
            r.raise_for_status()
            batch = r.json() or []
            for lbl in batch:
                title = (lbl.get("title") or "").strip()
                if title:
                    labels[title.lower()] = lbl
            total_pages = int(r.headers.get("X-Pagination-Total-Pages") or 1)
            if page >= total_pages or not batch:
                break
            page += 1
        return labels

    def ensure_vikunja_label(self, title, label_cache):
        key = title.strip().lower()
        if key in label_cache:
            return label_cache[key]
        r = self.http.put(
            f"{self.vikunja_url}/api/v1/labels",
            headers=self.vikunja_headers,
            json={"title": title.strip()},
            timeout=15,
        )
        r.raise_for_status()
        created = r.json()
        label_cache[key] = created
        return created

    def sync_vikunja_task_labels(self, vikunja_id, current_labels, target_label_names, label_cache):
        existing_by_key = {}
        for lbl in current_labels or []:
            title = (lbl.get("title") or "").strip()
            if title and lbl.get("id") is not None:
                existing_by_key[title.lower()] = lbl

        target_by_key = {name.lower(): name for name in target_label_names}
        changed = False

        for key, name in target_by_key.items():
            if key not in existing_by_key:
                lbl = self.ensure_vikunja_label(name, label_cache)
                r = self.http.put(
                    f"{self.vikunja_url}/api/v1/tasks/{vikunja_id}/labels",
                    headers=self.vikunja_headers,
                    json={"label_id": lbl["id"]},
                    timeout=15,
                )
                r.raise_for_status()
                existing_by_key[key] = lbl
                changed = True

        for key, lbl in list(existing_by_key.items()):
            if key not in target_by_key:
                r = self.http.delete(
                    f"{self.vikunja_url}/api/v1/tasks/{vikunja_id}/labels/{lbl['id']}",
                    headers=self.vikunja_headers,
                    timeout=15,
                )
                r.raise_for_status()
                del existing_by_key[key]
                changed = True

        return list(existing_by_key.values()), changed

    def create_vikunja_task(self, state, project_id, label_cache, start_date=None, end_date=None):
        payload = {
            "title": state["title"],
            "description": markdown_to_html(state["description"]),
            "priority": todoist_to_vikunja_priority(state["priority"]),
            "due_date": canonical_due_to_vikunja(state["due"]),
        }
        if start_date and end_date:
            payload["start_date"] = start_date
            payload["end_date"] = end_date

        r = self.http.put(
            f"{self.vikunja_url}/api/v1/projects/{project_id}/tasks",
            headers=self.vikunja_headers,
            json=payload,
            timeout=15,
        )
        r.raise_for_status()
        v_task = r.json()
        if state["labels"]:
            attached, _ = self.sync_vikunja_task_labels(v_task["id"], [], state["labels"], label_cache)
            v_task["labels"] = attached
        return v_task

    def update_vikunja_task(self, v_task, state=None, done=None, label_cache=None, start_date=None, end_date=None):
        payload = {k: v_task[k] for k in WRITABLE_VIKUNJA_FIELDS if k in v_task and v_task[k] is not None}

        if state is not None:
            payload["title"] = state["title"]
            payload["description"] = markdown_to_html(state["description"])
            current_norm_prio = vikunja_to_todoist_priority(v_task.get("priority"))
            if state["priority"] != current_norm_prio:
                payload["priority"] = todoist_to_vikunja_priority(state["priority"])
            payload["due_date"] = canonical_due_to_vikunja(state["due"])

        if done is not None:
            payload["done"] = done
        if start_date and end_date:
            payload["start_date"] = start_date
            payload["end_date"] = end_date

        r = self.http.post(
            f"{self.vikunja_url}/api/v1/tasks/{v_task['id']}",
            headers=self.vikunja_headers,
            json=payload,
            timeout=15,
        )
        r.raise_for_status()
        updated = r.json()

        if state is not None and label_cache is not None:
            attached, _ = self.sync_vikunja_task_labels(
                v_task["id"],
                v_task.get("labels"),
                state["labels"],
                label_cache,
            )
            updated["labels"] = attached
        elif "labels" not in updated and "labels" in v_task:
            updated["labels"] = v_task["labels"]

        # Vikunja's task update response omits related_tasks; preserve existing links
        if not updated.get("related_tasks") and v_task.get("related_tasks"):
            updated["related_tasks"] = v_task["related_tasks"]

        return updated

    def get_vikunja_task(self, vikunja_id):
        """Return task dict or None if deleted (HTTP 404)."""
        r = self.http.get(
            f"{self.vikunja_url}/api/v1/tasks/{vikunja_id}",
            headers=self.vikunja_headers,
            timeout=15,
        )
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    def delete_vikunja_task(self, vikunja_id):
        r = self.http.delete(
            f"{self.vikunja_url}/api/v1/tasks/{vikunja_id}",
            headers=self.vikunja_headers,
            timeout=15,
        )
        if r.status_code == 404:
            return
        r.raise_for_status()

    def add_vikunja_subtask_relation(self, parent_vikunja_id, child_vikunja_id):
        """Link a subtask in Vikunja. Returns True if created, False if already present (HTTP 409)."""
        if parent_vikunja_id == child_vikunja_id:
            return False
        r = self.http.put(
            f"{self.vikunja_url}/api/v1/tasks/{parent_vikunja_id}/relations",
            headers=self.vikunja_headers,
            json={"other_task_id": child_vikunja_id, "relation_kind": "subtask"},
            timeout=15,
        )
        if r.status_code == 409:
            logging.debug(
                "[%s] Vikunja subtask relation %s -> %s already exists (HTTP 409); skipping",
                self.username,
                parent_vikunja_id,
                child_vikunja_id,
            )
            return False
        r.raise_for_status()
        return True

    def get_vikunja_comments(self, vikunja_task_id):
        r = self.http.get(
            f"{self.vikunja_url}/api/v1/tasks/{vikunja_task_id}/comments",
            headers=self.vikunja_headers,
            timeout=15,
        )
        r.raise_for_status()
        return r.json() or []

    def create_vikunja_comment(self, vikunja_task_id, content):
        r = self.http.put(
            f"{self.vikunja_url}/api/v1/tasks/{vikunja_task_id}/comments",
            headers=self.vikunja_headers,
            json={"comment": markdown_to_html(content)},
            timeout=15,
        )
        r.raise_for_status()
        return r.json()

    # --- Subtasks, comments, and mappings ---

    def remove_task_mapping(self, t_id, v_id, known_todoist, known_vikunja):
        cur = self.conn.cursor()
        cur.execute(
            "DELETE FROM comment_map WHERE user_id = ? AND (todoist_task_id = ? OR vikunja_task_id = ?)",
            (self.user_id, t_id, v_id),
        )
        cur.execute(
            "DELETE FROM task_map WHERE user_id = ? AND todoist_id = ?",
            (self.user_id, t_id),
        )
        self.conn.commit()
        known_todoist.pop(t_id, None)
        known_vikunja.pop(v_id, None)
        _done_delete_checked.pop((self.user_id, t_id), None)

    def filter_approval_tasks(self, todoist_tasks, vikunja_tasks):
        ignored_t, ignored_v = config_db.get_approval_task_ids(self.conn, self.user_id)
        for t_id in list(todoist_tasks.keys()):
            title = (todoist_tasks[t_id].get("content") or "").strip()
            if t_id in ignored_t or title.startswith(APPROVAL_TASK_PREFIX):
                todoist_tasks.pop(t_id, None)
        for v_id in list(vikunja_tasks.keys()):
            title = (vikunja_tasks[v_id].get("title") or "").strip()
            if v_id in ignored_v or title.startswith(APPROVAL_TASK_PREFIX):
                vikunja_tasks.pop(v_id, None)

    def sync_subtask_relations(self, todoist_tasks, vikunja_tasks, known_todoist, v_proj_id, project_label=""):
        changes = 0
        for t_id, t_task in todoist_tasks.items():
            parent_t_id = t_task.get("parent_id")
            if not parent_t_id:
                continue
            parent_t_id = str(parent_t_id)
            if t_id not in known_todoist or parent_t_id not in known_todoist:
                continue
            child_v_id = known_todoist[t_id][0]
            parent_v_id = known_todoist[parent_t_id][0]
            if child_v_id == parent_v_id:
                continue
            parent_v_task = vikunja_tasks.get(parent_v_id)
            if not parent_v_task:
                continue
            child_v_task = vikunja_tasks.get(child_v_id)
            already_linked = (
                child_v_id in get_vikunja_subtask_ids(parent_v_task)
                or (child_v_task is not None and get_vikunja_parent_id(child_v_task) == parent_v_id)
            )
            if not already_linked:
                created = self.add_vikunja_subtask_relation(parent_v_id, child_v_id)
                rel = parent_v_task.get("related_tasks")
                if not isinstance(rel, dict):
                    rel = {}
                    parent_v_task["related_tasks"] = rel
                subtasks = rel.get("subtask")
                if not isinstance(subtasks, list):
                    subtasks = []
                    rel["subtask"] = subtasks
                if not any(isinstance(s, dict) and s.get("id") == child_v_id for s in subtasks):
                    subtasks.append({"id": child_v_id})
                if created:
                    changes += 1
                    logging.info("[%s] Linked subtask in Vikunja: %s -> %s", self.username, parent_v_task.get("title"), t_task.get("content"))
                    config_db.record_activity_event(
                        self.conn,
                        self.user_id,
                        action="subtask",
                        direction="todoist_to_vikunja",
                        vikunja_project_id=v_proj_id,
                        project_label=project_label,
                        task_title=t_task.get("content") or "",
                        details=f"Subtask of {parent_v_task.get('title') or ''}",
                    )
        return changes

    def sync_task_comments(self, t_id, v_id, t_task, v_proj_id, project_label=""):
        cur = self.conn.cursor()
        mapped_rows = cur.execute(
            "SELECT todoist_comment_id, vikunja_comment_id FROM comment_map "
            "WHERE user_id = ? AND todoist_task_id = ?",
            (self.user_id, t_id),
        ).fetchall()
        known_t_comments = {r[0] for r in mapped_rows}
        known_v_comments = {r[1] for r in mapped_rows}
        changes = 0

        # Todoist -> Vikunja (fetch only if task has comments)
        if (t_task.get("note_count") or 0) > 0:
            t_comments = self.get_todoist_comments(t_id)
            for tc in t_comments:
                tc_id = str(tc["id"])
                if tc_id in known_t_comments:
                    continue
                content = to_markdown(tc.get("content") or "")
                if not content:
                    continue
                vc = self.create_vikunja_comment(v_id, content)
                vc_id = vc["id"]
                cur.execute(
                    "INSERT INTO comment_map (user_id, todoist_comment_id, vikunja_comment_id, todoist_task_id, vikunja_task_id) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (self.user_id, tc_id, vc_id, t_id, v_id),
                )
                self.conn.commit()
                known_t_comments.add(tc_id)
                known_v_comments.add(vc_id)
                changes += 1
                config_db.record_activity_event(
                    self.conn,
                    self.user_id,
                    action="comment",
                    direction="todoist_to_vikunja",
                    vikunja_project_id=v_proj_id,
                    project_label=project_label,
                    task_title=t_task.get("content") or "",
                    details="Comment synced to Vikunja",
                )

        # Vikunja -> Todoist
        v_comments = self.get_vikunja_comments(v_id)
        for vc in v_comments:
            vc_id = vc["id"]
            if vc_id in known_v_comments:
                continue
            content = to_markdown(vc.get("comment") or "")
            if not content:
                continue
            tc = self.create_todoist_comment(t_id, content)
            tc_id = str(tc["id"])
            cur.execute(
                "INSERT INTO comment_map (user_id, todoist_comment_id, vikunja_comment_id, todoist_task_id, vikunja_task_id) "
                "VALUES (?, ?, ?, ?, ?)",
                (self.user_id, tc_id, vc_id, t_id, v_id),
            )
            self.conn.commit()
            known_t_comments.add(tc_id)
            known_v_comments.add(vc_id)
            changes += 1
            config_db.record_activity_event(
                self.conn,
                self.user_id,
                action="comment",
                direction="vikunja_to_todoist",
                vikunja_project_id=v_proj_id,
                project_label=project_label,
                task_title=t_task.get("content") or "",
                details="Comment synced to Todoist",
            )

        return changes

    # --- 1:1 Project pairing ---

    def resolve_sync_project_pairs(self):
        """Resolve all 1:1 project pairs and auto-create missing counterpart projects."""
        t_projects = self.get_todoist_projects()
        v_projects = self.get_vikunja_projects()

        v_by_name = {(p.get("title") or "").strip().lower(): p for p in v_projects.values() if p.get("title")}
        t_by_name = {(p.get("name") or "").strip().lower(): p for p in t_projects.values() if p.get("name")}
        v_inbox = v_by_name.get("inbox") or v_projects.get(1)
        t_inbox = next(
            (p for p in t_projects.values() if p.get("inbox_project") or p.get("is_inbox_project")),
            t_by_name.get("inbox"),
        )

        mirror_all = self.mirror_all_projects or (not self.todoist_project_ids and not self.vikunja_project_ids)

        # Direct 1:1 pair when exactly one project is explicitly selected on each side
        if not mirror_all and len(self.todoist_project_ids) == 1 and len(self.vikunja_project_ids) == 1:
            t_id = self.todoist_project_ids[0]
            v_id = self.vikunja_project_ids[0]
            if t_id in t_projects and v_id in v_projects:
                t_name = (t_projects[t_id].get("name") or t_id).strip()
                v_name = (v_projects[v_id].get("title") or f"Project #{v_id}").strip()
                config_db.upsert_project_mapping(self.conn, self.user_id, t_id, v_id, t_name, v_name)
                return [(t_id, t_name, v_id, v_name)]

        target_t_ids = list(t_projects.keys()) if mirror_all else [tid for tid in self.todoist_project_ids if tid in t_projects]
        target_v_ids = list(v_projects.keys()) if mirror_all else [vid for vid in self.vikunja_project_ids if vid in v_projects]
        target_t_set = set(target_t_ids)
        target_v_set = set(target_v_ids)

        pairs = []
        paired_t = set()
        paired_v = set()

        # 1. Reuse existing valid project_map entries for this user
        for m in config_db.get_project_mappings(self.conn, self.user_id):
            t_id = m["todoist_project_id"]
            v_id = m["vikunja_project_id"]
            if t_id not in t_projects or v_id not in v_projects:
                continue
            if t_id in paired_t or v_id in paired_v:
                continue
            if t_id in target_t_set or v_id in target_v_set:
                t_name = (t_projects[t_id].get("name") or t_id).strip()
                v_name = (v_projects[v_id].get("title") or f"Project #{v_id}").strip()
                config_db.upsert_project_mapping(self.conn, self.user_id, t_id, v_id, t_name, v_name)
                pairs.append((t_id, t_name, v_id, v_name))
                paired_t.add(t_id)
                paired_v.add(v_id)

        # 2. Match target Todoist projects to Vikunja projects (auto-creating if missing)
        for t_id in target_t_ids:
            if t_id in paired_t:
                continue
            t_proj = t_projects[t_id]
            t_name = (t_proj.get("name") or t_id).strip()
            is_inbox = bool(t_proj.get("inbox_project") or t_proj.get("is_inbox_project"))

            matched_v = None
            if is_inbox and v_inbox and v_inbox["id"] not in paired_v:
                matched_v = v_inbox
            else:
                cand = v_by_name.get(t_name.lower())
                if cand and cand["id"] not in paired_v:
                    matched_v = cand

            if matched_v is None:
                matched_v = self.create_vikunja_project(t_name)
                v_projects[matched_v["id"]] = matched_v
                v_by_name[t_name.lower()] = matched_v
                logging.info("[%s] Created 1:1 project in Vikunja: %s", self.username, t_name)
                config_db.record_activity_event(
                    self.conn,
                    self.user_id,
                    action="project",
                    direction="todoist_to_vikunja",
                    vikunja_project_id=matched_v["id"],
                    project_label=f"{t_name} ↔ {t_name}",
                    task_title=t_name,
                    details="Created 1:1 mirror project in Vikunja",
                )

            v_id = matched_v["id"]
            v_name = (matched_v.get("title") or t_name).strip()
            config_db.upsert_project_mapping(self.conn, self.user_id, t_id, v_id, t_name, v_name)
            pairs.append((t_id, t_name, v_id, v_name))
            paired_t.add(t_id)
            paired_v.add(v_id)

        # 3. Match target Vikunja projects to Todoist projects (auto-creating if missing)
        for v_id in target_v_ids:
            if v_id in paired_v:
                continue
            v_proj = v_projects[v_id]
            v_name = (v_proj.get("title") or f"Project #{v_id}").strip()

            matched_t = None
            if (v_name.lower() == "inbox" or v_id == 1) and t_inbox and str(t_inbox["id"]) not in paired_t:
                matched_t = t_inbox
            else:
                cand = t_by_name.get(v_name.lower())
                if cand and str(cand["id"]) not in paired_t:
                    matched_t = cand

            if matched_t is None:
                try:
                    matched_t = self.create_todoist_project(v_name)
                    t_projects[str(matched_t["id"])] = matched_t
                    t_by_name[v_name.lower()] = matched_t
                    logging.info("[%s] Created 1:1 project in Todoist: %s", self.username, v_name)
                    config_db.record_activity_event(
                        self.conn,
                        self.user_id,
                        action="project",
                        direction="vikunja_to_todoist",
                        vikunja_project_id=v_id,
                        project_label=f"{v_name} ↔ {v_name}",
                        task_title=v_name,
                        details="Created 1:1 mirror project in Todoist",
                    )
                except requests.RequestException as exc:
                    msg = f"Project '{v_name}' could not be created in Todoist: {exc}"
                    logging.warning("[%s] %s", self.username, msg)
                    config_db.record_activity_event(
                        self.conn,
                        self.user_id,
                        action="error",
                        direction="vikunja_to_todoist",
                        vikunja_project_id=v_id,
                        task_title=v_name,
                        details=msg,
                    )
                    continue

            t_id = str(matched_t["id"])
            t_name = (matched_t.get("name") or v_name).strip()
            config_db.upsert_project_mapping(self.conn, self.user_id, t_id, v_id, t_name, v_name)
            pairs.append((t_id, t_name, v_id, v_name))
            paired_t.add(t_id)
            paired_v.add(v_id)

        return pairs

    # --- Approval inbox task management ---

    def cleanup_decided_approval_tasks(self):
        for appr in config_db.get_approvals_to_cleanup(self.conn, self.user_id):
            if appr.get("todoist_task_id"):
                try:
                    self.delete_todoist_task(appr["todoist_task_id"])
                except requests.RequestException as exc:
                    logging.warning("[%s] Failed to clean up Todoist approval task: %s", self.username, exc)
            if appr.get("vikunja_task_id") is not None:
                try:
                    self.delete_vikunja_task(appr["vikunja_task_id"])
                except requests.RequestException as exc:
                    logging.warning("[%s] Failed to clean up Vikunja approval task: %s", self.username, exc)
            config_db.clear_approval_inbox_tasks(self.conn, appr["id"])

    def create_approval_inbox_tasks(self, token, operations):
        base = (self.web_base_url or config_db.DEFAULT_WEB_BASE_URL).rstrip("/")
        approval_url = f"{base}/approval/{token}"
        title = f"{APPROVAL_TASK_PREFIX} {len(operations)} geplante Änderungen"

        counts = {}
        for op in operations:
            act = op.get("action", "updated")
            counts[act] = counts.get(act, 0) + 1

        action_names = {
            "project": "Projects",
            "created": "Created",
            "updated": "Updated",
            "completed": "Completed",
            "reopened": "Reopened",
            "deleted": "Deleted",
        }
        summary_parts = [f"{action_names.get(k, k)}: {v}" for k, v in counts.items()]

        lines = [
            f"**{len(operations)} planned sync changes** detected (threshold: > {self.approval_threshold}).",
            "",
            "**Review, approve, or prevent changes:**",
            f"[Open approval page]({approval_url})",
            approval_url,
            "",
            f"**Summary:** {' · '.join(summary_parts)}",
            "",
            "**Preview:**",
        ]
        for op in operations[:10]:
            dir_lbl = "TD→VK" if op.get("direction") == "todoist_to_vikunja" else "VK→TD"
            act_lbl = action_names.get(op.get("action"), op.get("action", ""))
            lines.append(f"- [{dir_lbl} · {act_lbl}] {op.get('title', '')} ({op.get('project_label', '')})")
        if len(operations) > 10:
            lines.append(f"- ... and {len(operations) - 10} more changes")

        desc_md = "\n".join(lines)
        created_t_id = None
        created_v_id = None

        if self.approval_inbox_target in ("both", "todoist"):
            try:
                r = self.http.post(
                    f"{TODOIST_API_URL}/tasks",
                    headers=self.todoist_headers,
                    json={"content": title, "description": desc_md, "priority": 4},
                    timeout=15,
                )
                r.raise_for_status()
                created_t_id = str(r.json()["id"])
            except requests.RequestException as exc:
                logging.warning("[%s] Failed to create Todoist Inbox approval task: %s", self.username, exc)

        if self.approval_inbox_target in ("both", "vikunja"):
            try:
                v_projects = self.get_vikunja_projects()
                v_by_name = {(p.get("title") or "").strip().lower(): p for p in v_projects.values()}
                inbox_proj = v_by_name.get("inbox") or v_projects.get(1)
                if inbox_proj:
                    r = self.http.put(
                        f"{self.vikunja_url}/api/v1/projects/{inbox_proj['id']}/tasks",
                        headers=self.vikunja_headers,
                        json={
                            "title": title,
                            "description": markdown_to_html(desc_md),
                            "priority": 4,
                        },
                        timeout=15,
                    )
                    r.raise_for_status()
                    created_v_id = r.json()["id"]
            except requests.RequestException as exc:
                logging.warning("[%s] Failed to create Vikunja Inbox approval task: %s", self.username, exc)

        return created_t_id, created_v_id

    # --- Read-only dry-run planner ---

    def plan_sync(self):
        """Read-only dry run collecting all planned mutations without writing to either API."""
        t_projects = self.get_todoist_projects()
        v_projects = self.get_vikunja_projects()

        v_by_name = {(p.get("title") or "").strip().lower(): p for p in v_projects.values() if p.get("title")}
        t_by_name = {(p.get("name") or "").strip().lower(): p for p in t_projects.values() if p.get("name")}
        v_inbox = v_by_name.get("inbox") or v_projects.get(1)
        t_inbox = next(
            (p for p in t_projects.values() if p.get("inbox_project") or p.get("is_inbox_project")),
            t_by_name.get("inbox"),
        )

        mirror_all = self.mirror_all_projects or (not self.todoist_project_ids and not self.vikunja_project_ids)
        operations = []
        planned_pairs = []

        if not mirror_all and len(self.todoist_project_ids) == 1 and len(self.vikunja_project_ids) == 1:
            t_id = self.todoist_project_ids[0]
            v_id = self.vikunja_project_ids[0]
            if t_id in t_projects and v_id in v_projects:
                planned_pairs.append((
                    t_id,
                    (t_projects[t_id].get("name") or t_id).strip(),
                    v_id,
                    (v_projects[v_id].get("title") or f"Project #{v_id}").strip(),
                ))
        else:
            target_t_ids = list(t_projects.keys()) if mirror_all else [tid for tid in self.todoist_project_ids if tid in t_projects]
            target_v_ids = list(v_projects.keys()) if mirror_all else [vid for vid in self.vikunja_project_ids if vid in v_projects]
            target_t_set = set(target_t_ids)
            target_v_set = set(target_v_ids)
            paired_t = set()
            paired_v = set()

            for m in config_db.get_project_mappings(self.conn, self.user_id):
                t_id = m["todoist_project_id"]
                v_id = m["vikunja_project_id"]
                if t_id not in t_projects or v_id not in v_projects:
                    continue
                if t_id in paired_t or v_id in paired_v:
                    continue
                if t_id in target_t_set or v_id in target_v_set:
                    planned_pairs.append((
                        t_id,
                        (t_projects[t_id].get("name") or t_id).strip(),
                        v_id,
                        (v_projects[v_id].get("title") or f"Project #{v_id}").strip(),
                    ))
                    paired_t.add(t_id)
                    paired_v.add(v_id)

            for t_id in target_t_ids:
                if t_id in paired_t:
                    continue
                t_proj = t_projects[t_id]
                t_name = (t_proj.get("name") or t_id).strip()
                is_inbox = bool(t_proj.get("inbox_project") or t_proj.get("is_inbox_project"))
                matched_v = None
                if is_inbox and v_inbox and v_inbox["id"] not in paired_v:
                    matched_v = v_inbox
                else:
                    cand = v_by_name.get(t_name.lower())
                    if cand and cand["id"] not in paired_v:
                        matched_v = cand

                if matched_v is None:
                    operations.append({
                        "action": "project",
                        "direction": "todoist_to_vikunja",
                        "project_label": f"{t_name} ↔ {t_name}",
                        "title": t_name,
                        "details": "Create new project in Vikunja",
                    })
                    planned_pairs.append((t_id, t_name, None, t_name))
                    paired_t.add(t_id)
                else:
                    planned_pairs.append((t_id, t_name, matched_v["id"], (matched_v.get("title") or t_name).strip()))
                    paired_t.add(t_id)
                    paired_v.add(matched_v["id"])

            for v_id in target_v_ids:
                if v_id in paired_v:
                    continue
                v_proj = v_projects[v_id]
                v_name = (v_proj.get("title") or f"Project #{v_id}").strip()
                matched_t = None
                if (v_name.lower() == "inbox" or v_id == 1) and t_inbox and str(t_inbox["id"]) not in paired_t:
                    matched_t = t_inbox
                else:
                    cand = t_by_name.get(v_name.lower())
                    if cand and str(cand["id"]) not in paired_t:
                        matched_t = cand

                if matched_t is None:
                    operations.append({
                        "action": "project",
                        "direction": "vikunja_to_todoist",
                        "project_label": f"{v_name} ↔ {v_name}",
                        "title": v_name,
                        "details": "Create new project in Todoist",
                    })
                    planned_pairs.append((None, v_name, v_id, v_name))
                    paired_v.add(v_id)
                else:
                    t_id = str(matched_t["id"])
                    planned_pairs.append((t_id, (matched_t.get("name") or v_name).strip(), v_id, v_name))
                    paired_t.add(t_id)
                    paired_v.add(v_id)

        cur = self.conn.cursor()
        rows = cur.execute(
            "SELECT todoist_id, vikunja_id, is_done, last_state, vikunja_project_id "
            "FROM task_map WHERE user_id = ?",
            (self.user_id,),
        ).fetchall()
        known_todoist = {r[0]: (r[1], r[2], r[3]) for r in rows}
        known_vikunja = {r[1]: (r[0], r[2], r[3]) for r in rows}

        total_t_open = 0
        total_v_total = 0
        now_mono = time.monotonic()

        for t_proj_id, t_proj_name, v_proj_id, v_proj_name in planned_pairs:
            project_label = f"{t_proj_name} ↔ {v_proj_name}"
            todoist_tasks = self.get_todoist_tasks(project_id=t_proj_id) if t_proj_id else {}
            vikunja_tasks = self.get_vikunja_tasks(project_id=v_proj_id) if v_proj_id is not None else {}
            self.filter_approval_tasks(todoist_tasks, vikunja_tasks)

            total_t_open += len(todoist_tasks)
            total_v_total += len(vikunja_tasks)

            for t_id, t in todoist_tasks.items():
                if t_id not in known_todoist:
                    operations.append({
                        "action": "created",
                        "direction": "todoist_to_vikunja",
                        "project_label": project_label,
                        "title": (t.get("content") or "").strip(),
                        "details": "Create task in Vikunja",
                    })

            for v_id, v in vikunja_tasks.items():
                if v_id not in known_vikunja and not v.get("done", False):
                    operations.append({
                        "action": "created",
                        "direction": "vikunja_to_todoist",
                        "project_label": project_label,
                        "title": (v.get("title") or "").strip(),
                        "details": "Create task in Todoist",
                    })

            if v_proj_id is None or t_proj_id is None:
                continue

            for t_id, v_id, is_done, last_state_json, row_v_proj_id in rows:
                if row_v_proj_id is not None and row_v_proj_id != v_proj_id:
                    continue

                t_task = todoist_tasks.get(t_id)
                v_task = vikunja_tasks.get(v_id)

                if not v_task:
                    remote_v = self.get_vikunja_task(v_id)
                    if remote_v is None:
                        title = (t_task.get("content") if t_task else None) or _cached_task_title(last_state_json, t_id)
                        operations.append({
                            "action": "deleted",
                            "direction": "vikunja_to_todoist",
                            "project_label": project_label,
                            "title": title,
                            "details": "Delete task in Todoist (deleted in Vikunja)",
                        })
                    continue

                in_todoist = t_task is not None
                v_done = bool(v_task.get("done", False))

                if is_done == 0:
                    if not in_todoist:
                        t_status, _ = self.get_todoist_task(t_id)
                        if t_status == "deleted":
                            operations.append({
                                "action": "deleted",
                                "direction": "todoist_to_vikunja",
                                "project_label": project_label,
                                "title": v_task.get("title") or "",
                                "details": "Delete task in Vikunja (deleted in Todoist)",
                            })
                        elif t_status == "completed" and not v_done:
                            operations.append({
                                "action": "completed",
                                "direction": "todoist_to_vikunja",
                                "project_label": project_label,
                                "title": v_task.get("title") or "",
                                "details": "Mark task completed in Vikunja",
                            })
                        continue
                    if in_todoist and v_done:
                        operations.append({
                            "action": "completed",
                            "direction": "vikunja_to_todoist",
                            "project_label": project_label,
                            "title": t_task.get("content") or "",
                            "details": "Close task in Todoist",
                        })
                        continue
                else:
                    if in_todoist and v_done:
                        operations.append({
                            "action": "reopened",
                            "direction": "todoist_to_vikunja",
                            "project_label": project_label,
                            "title": v_task.get("title") or "",
                            "details": "Reopen task in Vikunja",
                        })
                    elif not in_todoist and not v_done:
                        t_status, _ = self.get_todoist_task(t_id)
                        if t_status == "deleted":
                            operations.append({
                                "action": "deleted",
                                "direction": "todoist_to_vikunja",
                                "project_label": project_label,
                                "title": v_task.get("title") or "",
                                "details": "Delete task in Vikunja (deleted in Todoist)",
                            })
                        else:
                            operations.append({
                                "action": "reopened",
                                "direction": "vikunja_to_todoist",
                                "project_label": project_label,
                                "title": v_task.get("title") or "",
                                "details": "Reopen task in Todoist",
                            })
                        continue
                    else:
                        last_chk = _done_delete_checked.get((self.user_id, t_id), 0.0)
                        if now_mono - last_chk >= DONE_DELETE_CHECK_COOLDOWN:
                            t_status, _ = self.get_todoist_task(t_id)
                            if t_status == "deleted":
                                operations.append({
                                    "action": "deleted",
                                    "direction": "todoist_to_vikunja",
                                    "project_label": project_label,
                                    "title": v_task.get("title") or "",
                                    "details": "Delete completed task in Vikunja",
                                })
                        continue

                if not in_todoist or v_done:
                    continue

                t_state = extract_todoist_state(t_task)
                v_state = extract_vikunja_state(v_task)
                base_state = json.loads(last_state_json) if last_state_json else None
                raw_t_desc = (t_task.get("description") or "").strip()
                todoist_has_raw_html = raw_t_desc != t_state["description"] and bool(_HTML_TAG_RE.search(raw_t_desc))

                if base_state is None:
                    target = merge_initial_states(
                        t_state, v_state,
                        parse_iso_utc(t_task.get("updated_at")),
                        parse_iso_utc(v_task.get("updated")),
                    )
                    push_v = target != v_state
                    push_t = target != t_state or todoist_has_raw_html
                elif t_state == v_state:
                    target = t_state
                    push_v = False
                    push_t = todoist_has_raw_html
                else:
                    t_changed = t_state != base_state
                    v_changed = v_state != base_state
                    if t_changed and not v_changed:
                        target = t_state
                        push_v = True
                        push_t = todoist_has_raw_html
                    elif v_changed and not t_changed:
                        target = v_state
                        push_v = False
                        push_t = True
                    else:
                        t_upd = parse_iso_utc(t_task.get("updated_at")) or datetime.min.replace(tzinfo=timezone.utc)
                        v_upd = parse_iso_utc(v_task.get("updated")) or datetime.min.replace(tzinfo=timezone.utc)
                        if t_upd >= v_upd:
                            target = t_state
                            push_v = True
                            push_t = todoist_has_raw_html
                        else:
                            target = v_state
                            push_v = False
                            push_t = True

                if push_v:
                    operations.append({
                        "action": "updated",
                        "direction": "todoist_to_vikunja",
                        "project_label": project_label,
                        "title": target["title"],
                        "details": "Update task details in Vikunja",
                    })
                if push_t:
                    operations.append({
                        "action": "updated",
                        "direction": "vikunja_to_todoist",
                        "project_label": project_label,
                        "title": target["title"],
                        "details": "Update task details in Todoist",
                    })

        return operations, total_t_open, total_v_total

    # --- Project pair sync execution ---

    def sync_project_pair(self, t_proj_id, t_proj_name, v_proj_id, v_proj_name, label_cache):
        cur = self.conn.cursor()
        project_label = f"{t_proj_name} ↔ {v_proj_name}"

        todoist_tasks = self.get_todoist_tasks(project_id=t_proj_id)
        vikunja_tasks = self.get_vikunja_tasks(project_id=v_proj_id)
        self.filter_approval_tasks(todoist_tasks, vikunja_tasks)

        rows = cur.execute(
            "SELECT todoist_id, vikunja_id, is_done, last_state, vikunja_project_id "
            "FROM task_map WHERE user_id = ?",
            (self.user_id,),
        ).fetchall()
        known_todoist = {r[0]: (r[1], r[2], r[3]) for r in rows}
        known_vikunja = {r[1]: (r[0], r[2], r[3]) for r in rows}
        changes = 0
        counters = {col: 0 for col in config_db.METRIC_COUNTER_COLUMNS}

        # 1. Create new tasks: Todoist -> Vikunja
        for t_id, t in todoist_tasks.items():
            if t_id not in known_todoist:
                t_state = extract_todoist_state(t)
                start_date, end_date = todoist_duration_bounds(t)
                v_task = self.create_vikunja_task(t_state, v_proj_id, label_cache, start_date=start_date, end_date=end_date)
                v_id = v_task["id"]

                # Clean up legacy raw HTML inside Todoist descriptions if present
                raw_t_desc = (t.get("description") or "").strip()
                if raw_t_desc != t_state["description"] and _HTML_TAG_RE.search(raw_t_desc):
                    t = self.update_todoist_task(t_id, t_state, t)
                    todoist_tasks[t_id] = t

                state_json = json.dumps(t_state, ensure_ascii=False, sort_keys=True)
                vikunja_tasks[v_id] = v_task
                known_todoist[t_id] = (v_id, 0, state_json)
                known_vikunja[v_id] = (t_id, 0, state_json)
                cur.execute(
                    "INSERT INTO task_map (user_id, todoist_id, vikunja_id, is_done, last_state, vikunja_project_id) "
                    "VALUES (?, ?, ?, 0, ?, ?)",
                    (self.user_id, t_id, v_id, state_json, v_proj_id),
                )
                self.conn.commit()
                changes += 1
                counters["created_t2v"] += 1
                logging.info("[%s][%s] Created Todoist -> Vikunja: %s", self.username, project_label, t_state["title"])
                config_db.record_activity_event(
                    self.conn,
                    self.user_id,
                    action="created",
                    direction="todoist_to_vikunja",
                    vikunja_project_id=v_proj_id,
                    project_label=project_label,
                    task_title=t_state["title"],
                    details="Created in Vikunja",
                )

        # 2. Create new open tasks: Vikunja -> Todoist (parents before subtasks)
        for v_id, v in order_vikunja_tasks_parents_first(vikunja_tasks):
            if v_id not in known_vikunja and not v.get("done", False):
                v_state = extract_vikunja_state(v)
                parent_v_id = get_vikunja_parent_id(v)
                parent_t_id = known_vikunja[parent_v_id][0] if parent_v_id in known_vikunja else None
                t_task = self.create_todoist_task(v_state, project_id=t_proj_id, parent_id=parent_t_id)
                t_id = str(t_task["id"])
                state_json = json.dumps(v_state, ensure_ascii=False, sort_keys=True)
                todoist_tasks[t_id] = t_task
                known_todoist[t_id] = (v_id, 0, state_json)
                known_vikunja[v_id] = (t_id, 0, state_json)
                cur.execute(
                    "INSERT INTO task_map (user_id, todoist_id, vikunja_id, is_done, last_state, vikunja_project_id) "
                    "VALUES (?, ?, ?, 0, ?, ?)",
                    (self.user_id, t_id, v_id, state_json, v_proj_id),
                )
                self.conn.commit()
                changes += 1
                counters["created_v2t"] += 1
                logging.info("[%s][%s] Created Vikunja -> Todoist: %s", self.username, project_label, v_state["title"])
                config_db.record_activity_event(
                    self.conn,
                    self.user_id,
                    action="created",
                    direction="vikunja_to_todoist",
                    vikunja_project_id=v_proj_id,
                    project_label=project_label,
                    task_title=v_state["title"],
                    details="Created in Todoist",
                )

        # 3. Synchronize deletions, completion/reopen status, and detail updates
        rows = cur.execute(
            "SELECT todoist_id, vikunja_id, is_done, last_state, vikunja_project_id "
            "FROM task_map WHERE user_id = ?",
            (self.user_id,),
        ).fetchall()
        now_mono = time.monotonic()
        for t_id, v_id, is_done, last_state_json, row_v_proj_id in rows:
            if row_v_proj_id is not None and row_v_proj_id != v_proj_id:
                continue

            t_task = todoist_tasks.get(t_id)
            v_task = vikunja_tasks.get(v_id)

            # 3a. Missing from current Vikunja project -> verify deleted vs different project
            if not v_task:
                remote_v = self.get_vikunja_task(v_id)
                if remote_v is None:
                    title = (t_task.get("content") if t_task else None) or _cached_task_title(last_state_json, t_id)
                    self.delete_todoist_task(t_id)
                    todoist_tasks.pop(t_id, None)
                    self.remove_task_mapping(t_id, v_id, known_todoist, known_vikunja)
                    changes += 1
                    counters["deleted_v2t"] += 1
                    logging.info("[%s][%s] Deleted in Todoist (deleted in Vikunja): %s", self.username, project_label, title)
                    config_db.record_activity_event(
                        self.conn,
                        self.user_id,
                        action="deleted",
                        direction="vikunja_to_todoist",
                        vikunja_project_id=v_proj_id,
                        project_label=project_label,
                        task_title=title,
                        details="Deleted in Todoist (removed in Vikunja)",
                    )
                else:
                    actual_proj = remote_v.get("project_id")
                    if actual_proj is not None:
                        cur.execute(
                            "UPDATE task_map SET vikunja_project_id = ? WHERE user_id = ? AND todoist_id = ?",
                            (actual_proj, self.user_id, t_id),
                        )
                        self.conn.commit()
                continue

            if row_v_proj_id != v_proj_id:
                cur.execute(
                    "UPDATE task_map SET vikunja_project_id = ? WHERE user_id = ? AND todoist_id = ?",
                    (v_proj_id, self.user_id, t_id),
                )
                self.conn.commit()

            in_todoist = t_task is not None
            v_done = bool(v_task.get("done", False))

            # 3b. Synchronize deletion, completion, and reopen states
            if is_done == 0:
                if not in_todoist:
                    t_status, _ = self.get_todoist_task(t_id)
                    if t_status == "deleted":
                        self.delete_vikunja_task(v_id)
                        vikunja_tasks.pop(v_id, None)
                        self.remove_task_mapping(t_id, v_id, known_todoist, known_vikunja)
                        changes += 1
                        counters["deleted_t2v"] += 1
                        logging.info("[%s][%s] Deleted in Vikunja (deleted in Todoist): %s", self.username, project_label, v_task.get("title"))
                        config_db.record_activity_event(
                            self.conn,
                            self.user_id,
                            action="deleted",
                            direction="todoist_to_vikunja",
                            vikunja_project_id=v_proj_id,
                            project_label=project_label,
                            task_title=v_task.get("title") or "",
                            details="Deleted in Vikunja (removed in Todoist)",
                        )
                    elif t_status == "completed":
                        if not v_done:
                            vikunja_tasks[v_id] = self.update_vikunja_task(v_task, done=True)
                            changes += 1
                            counters["completed_count"] += 1
                            logging.info("[%s][%s] Completed in Vikunja: %s", self.username, project_label, v_task.get("title"))
                            config_db.record_activity_event(
                                self.conn,
                                self.user_id,
                                action="completed",
                                direction="todoist_to_vikunja",
                                vikunja_project_id=v_proj_id,
                                project_label=project_label,
                                task_title=v_task.get("title") or "",
                                details="Marked completed in Vikunja",
                            )
                        cur.execute(
                            "UPDATE task_map SET is_done = 1 WHERE user_id = ? AND todoist_id = ?",
                            (self.user_id, t_id),
                        )
                        self.conn.commit()
                        _done_delete_checked[(self.user_id, t_id)] = now_mono
                    continue
                if in_todoist and v_done:
                    self.close_todoist_task(t_id)
                    todoist_tasks.pop(t_id, None)
                    cur.execute(
                        "UPDATE task_map SET is_done = 1 WHERE user_id = ? AND todoist_id = ?",
                        (self.user_id, t_id),
                    )
                    self.conn.commit()
                    _done_delete_checked[(self.user_id, t_id)] = now_mono
                    changes += 1
                    counters["completed_count"] += 1
                    logging.info("[%s][%s] Closed in Todoist: %s", self.username, project_label, t_task.get("content"))
                    config_db.record_activity_event(
                        self.conn,
                        self.user_id,
                        action="completed",
                        direction="vikunja_to_todoist",
                        vikunja_project_id=v_proj_id,
                        project_label=project_label,
                        task_title=t_task.get("content") or "",
                        details="Closed in Todoist",
                    )
                    continue
            else:
                if in_todoist and v_done:
                    v_task = self.update_vikunja_task(v_task, done=False)
                    vikunja_tasks[v_id] = v_task
                    cur.execute(
                        "UPDATE task_map SET is_done = 0 WHERE user_id = ? AND todoist_id = ?",
                        (self.user_id, t_id),
                    )
                    self.conn.commit()
                    _done_delete_checked.pop((self.user_id, t_id), None)
                    changes += 1
                    counters["reopened_count"] += 1
                    logging.info("[%s][%s] Reopened in Vikunja: %s", self.username, project_label, v_task.get("title"))
                    config_db.record_activity_event(
                        self.conn,
                        self.user_id,
                        action="reopened",
                        direction="todoist_to_vikunja",
                        vikunja_project_id=v_proj_id,
                        project_label=project_label,
                        task_title=v_task.get("title") or "",
                        details="Reopened in Vikunja",
                    )
                    is_done = 0
                    v_done = False
                elif not in_todoist and not v_done:
                    t_status, _ = self.get_todoist_task(t_id)
                    if t_status == "deleted":
                        self.delete_vikunja_task(v_id)
                        vikunja_tasks.pop(v_id, None)
                        self.remove_task_mapping(t_id, v_id, known_todoist, known_vikunja)
                        changes += 1
                        counters["deleted_t2v"] += 1
                        logging.info("[%s][%s] Deleted in Vikunja (deleted in Todoist): %s", self.username, project_label, v_task.get("title"))
                        config_db.record_activity_event(
                            self.conn,
                            self.user_id,
                            action="deleted",
                            direction="todoist_to_vikunja",
                            vikunja_project_id=v_proj_id,
                            project_label=project_label,
                            task_title=v_task.get("title") or "",
                            details="Deleted in Vikunja (removed in Todoist)",
                        )
                    elif self.reopen_todoist_task(t_id):
                        cur.execute(
                            "UPDATE task_map SET is_done = 0 WHERE user_id = ? AND todoist_id = ?",
                            (self.user_id, t_id),
                        )
                        self.conn.commit()
                        _done_delete_checked.pop((self.user_id, t_id), None)
                        changes += 1
                        counters["reopened_count"] += 1
                        logging.info("[%s][%s] Reopened in Todoist: %s", self.username, project_label, v_task.get("title"))
                        config_db.record_activity_event(
                            self.conn,
                            self.user_id,
                            action="reopened",
                            direction="vikunja_to_todoist",
                            vikunja_project_id=v_proj_id,
                            project_label=project_label,
                            task_title=v_task.get("title") or "",
                            details="Reopened in Todoist",
                        )
                    continue
                else:
                    last_chk = _done_delete_checked.get((self.user_id, t_id), 0.0)
                    if now_mono - last_chk >= DONE_DELETE_CHECK_COOLDOWN:
                        _done_delete_checked[(self.user_id, t_id)] = now_mono
                        t_status, _ = self.get_todoist_task(t_id)
                        if t_status == "deleted":
                            self.delete_vikunja_task(v_id)
                            vikunja_tasks.pop(v_id, None)
                            self.remove_task_mapping(t_id, v_id, known_todoist, known_vikunja)
                            changes += 1
                            counters["deleted_t2v"] += 1
                            logging.info(
                                "[%s][%s] Deleted completed task in Vikunja (deleted in Todoist): %s",
                                self.username,
                                project_label,
                                v_task.get("title"),
                            )
                            config_db.record_activity_event(
                                self.conn,
                                self.user_id,
                                action="deleted",
                                direction="todoist_to_vikunja",
                                vikunja_project_id=v_proj_id,
                                project_label=project_label,
                                task_title=v_task.get("title") or "",
                                details="Completed task deleted in Vikunja (removed in Todoist)",
                            )
                    continue

            if not in_todoist or v_done:
                continue

            # 3c. Bidirectional 3-way diff for task details
            t_state = extract_todoist_state(t_task)
            v_state = extract_vikunja_state(v_task)
            base_state = json.loads(last_state_json) if last_state_json else None

            raw_t_desc = (t_task.get("description") or "").strip()
            todoist_has_raw_html = raw_t_desc != t_state["description"] and bool(_HTML_TAG_RE.search(raw_t_desc))

            if base_state is None:
                target = merge_initial_states(
                    t_state,
                    v_state,
                    parse_iso_utc(t_task.get("updated_at")),
                    parse_iso_utc(v_task.get("updated")),
                )
                push_to_vikunja = target != v_state
                push_to_todoist = target != t_state or todoist_has_raw_html
            elif t_state == v_state:
                target = t_state
                push_to_vikunja = False
                push_to_todoist = todoist_has_raw_html
            else:
                t_changed = t_state != base_state
                v_changed = v_state != base_state
                if t_changed and not v_changed:
                    target = t_state
                    push_to_vikunja = True
                    push_to_todoist = todoist_has_raw_html
                elif v_changed and not t_changed:
                    target = v_state
                    push_to_vikunja = False
                    push_to_todoist = True
                else:
                    t_upd = parse_iso_utc(t_task.get("updated_at")) or datetime.min.replace(tzinfo=timezone.utc)
                    v_upd = parse_iso_utc(v_task.get("updated")) or datetime.min.replace(tzinfo=timezone.utc)
                    if t_upd >= v_upd:
                        target = t_state
                        push_to_vikunja = True
                        push_to_todoist = todoist_has_raw_html
                    else:
                        target = v_state
                        push_to_vikunja = False
                        push_to_todoist = True

            if push_to_vikunja:
                start_date, end_date = todoist_duration_bounds(t_task)
                v_task = self.update_vikunja_task(
                    v_task,
                    state=target,
                    label_cache=label_cache,
                    start_date=start_date,
                    end_date=end_date,
                )
                vikunja_tasks[v_id] = v_task
                changes += 1
                counters["updated_t2v"] += 1
                logging.info("[%s][%s] Updated details Todoist -> Vikunja: %s", self.username, project_label, target["title"])
                config_db.record_activity_event(
                    self.conn,
                    self.user_id,
                    action="updated",
                    direction="todoist_to_vikunja",
                    vikunja_project_id=v_proj_id,
                    project_label=project_label,
                    task_title=target["title"],
                    details="Task details updated in Vikunja",
                )

            if push_to_todoist:
                t_task = self.update_todoist_task(t_id, target, t_task)
                todoist_tasks[t_id] = t_task
                changes += 1
                counters["updated_v2t"] += 1
                logging.info("[%s][%s] Updated details Vikunja -> Todoist: %s", self.username, project_label, target["title"])
                config_db.record_activity_event(
                    self.conn,
                    self.user_id,
                    action="updated",
                    direction="vikunja_to_todoist",
                    vikunja_project_id=v_proj_id,
                    project_label=project_label,
                    task_title=target["title"],
                    details="Task details updated in Todoist",
                )

            new_state_json = json.dumps(target, ensure_ascii=False, sort_keys=True)
            if new_state_json != last_state_json:
                cur.execute(
                    "UPDATE task_map SET last_state = ? WHERE user_id = ? AND todoist_id = ?",
                    (new_state_json, self.user_id, t_id),
                )
                self.conn.commit()

            # 3d. Synchronize comments
            comment_changes = self.sync_task_comments(t_id, v_id, t_task, v_proj_id, project_label=project_label)
            changes += comment_changes
            counters["comments_synced"] += comment_changes

        # 4. Synchronize subtask relations (Todoist -> Vikunja)
        subtask_changes = self.sync_subtask_relations(
            todoist_tasks, vikunja_tasks, known_todoist, v_proj_id, project_label=project_label
        )
        changes += subtask_changes
        counters["subtasks_linked"] += subtask_changes

        pair_key = config_db.record_project_sync(
            self.conn,
            self.user_id,
            todoist_project_id=t_proj_id,
            todoist_project_name=t_proj_name,
            vikunja_project_id=v_proj_id,
            vikunja_project_name=v_proj_name,
            changes=changes,
        )
        return {
            "pair_key": pair_key,
            "todoist_open": len(todoist_tasks),
            "vikunja_total": len(vikunja_tasks),
            "changes": changes,
            "counters": counters,
        }

    def execute_sync(self):
        pairs = self.resolve_sync_project_pairs()
        label_cache = self.get_vikunja_labels()

        total_todoist_open = 0
        total_vikunja_total = 0
        total_changes = 0
        total_counters = {col: 0 for col in config_db.METRIC_COUNTER_COLUMNS}
        active_keys = []

        for t_proj_id, t_proj_name, v_proj_id, v_proj_name in pairs:
            res = self.sync_project_pair(t_proj_id, t_proj_name, v_proj_id, v_proj_name, label_cache)
            total_todoist_open += res["todoist_open"]
            total_vikunja_total += res["vikunja_total"]
            total_changes += res["changes"]
            active_keys.append(res["pair_key"])
            for col, val in res["counters"].items():
                total_counters[col] += val

        summary = (
            f"Sync completed ({len(pairs)} project(s), Todoist: {total_todoist_open} open, "
            f"Vikunja: {total_vikunja_total} total, changes: {total_changes})"
        )
        logging.info("[%s] %s", self.username, summary)
        return {
            "gate_state": "ok",
            "projects_synced": len(pairs),
            "active_project_keys": active_keys,
            "todoist_open": total_todoist_open,
            "vikunja_total": total_vikunja_total,
            "changes": total_changes,
            "counters": total_counters,
            "summary": summary,
        }

    def sync(self):
        self.migrate_legacy_todoist_ids()
        self.cleanup_decided_approval_tasks()

        approved_token_to_mark = None
        if self.approval_enabled:
            operations, t_open, v_total = self.plan_sync()
            if len(operations) > self.approval_threshold:
                plan_hash = compute_plan_hash(operations)
                existing = config_db.get_latest_approval_for_hash(self.conn, self.user_id, plan_hash)

                if existing and existing["status"] == "approved":
                    logging.info("[%s] Executing approved change batch (%d changes)", self.username, len(operations))
                    approved_token_to_mark = existing["token"]
                elif existing and existing["status"] == "rejected":
                    msg = f"{len(operations)} planned changes were prevented (token: {existing['token'][:8]}…)"
                    logging.info("[%s] %s", self.username, msg)
                    return {
                        "gate_state": "blocked",
                        "projects_synced": 0,
                        "active_project_keys": None,
                        "todoist_open": t_open,
                        "vikunja_total": v_total,
                        "changes": 0,
                        "counters": {},
                        "summary": msg,
                    }
                elif existing and existing["status"] == "pending":
                    msg = f"Waiting for approval of {len(operations)} planned changes"
                    logging.info("[%s] %s", self.username, msg)
                    return {
                        "gate_state": "pending_approval",
                        "approval_token": existing["token"],
                        "projects_synced": 0,
                        "active_project_keys": None,
                        "todoist_open": t_open,
                        "vikunja_total": v_total,
                        "changes": 0,
                        "counters": {},
                        "summary": msg,
                    }
                else:
                    config_db.expire_pending_approvals(self.conn, self.user_id)
                    self.cleanup_decided_approval_tasks()
                    token = secrets.token_urlsafe(24)
                    t_inbox_id, v_inbox_id = self.create_approval_inbox_tasks(token, operations)
                    config_db.create_pending_approval(
                        self.conn,
                        self.user_id,
                        token=token,
                        plan_hash=plan_hash,
                        operations=operations,
                        todoist_task_id=t_inbox_id,
                        vikunja_task_id=v_inbox_id,
                    )
                    msg = (
                        f"Approval required: {len(operations)} planned changes "
                        f"(threshold > {self.approval_threshold}) — Inbox task created"
                    )
                    logging.warning("[%s] %s", self.username, msg)
                    config_db.append_sync_log(self.conn, self.user_id, "WARNING", msg)
                    config_db.record_activity_event(
                        self.conn,
                        self.user_id,
                        action="approval",
                        direction="system",
                        task_title=f"{len(operations)} changes pending approval",
                        details=f"Inbox task created ({self.web_base_url}/approval/{token})",
                    )
                    return {
                        "gate_state": "pending_approval",
                        "approval_token": token,
                        "projects_synced": 0,
                        "active_project_keys": None,
                        "todoist_open": t_open,
                        "vikunja_total": v_total,
                        "changes": 0,
                        "counters": {},
                        "summary": msg,
                    }
            else:
                config_db.expire_pending_approvals(self.conn, self.user_id)
                self.cleanup_decided_approval_tasks()

        result = self.execute_sync()
        if approved_token_to_mark:
            config_db.set_approval_status(self.conn, approved_token_to_mark, "executed")
            self.cleanup_decided_approval_tasks()
            config_db.record_activity_event(
                self.conn,
                self.user_id,
                action="approval",
                direction="system",
                task_title="Approved changes executed",
                details=result["summary"],
            )
        return result


def run_user_sync_cycle(conn, user, cfg):
    """Execute one full sync cycle for a single user and persist status/metrics."""
    ctx = UserSyncContext(conn, user["id"], user["username"], cfg)
    try:
        missing = ctx.missing_fields()
        if missing:
            msg = f"Configuration incomplete ({', '.join(missing)}) — waiting for user setup"
            logging.info("[%s] %s", ctx.username, msg)
            config_db.update_sync_status(
                conn,
                ctx.user_id,
                state="unconfigured",
                last_error=msg,
                sync_interval=ctx.sync_interval,
            )
            return

        now_iso = config_db.utc_now_iso()
        config_db.update_sync_status(
            conn,
            ctx.user_id,
            state="running",
            last_sync_at=now_iso,
            sync_interval=ctx.sync_interval,
        )
        started_mono = time.monotonic()
        try:
            result = ctx.sync()
            duration_ms = int((time.monotonic() - started_mono) * 1000)
            done_iso = config_db.utc_now_iso()
            gate_state = result.get("gate_state", "ok")
            if gate_state == "pending_approval":
                config_db.update_sync_status(
                    conn,
                    ctx.user_id,
                    state="pending_approval",
                    last_sync_at=done_iso,
                    last_error=result["summary"],
                    todoist_open=result["todoist_open"],
                    vikunja_total=result["vikunja_total"],
                    last_changes=0,
                    sync_interval=ctx.sync_interval,
                )
            elif gate_state == "blocked":
                config_db.update_sync_status(
                    conn,
                    ctx.user_id,
                    state="blocked",
                    last_sync_at=done_iso,
                    last_error=result["summary"],
                    todoist_open=result["todoist_open"],
                    vikunja_total=result["vikunja_total"],
                    last_changes=0,
                    sync_interval=ctx.sync_interval,
                )
            else:
                config_db.update_sync_status(
                    conn,
                    ctx.user_id,
                    state="ok",
                    last_sync_at=done_iso,
                    last_success_at=done_iso,
                    clear_error=True,
                    todoist_open=result["todoist_open"],
                    vikunja_total=result["vikunja_total"],
                    last_changes=result["changes"],
                    sync_interval=ctx.sync_interval,
                    active_project_keys=result["active_project_keys"],
                )
                config_db.record_sync_run_metrics(
                    conn,
                    ctx.user_id,
                    success=True,
                    duration_ms=duration_ms,
                    counters=result["counters"],
                )
                if result["changes"] > 0:
                    config_db.append_sync_log(conn, ctx.user_id, "INFO", result["summary"])
        except Exception as exc:
            duration_ms = int((time.monotonic() - started_mono) * 1000)
            err_msg = f"Sync error: {exc}"
            logging.error("[%s] %s", ctx.username, err_msg)
            config_db.update_sync_status(
                conn,
                ctx.user_id,
                state="error",
                last_sync_at=config_db.utc_now_iso(),
                last_error=str(exc),
                sync_interval=ctx.sync_interval,
            )
            config_db.record_sync_run_metrics(
                conn,
                ctx.user_id,
                success=False,
                duration_ms=duration_ms,
            )
            config_db.append_sync_log(conn, ctx.user_id, "ERROR", err_msg)
            config_db.record_activity_event(
                conn,
                ctx.user_id,
                action="error",
                direction="system",
                details=str(exc),
            )
    finally:
        ctx.http.close()


def init_db():
    conn = config_db.open_db(DB_PATH)
    config_db.seed_settings_for_user(conn, 1, use_env_defaults=True)
    return conn


if __name__ == "__main__":
    stop_event = threading.Event()

    def handle_signal(signum, frame):
        logging.info("Received stop signal (%s), shutting down multi-user sync worker...", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    conn = init_db()
    logging.info("Multi-user sync worker started")
    last_run_mono = {}

    while not stop_event.is_set():
        active_users = config_db.list_active_users(conn)
        active_ids = {u["id"] for u in active_users}

        # Clean up scheduler timestamps for removed or deactivated users
        for stale_uid in list(last_run_mono.keys()):
            if stale_uid not in active_ids:
                last_run_mono.pop(stale_uid, None)

        now = time.monotonic()
        for user in active_users:
            if stop_event.is_set():
                break
            uid = user["id"]
            cfg = config_db.load_settings(conn, uid)
            triggered = config_db.consume_immediate_sync_flag(conn, uid)
            last_ts = last_run_mono.get(uid)
            due = triggered or (last_ts is None) or ((now - last_ts) >= cfg["SYNC_INTERVAL"])
            if due:
                if triggered:
                    logging.info("[%s] Immediate sync triggered", user["username"])
                run_user_sync_cycle(conn, user, cfg)
                last_run_mono[uid] = time.monotonic()

        stop_event.wait(2.0)

    conn.close()
