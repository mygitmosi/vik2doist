import json
import logging
import os
import re
import signal
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import markdown as md_lib
import requests
from markdownify import MarkdownConverter

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

TODOIST_API_URL = "https://api.todoist.com/api/v1"

TODOIST_TOKEN = os.environ["TODOIST_TOKEN"]
TODOIST_PROJECT_ID = os.environ.get("TODOIST_PROJECT_ID", "").strip() or None  # Optional: leer = alle Tasks
VIKUNJA_URL = os.environ["VIKUNJA_URL"].rstrip("/")  # z. B. https://tasks.deinedomain.de
VIKUNJA_TOKEN = os.environ["VIKUNJA_TOKEN"]
VIKUNJA_PROJECT_ID = int(os.environ["VIKUNJA_PROJECT_ID"])
SYNC_INTERVAL = max(1, int(os.environ.get("SYNC_INTERVAL") or "300"))
DB_PATH = os.environ.get("DB_PATH") or "/data/sync.db"

TODOIST_HEADERS = {"Authorization": f"Bearer {TODOIST_TOKEN}"}
VIKUNJA_HEADERS = {"Authorization": f"Bearer {VIKUNJA_TOKEN}"}
_legacy_migration_done = False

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


# ---------------------------------------------------------------------------
# Markdown / HTML Konvertierung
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
    """Wandelt HTML (z. B. aus Vikunja/TipTap) sauber in Markdown um."""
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
    """Wandelt Markdown in HTML fuer Vikunjas TipTap-Editor um."""
    clean_md = to_markdown(text)
    if not clean_md:
        return ""
    return md_lib.markdown(
        clean_md,
        extensions=["fenced_code", "tables", "sane_lists"],
    ).strip()


# ---------------------------------------------------------------------------
# Normalisierung & Mapping von Task-Details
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
    """Gibt (start_date_iso, end_date_iso) zurueck, falls Todoist Dauer + Startzeit hat."""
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
    """Verlustfreier Erst-Abgleich fuer bereits verknuepfte Tasks ohne last_state."""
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


# ---------------------------------------------------------------------------
# SQLite Datenbank
# ---------------------------------------------------------------------------


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS task_map (
            todoist_id TEXT PRIMARY KEY,
            vikunja_id INTEGER UNIQUE,
            is_done INTEGER DEFAULT 0,
            last_state TEXT
        )
    """)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(task_map)").fetchall()}
    if "last_state" not in cols:
        conn.execute("ALTER TABLE task_map ADD COLUMN last_state TEXT")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS comment_map (
            todoist_comment_id TEXT PRIMARY KEY,
            vikunja_comment_id INTEGER UNIQUE,
            todoist_task_id TEXT NOT NULL,
            vikunja_task_id INTEGER NOT NULL
        )
    """)
    conn.commit()
    return conn


# ---------------------------------------------------------------------------
# Todoist API v1
# ---------------------------------------------------------------------------


def fetch_todoist_id_mappings(obj_name, obj_ids):
    mappings = {}
    for i in range(0, len(obj_ids), 50):
        chunk = ",".join(obj_ids[i:i + 50])
        r = requests.get(
            f"{TODOIST_API_URL}/id_mappings/{obj_name}/{chunk}",
            headers=TODOIST_HEADERS,
            timeout=15,
        )
        r.raise_for_status()
        for entry in r.json():
            old_id = str(entry.get("old_id", ""))
            new_id = str(entry.get("new_id", ""))
            if old_id and new_id and old_id != new_id:
                mappings[old_id] = new_id
    return mappings


