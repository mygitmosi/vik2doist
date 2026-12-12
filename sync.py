import os
import time
import sqlite3
import logging
import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

TODOIST_TOKEN = os.environ["TODOIST_TOKEN"]
TODOIST_PROJECT_ID = os.environ.get("TODOIST_PROJECT_ID")  # Optional: leer = alle Tasks
VIKUNJA_URL = os.environ["VIKUNJA_URL"].rstrip("/")        # z. B. https://tasks.deinedomain.de
VIKUNJA_TOKEN = os.environ["VIKUNJA_TOKEN"]
VIKUNJA_PROJECT_ID = int(os.environ["VIKUNJA_PROJECT_ID"])
SYNC_INTERVAL = int(os.environ.get("SYNC_INTERVAL", "300"))
DB_PATH = os.environ.get("DB_PATH", "/data/sync.db")

TODOIST_HEADERS = {"Authorization": f"Bearer {TODOIST_TOKEN}"}
VIKUNJA_HEADERS = {"Authorization": f"Bearer {VIKUNJA_TOKEN}"}


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS task_map (
            todoist_id TEXT PRIMARY KEY,
            vikunja_id INTEGER UNIQUE,
            is_done INTEGER DEFAULT 0
        )
    """)
    conn.commit()
    return conn


def get_todoist_tasks():
    params = {"project_id": TODOIST_PROJECT_ID} if TODOIST_PROJECT_ID else {}
    r = requests.get("https://api.todoist.com/rest/v2/tasks", headers=TODOIST_HEADERS, params=params, timeout=15)
    r.raise_for_status()
    return {str(t["id"]): t for t in r.json()}


def get_vikunja_tasks():
    r = requests.get(f"{VIKUNJA_URL}/api/v1/projects/{VIKUNJA_PROJECT_ID}/tasks", headers=VIKUNJA_HEADERS, timeout=15)
    r.raise_for_status()
    tasks = r.json() or []
    return {t["id"]: t for t in tasks}


def create_vikunja_task(title, description=""):
    payload = {"title": title, "description": description}
    r = requests.put(
        f"{VIKUNJA_URL}/api/v1/projects/{VIKUNJA_PROJECT_ID}/tasks",
        headers=VIKUNJA_HEADERS,
        json=payload,
        timeout=15,
    )
    r.raise_for_status()
    return r.json()


def update_vikunja_done(vikunja_id, done=True):
    r = requests.post(
        f"{VIKUNJA_URL}/api/v1/tasks/{vikunja_id}",
        headers=VIKUNJA_HEADERS,
        json={"done": done},
        timeout=15,
    )
    r.raise_for_status()


def create_todoist_task(content, description=""):
    payload = {"content": content, "description": description}
    if TODOIST_PROJECT_ID:
        payload["project_id"] = TODOIST_PROJECT_ID
    r = requests.post("https://api.todoist.com/rest/v2/tasks", headers=TODOIST_HEADERS, json=payload, timeout=15)
    r.raise_for_status()
    return r.json()


def close_todoist_task(todoist_id):
    r = requests.post(f"https://api.todoist.com/rest/v2/tasks/{todoist_id}/close", headers=TODOIST_HEADERS, timeout=15)
    r.raise_for_status()


def sync(conn):
    cur = conn.cursor()
    todoist_tasks = get_todoist_tasks()
    vikunja_tasks = get_vikunja_tasks()

    rows = cur.execute("SELECT todoist_id, vikunja_id, is_done FROM task_map").fetchall()
    known_todoist = {r[0]: (r[1], r[2]) for r in rows}
    known_vikunja = {r[1]: (r[0], r[2]) for r in rows}

    # 1. Neue Tasks: Todoist -> Vikunja
    for t_id, t in todoist_tasks.items():
        if t_id not in known_todoist:
            v_task = create_vikunja_task(t["content"], t.get("description", ""))
            cur.execute("INSERT INTO task_map (todoist_id, vikunja_id, is_done) VALUES (?, ?, 0)", (t_id, v_task["id"]))
            conn.commit()
            logging.info("Todoist -> Vikunja angelegt: %s", t["content"])

    # 2. Neue offene Tasks: Vikunja -> Todoist
    for v_id, v in vikunja_tasks.items():
        if v_id not in known_vikunja and not v.get("done", False):
            t_task = create_todoist_task(v["title"], v.get("description", ""))
            cur.execute("INSERT INTO task_map (todoist_id, vikunja_id, is_done) VALUES (?, ?, 0)", (str(t_task["id"]), v_id))
            conn.commit()
            logging.info("Vikunja -> Todoist angelegt: %s", v["title"])

    # 3. Erledigt-Status abgleichen
    rows = cur.execute("SELECT todoist_id, vikunja_id, is_done FROM task_map WHERE is_done = 0").fetchall()
    for t_id, v_id, _ in rows:
        in_todoist = t_id in todoist_tasks
        v_task = vikunja_tasks.get(v_id)

        # In Todoist abgehakt (nicht mehr in aktiven Tasks) -> in Vikunja abhaken
        if not in_todoist and v_task and not v_task.get("done", False):
            update_vikunja_done(v_id, True)
            cur.execute("UPDATE task_map SET is_done = 1 WHERE todoist_id = ?", (t_id,))
            conn.commit()
            logging.info("In Vikunja abgehakt: %s", v_task["title"])

        # In Vikunja abgehakt -> in Todoist schließen
        elif in_todoist and v_task and v_task.get("done", False):
            close_todoist_task(t_id)
            cur.execute("UPDATE task_map SET is_done = 1 WHERE todoist_id = ?", (t_id,))
            conn.commit()
            logging.info("In Todoist abgehakt: %s", todoist_tasks[t_id]["content"])


if __name__ == "__main__":
    conn = init_db()
    logging.info("Sync-Dienst gestartet (Intervall: %ss)", SYNC_INTERVAL)
    while True:
        try:
            sync(conn)
        except Exception as e:
            logging.error("Fehler beim Sync: %s", e)
        time.sleep(SYNC_INTERVAL)