def migrate_legacy_todoist_ids(conn):
    global TODOIST_PROJECT_ID, _legacy_migration_done
    if _legacy_migration_done:
        return

    if TODOIST_PROJECT_ID and TODOIST_PROJECT_ID.isdigit():
        proj_map = fetch_todoist_id_mappings("projects", [TODOIST_PROJECT_ID])
        if TODOIST_PROJECT_ID in proj_map:
            new_project_id = proj_map[TODOIST_PROJECT_ID]
            logging.info(
                "Legacy TODOIST_PROJECT_ID %s auf API-v1-ID %s migriert (bitte in .env aktualisieren)",
                TODOIST_PROJECT_ID,
                new_project_id,
            )
            TODOIST_PROJECT_ID = new_project_id

    cur = conn.cursor()
    rows = cur.execute("SELECT todoist_id FROM task_map").fetchall()
    legacy_ids = [r[0] for r in rows if r[0].isdigit()]
    if legacy_ids:
        task_map = fetch_todoist_id_mappings("tasks", legacy_ids)
        migrated = 0
        for old_id, new_id in task_map.items():
            exists = cur.execute("SELECT 1 FROM task_map WHERE todoist_id = ?", (new_id,)).fetchone()
            if not exists:
                cur.execute("UPDATE task_map SET todoist_id = ? WHERE todoist_id = ?", (new_id, old_id))
                migrated += 1
        if migrated:
            conn.commit()
            logging.info("%d Legacy-Todoist-Task-IDs auf API-v1-IDs migriert", migrated)

    _legacy_migration_done = True


def get_todoist_tasks():
    tasks = {}
    cursor = None
    while True:
        params = {"limit": 200}
        if TODOIST_PROJECT_ID:
            params["project_id"] = TODOIST_PROJECT_ID
        if cursor:
            params["cursor"] = cursor
        r = requests.get(f"{TODOIST_API_URL}/tasks", headers=TODOIST_HEADERS, params=params, timeout=15)
        r.raise_for_status()
        data = r.json()
        for t in data.get("results", []):
            tasks[str(t["id"])] = t
        cursor = data.get("next_cursor")
        if not cursor:
            break
    return tasks


def create_todoist_task(state, parent_id=None):
    payload = {
        "content": state["title"],
        "description": to_markdown(state["description"]),
        "priority": state["priority"],
        "labels": state["labels"],
    }
    if TODOIST_PROJECT_ID:
        payload["project_id"] = TODOIST_PROJECT_ID
    if parent_id:
        payload["parent_id"] = parent_id
    apply_due_to_todoist_payload(payload, state["due"], is_update=False)
    r = requests.post(f"{TODOIST_API_URL}/tasks", headers=TODOIST_HEADERS, json=payload, timeout=15)
    r.raise_for_status()
    return r.json()


def update_todoist_task(todoist_id, state, current_task):
    payload = {
        "content": state["title"],
        "description": to_markdown(state["description"]),
        "priority": state["priority"],
        "labels": state["labels"],
    }
    had_due = bool(current_task and current_task.get("due"))
    apply_due_to_todoist_payload(payload, state["due"], is_update=True, had_due=had_due)
    r = requests.post(
        f"{TODOIST_API_URL}/tasks/{todoist_id}",
        headers=TODOIST_HEADERS,
        json=payload,
        timeout=15,
    )
    r.raise_for_status()
    return r.json()


def close_todoist_task(todoist_id):
    r = requests.post(f"{TODOIST_API_URL}/tasks/{todoist_id}/close", headers=TODOIST_HEADERS, timeout=15)
    r.raise_for_status()


def reopen_todoist_task(todoist_id):
    r = requests.post(f"{TODOIST_API_URL}/tasks/{todoist_id}/reopen", headers=TODOIST_HEADERS, timeout=15)
    if r.status_code == 404:
        logging.warning("Todoist-Task %s konnte nicht wiedereroeffnet werden (404/geloescht)", todoist_id)
        return False
    r.raise_for_status()
    return True


def get_todoist_comments(todoist_task_id):
    comments = []
    cursor = None
    while True:
        params = {"task_id": todoist_task_id, "limit": 200}
        if cursor:
            params["cursor"] = cursor
        r = requests.get(f"{TODOIST_API_URL}/comments", headers=TODOIST_HEADERS, params=params, timeout=15)
        r.raise_for_status()
        data = r.json()
        comments.extend(data.get("results", []))
        cursor = data.get("next_cursor")
        if not cursor:
            break
    return comments


def create_todoist_comment(todoist_task_id, content):
    payload = {
        "task_id": todoist_task_id,
        "content": to_markdown(content),
    }
    r = requests.post(f"{TODOIST_API_URL}/comments", headers=TODOIST_HEADERS, json=payload, timeout=15)
    r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------------------
# Vikunja API v1
# ---------------------------------------------------------------------------


def get_vikunja_tasks():
    tasks = {}
    page = 1
    while True:
        r = requests.get(
            f"{VIKUNJA_URL}/api/v1/projects/{VIKUNJA_PROJECT_ID}/tasks",
            headers=VIKUNJA_HEADERS,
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


def get_vikunja_labels():
    labels = {}
    page = 1
    while True:
        r = requests.get(
            f"{VIKUNJA_URL}/api/v1/labels",
            headers=VIKUNJA_HEADERS,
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


def ensure_vikunja_label(title, label_cache):
    key = title.strip().lower()
    if key in label_cache:
        return label_cache[key]
    r = requests.put(
        f"{VIKUNJA_URL}/api/v1/labels",
        headers=VIKUNJA_HEADERS,
        json={"title": title.strip()},
        timeout=15,
    )
    r.raise_for_status()
    created = r.json()
    label_cache[key] = created
    return created


def sync_vikunja_task_labels(vikunja_id, current_labels, target_label_names, label_cache):
    existing_by_key = {}
    for lbl in current_labels or []:
        title = (lbl.get("title") or "").strip()
        if title and lbl.get("id") is not None:
            existing_by_key[title.lower()] = lbl

    target_by_key = {name.lower(): name for name in target_label_names}
    changed = False

    for key, name in target_by_key.items():
        if key not in existing_by_key:
            lbl = ensure_vikunja_label(name, label_cache)
            r = requests.put(
                f"{VIKUNJA_URL}/api/v1/tasks/{vikunja_id}/labels",
                headers=VIKUNJA_HEADERS,
                json={"label_id": lbl["id"]},
                timeout=15,
            )
            r.raise_for_status()
            existing_by_key[key] = lbl
            changed = True

    for key, lbl in list(existing_by_key.items()):
        if key not in target_by_key:
            r = requests.delete(
                f"{VIKUNJA_URL}/api/v1/tasks/{vikunja_id}/labels/{lbl['id']}",
                headers=VIKUNJA_HEADERS,
                timeout=15,
            )
            r.raise_for_status()
            del existing_by_key[key]
            changed = True

    return list(existing_by_key.values()), changed


def create_vikunja_task(state, label_cache, start_date=None, end_date=None):
    payload = {
        "title": state["title"],
        "description": markdown_to_html(state["description"]),
        "priority": todoist_to_vikunja_priority(state["priority"]),
        "due_date": canonical_due_to_vikunja(state["due"]),
    }
    if start_date and end_date:
        payload["start_date"] = start_date
        payload["end_date"] = end_date

    r = requests.put(
        f"{VIKUNJA_URL}/api/v1/projects/{VIKUNJA_PROJECT_ID}/tasks",
        headers=VIKUNJA_HEADERS,
        json=payload,
        timeout=15,
    )
    r.raise_for_status()
    v_task = r.json()
    if state["labels"]:
        attached, _ = sync_vikunja_task_labels(v_task["id"], [], state["labels"], label_cache)
        v_task["labels"] = attached
    return v_task


def update_vikunja_task(v_task, state=None, done=None, label_cache=None, start_date=None, end_date=None):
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

    r = requests.post(
        f"{VIKUNJA_URL}/api/v1/tasks/{v_task['id']}",
        headers=VIKUNJA_HEADERS,
        json=payload,
        timeout=15,
    )
    r.raise_for_status()
    updated = r.json()

    if state is not None and label_cache is not None:
        attached, _ = sync_vikunja_task_labels(
            v_task["id"],
            v_task.get("labels"),
            state["labels"],
            label_cache,
        )
        updated["labels"] = attached
    elif "labels" not in updated and "labels" in v_task:
        updated["labels"] = v_task["labels"]

    return updated


def add_vikunja_subtask_relation(parent_vikunja_id, child_vikunja_id):
    r = requests.put(
        f"{VIKUNJA_URL}/api/v1/tasks/{parent_vikunja_id}/relations",
        headers=VIKUNJA_HEADERS,
        json={"other_task_id": child_vikunja_id, "relation_kind": "subtask"},
        timeout=15,
    )
    r.raise_for_status()


def get_vikunja_comments(vikunja_task_id):
    r = requests.get(
        f"{VIKUNJA_URL}/api/v1/tasks/{vikunja_task_id}/comments",
        headers=VIKUNJA_HEADERS,
        timeout=15,
    )
    r.raise_for_status()
    return r.json() or []


def create_vikunja_comment(vikunja_task_id, content):
    r = requests.put(
        f"{VIKUNJA_URL}/api/v1/tasks/{vikunja_task_id}/comments",
        headers=VIKUNJA_HEADERS,
        json={"comment": markdown_to_html(content)},
        timeout=15,
    )
    r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------------------
# Subtask- & Kommentar-Sync
# ---------------------------------------------------------------------------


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
    """Sortiert Vikunja-Tasks so, dass Eltern-Tasks vor Unteraufgaben angelegt werden."""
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


def sync_subtask_relations(todoist_tasks, vikunja_tasks, known_todoist):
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
        parent_v_task = vikunja_tasks.get(parent_v_id)
        if not parent_v_task:
            continue
        if child_v_id not in get_vikunja_subtask_ids(parent_v_task):
            add_vikunja_subtask_relation(parent_v_id, child_v_id)
            parent_v_task.setdefault("related_tasks", {}).setdefault("subtask", []).append({"id": child_v_id})
            changes += 1
            logging.info("Unteraufgabe verknuepft in Vikunja: %s -> %s", parent_v_task.get("title"), t_task.get("content"))
    return changes


def sync_task_comments(conn, t_id, v_id, t_task):
    cur = conn.cursor()
    mapped_rows = cur.execute(
        "SELECT todoist_comment_id, vikunja_comment_id FROM comment_map WHERE todoist_task_id = ?",
        (t_id,),
    ).fetchall()
    known_t_comments = {r[0] for r in mapped_rows}
    known_v_comments = {r[1] for r in mapped_rows}
    changes = 0

    # Todoist -> Vikunja (nur abfragen wenn Kommentare existieren)
    if (t_task.get("note_count") or 0) > 0:
        t_comments = get_todoist_comments(t_id)
        for tc in t_comments:
            tc_id = str(tc["id"])
            if tc_id in known_t_comments:
                continue
            content = to_markdown(tc.get("content") or "")
            if not content:
                continue
            vc = create_vikunja_comment(v_id, content)
            vc_id = vc["id"]
            cur.execute(
                "INSERT INTO comment_map (todoist_comment_id, vikunja_comment_id, todoist_task_id, vikunja_task_id) "
                "VALUES (?, ?, ?, ?)",
                (tc_id, vc_id, t_id, v_id),
            )
            conn.commit()
            known_t_comments.add(tc_id)
            known_v_comments.add(vc_id)
            changes += 1
            logging.info("Kommentar Todoist -> Vikunja uebertragen (Task %s)", t_task.get("content"))

    # Vikunja -> Todoist
    v_comments = get_vikunja_comments(v_id)
    for vc in v_comments:
        vc_id = vc["id"]
        if vc_id in known_v_comments:
            continue
        content = to_markdown(vc.get("comment") or "")
        if not content:
            continue
        tc = create_todoist_comment(t_id, content)
        tc_id = str(tc["id"])
        cur.execute(
            "INSERT INTO comment_map (todoist_comment_id, vikunja_comment_id, todoist_task_id, vikunja_task_id) "
            "VALUES (?, ?, ?, ?)",
            (tc_id, vc_id, t_id, v_id),
        )
        conn.commit()
        known_t_comments.add(tc_id)
        known_v_comments.add(vc_id)
        changes += 1
        logging.info("Kommentar Vikunja -> Todoist uebertragen (Task %s)", t_task.get("content"))

    return changes


# ---------------------------------------------------------------------------
# Haupt-Sync
# ---------------------------------------------------------------------------


def sync(conn):
    migrate_legacy_todoist_ids(conn)
    cur = conn.cursor()
    todoist_tasks = get_todoist_tasks()
    vikunja_tasks = get_vikunja_tasks()
    label_cache = get_vikunja_labels()

    rows = cur.execute("SELECT todoist_id, vikunja_id, is_done, last_state FROM task_map").fetchall()
    known_todoist = {r[0]: (r[1], r[2], r[3]) for r in rows}
    known_vikunja = {r[1]: (r[0], r[2], r[3]) for r in rows}
    changes = 0

    # 1. Neue Tasks: Todoist -> Vikunja
    for t_id, t in todoist_tasks.items():
        if t_id not in known_todoist:
            t_state = extract_todoist_state(t)
            start_date, end_date = todoist_duration_bounds(t)
            v_task = create_vikunja_task(t_state, label_cache, start_date=start_date, end_date=end_date)
            v_id = v_task["id"]

            # Falls Todoist-Beschreibung noch rohes HTML enthielt, direkt auf Markdown bereinigen
            raw_t_desc = (t.get("description") or "").strip()
            if raw_t_desc != t_state["description"] and _HTML_TAG_RE.search(raw_t_desc):
                t = update_todoist_task(t_id, t_state, t)
                todoist_tasks[t_id] = t

            state_json = json.dumps(t_state, ensure_ascii=False, sort_keys=True)
            vikunja_tasks[v_id] = v_task
            known_todoist[t_id] = (v_id, 0, state_json)
            known_vikunja[v_id] = (t_id, 0, state_json)
            cur.execute(
                "INSERT INTO task_map (todoist_id, vikunja_id, is_done, last_state) VALUES (?, ?, 0, ?)",
                (t_id, v_id, state_json),
            )
            conn.commit()
            changes += 1
            logging.info("Todoist -> Vikunja angelegt: %s", t_state["title"])

    # 2. Neue offene Tasks: Vikunja -> Todoist (Eltern vor Unteraufgaben)
    for v_id, v in order_vikunja_tasks_parents_first(vikunja_tasks):
        if v_id not in known_vikunja and not v.get("done", False):
            v_state = extract_vikunja_state(v)
            parent_v_id = get_vikunja_parent_id(v)
            parent_t_id = known_vikunja[parent_v_id][0] if parent_v_id in known_vikunja else None
            t_task = create_todoist_task(v_state, parent_id=parent_t_id)
            t_id = str(t_task["id"])
            state_json = json.dumps(v_state, ensure_ascii=False, sort_keys=True)
            todoist_tasks[t_id] = t_task
            known_todoist[t_id] = (v_id, 0, state_json)
            known_vikunja[v_id] = (t_id, 0, state_json)
            cur.execute(
                "INSERT INTO task_map (todoist_id, vikunja_id, is_done, last_state) VALUES (?, ?, 0, ?)",
                (t_id, v_id, state_json),
            )
            conn.commit()
            changes += 1
            logging.info("Vikunja -> Todoist angelegt: %s", v_state["title"])

    # 3. Erledigt-/Wiedereroeffnet-Status & Detail-Updates abgleichen
    rows = cur.execute("SELECT todoist_id, vikunja_id, is_done, last_state FROM task_map").fetchall()
    for t_id, v_id, is_done, last_state_json in rows:
        t_task = todoist_tasks.get(t_id)
        v_task = vikunja_tasks.get(v_id)
        if not v_task:
            continue

        in_todoist = t_task is not None
        v_done = bool(v_task.get("done", False))

        # 3a. Abschluss-Status synchronisieren
        if is_done == 0:
            if not in_todoist and not v_done:
                vikunja_tasks[v_id] = update_vikunja_task(v_task, done=True)
                cur.execute("UPDATE task_map SET is_done = 1 WHERE todoist_id = ?", (t_id,))
                conn.commit()
                changes += 1
                logging.info("In Vikunja abgehakt: %s", v_task.get("title"))
                continue
            if in_todoist and v_done:
                close_todoist_task(t_id)
                todoist_tasks.pop(t_id, None)
                cur.execute("UPDATE task_map SET is_done = 1 WHERE todoist_id = ?", (t_id,))
                conn.commit()
                changes += 1
                logging.info("In Todoist abgehakt: %s", t_task.get("content"))
                continue
        else:
            # Wiedereroeffnet in Todoist -> in Vikunja wieder oeffnen
            if in_todoist and v_done:
                v_task = update_vikunja_task(v_task, done=False)
                vikunja_tasks[v_id] = v_task
                cur.execute("UPDATE task_map SET is_done = 0 WHERE todoist_id = ?", (t_id,))
                conn.commit()
                changes += 1
                logging.info("In Vikunja wiedereroeffnet: %s", v_task.get("title"))
                is_done = 0
                v_done = False
            # Wiedereroeffnet in Vikunja -> in Todoist wieder oeffnen
            elif not in_todoist and not v_done:
                if reopen_todoist_task(t_id):
                    cur.execute("UPDATE task_map SET is_done = 0 WHERE todoist_id = ?", (t_id,))
                    conn.commit()
                    changes += 1
                    logging.info("In Todoist wiedereroeffnet: %s", v_task.get("title"))
                continue
            else:
                continue

        if not in_todoist or v_done:
            continue

        # 3b. Task-Details bidirektional abgleichen (3-Wege-Diff)
        t_state = extract_todoist_state(t_task)
        v_state = extract_vikunja_state(v_task)
        base_state = json.loads(last_state_json) if last_state_json else None

        raw_t_desc = (t_task.get("description") or "").strip()
        todoist_has_raw_html = raw_t_desc != t_state["description"] and bool(_HTML_TAG_RE.search(raw_t_desc))

        if base_state is None:
            # Erst-Migration bestehender Eintraege ohne Datenverlust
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
                # Beide Seiten geaendert -> neuerer Zeitstempel gewinnt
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
            v_task = update_vikunja_task(
                v_task,
                state=target,
                label_cache=label_cache,
                start_date=start_date,
                end_date=end_date,
            )
            vikunja_tasks[v_id] = v_task
            changes += 1
            logging.info("Details Todoist -> Vikunja aktualisiert: %s", target["title"])

        if push_to_todoist:
            t_task = update_todoist_task(t_id, target, t_task)
            todoist_tasks[t_id] = t_task
            changes += 1
            logging.info("Details Vikunja -> Todoist aktualisiert: %s", target["title"])

        new_state_json = json.dumps(target, ensure_ascii=False, sort_keys=True)
        if new_state_json != last_state_json:
            cur.execute("UPDATE task_map SET last_state = ? WHERE todoist_id = ?", (new_state_json, t_id))
            conn.commit()

        # 3c. Kommentare abgleichen
        changes += sync_task_comments(conn, t_id, v_id, t_task)

    # 4. Unteraufgaben-Beziehungen (Todoist -> Vikunja) synchronisieren
    changes += sync_subtask_relations(todoist_tasks, vikunja_tasks, known_todoist)

    logging.info(
        "Sync abgeschlossen (Todoist: %d offen, Vikunja: %d gesamt, Änderungen: %d)",
        len(todoist_tasks),
        len(vikunja_tasks),
        changes,
    )


if __name__ == "__main__":
    stop_event = threading.Event()

    def handle_signal(signum, frame):
        logging.info("Stop-Signal (%s) empfangen, beende Sync-Dienst...", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    conn = init_db()
    logging.info("Sync-Dienst gestartet (Intervall: %ss)", SYNC_INTERVAL)
    while not stop_event.is_set():
        try:
            sync(conn)
        except Exception as e:
            logging.error("Fehler beim Sync: %s", e)
        stop_event.wait(SYNC_INTERVAL)
    conn.close()
