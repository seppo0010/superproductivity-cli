"""Daily reading reminders (/leer).

The queue of things to read is the "Textos" sheet of a Drive xlsx (read-only,
via `rclone cat` + openpyxl): rows with no "Leído"/"Abandonado" date, ordered
by P, texts with a matching file in READING_DIR (what's on the Kobo) first.
A handful of them are "en curso" at once; every morning READING daily_count
(default 2) Vikunja tasks are created in the READING_PROJECT_TITLE project,
each for a different text, picking the ones assigned longest ago. Progress
itself isn't tracked (that lives in KOReader) — a reading task done just means
"read something of it today".

Pressure: a reading task left undone is moved to today the next morning and
keeps its slot, and at READING_NUDGE_HOUR a reminder lists what's still
pending. `/leer libre` skips a day (deletes today's readings, no reminder).

All reading state lives in READING_STATE_FILE and is only touched under
`_reading_lock` (held across the Vikunja calls of one operation, so the main
loop and the Telegram poll thread can't both create the day's tasks).
"""

from __future__ import annotations

import html
import io
import re
import subprocess
import threading
import time
import unicodedata
from datetime import date, datetime, timedelta
from typing import Optional

import requests

from . import config
from . import stats
from . import vikunja as vk
from .state import _load_json, _save_json, _state_lock
from .telegram_api import _telegram_call

_reading_lock = threading.RLock()

CALLBACK_ACTIONS = ("rdswap", "rdfin", "rdaban", "rdadd", "rdmore", "rdfree", "rdqueue")
_QUEUE_PAGE = 8
_TASK_MAP_KEEP_DAYS = 14
_SHEET_RETRY_SECONDS = 15 * 60


# ─── Sheet ──────────────────────────────────────────────────────────────────

_sheet_cache: dict = {"rows": None, "closed": {}, "fetched_at": 0.0, "failed_at": 0.0, "error": None}


def _fetch_sheet_rows() -> list:
    """Raw rows (tuples, header first) of the reading sheet. Raises on any
    rclone/xlsx problem."""
    import openpyxl  # only needed here; keeps the module importable in tests without it

    out = subprocess.run(
        ["rclone", "--drive-starred-only", "cat", config.READING_SHEET_REMOTE],
        capture_output=True, timeout=120, check=True,
    )
    wb = openpyxl.load_workbook(io.BytesIO(out.stdout), read_only=True, data_only=True)
    return list(wb[config.READING_SHEET_NAME].iter_rows(values_only=True))


def _sheet_items(rows) -> list:
    """Every titled row of the sheet (header first, as "P", "len", "Título",
    "Autor/a", "Leído", "Abandonado"), in sheet order, with "status" None,
    "finished" (Leído filled) or "abandoned" (Abandonado filled). `row` is
    the 1-based sheet row, used as a stable-enough id in buttons."""
    it = iter(rows)
    header = next(it, None)
    if not header:
        return []
    idx = {str(h).strip(): i for i, h in enumerate(header) if h is not None}

    def get(r, name):
        i = idx.get(name)
        return r[i] if i is not None and i < len(r) else None

    out = []
    for n, r in enumerate(it, start=2):
        title = get(r, "Título")
        if title is None or not str(title).strip():
            continue
        status = None
        if get(r, "Leído") not in (None, ""):
            status = "finished"
        elif get(r, "Abandonado") not in (None, ""):
            status = "abandoned"
        p = get(r, "P")
        pages = get(r, "len")
        out.append({
            "row": n,
            "p": float(p) if isinstance(p, (int, float)) else 99.0,
            "pages": int(pages) if isinstance(pages, (int, float)) and pages > 0 else None,
            "title": " ".join(str(title).split()),
            "author": " ".join(str(get(r, "Autor/a") or "").split()),
            "status": status,
        })
    return out


def parse_sheet(rows) -> list:
    """Unread, non-abandoned texts from the sheet's rows, in sheet order."""
    return [i for i in _sheet_items(rows) if i["status"] is None]


def sheet_closed(rows) -> dict:
    """text_key -> "finished"/"abandoned" for the rows marked in the sheet."""
    return {text_key(i["author"], i["title"]): i["status"] for i in _sheet_items(rows) if i["status"]}


def load_sheet(force: bool = False) -> list:
    """Parsed sheet rows, cached for READING_SHEET_CACHE_SECONDS. On failure
    the previous rows (or []) are returned and the error is kept in
    `_sheet_cache["error"]`; failures are retried at most every 15 min."""
    now = time.time()
    cached = _sheet_cache["rows"]
    if not force:
        if cached is not None and now - _sheet_cache["fetched_at"] < config.READING_SHEET_CACHE_SECONDS:
            return cached
        if now - _sheet_cache["failed_at"] < _SHEET_RETRY_SECONDS:
            return cached or []
    try:
        raw = _fetch_sheet_rows()
        rows, closed = parse_sheet(raw), sheet_closed(raw)
    except Exception as e:  # rclone, network, xlsx parsing: all just "couldn't read it"
        config.log.error("Could not read reading sheet %s: %s", config.READING_SHEET_REMOTE, e)
        _sheet_cache.update(failed_at=now, error=str(e) or e.__class__.__name__)
        return cached or []
    _sheet_cache.update(rows=rows, closed=closed, fetched_at=now, failed_at=0.0, error=None)
    return rows


# ─── Matching sheet rows to files ───────────────────────────────────────────

_STOPWORDS = {
    "with", "from", "what", "that", "this", "their", "about", "into", "through",
    "una", "unos", "unas", "como", "para", "desde", "sobre",
}
_KNOWN_EXTS = {"pdf", "epub", "mobi", "azw3", "djvu", "cbz", "txt"}


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _tokens(s: str, min_len: int = 4) -> list:
    return [t for t in _norm(s).split() if len(t) >= min_len and t not in _STOPWORDS]


def text_key(author: str, title: str) -> str:
    return _norm(f"{author} {title}")


def _file_stem(name: str) -> str:
    stem = name
    while "." in stem and stem.rsplit(".", 1)[1].lower() in _KNOWN_EXTS:
        stem = stem.rsplit(".", 1)[0]
    return stem


def _reading_files() -> list:
    try:
        return sorted(p.name for p in config.READING_DIR.iterdir() if p.is_file() and not p.name.startswith("."))
    except OSError:
        return []


def match_file(item: dict, filenames: list) -> Optional[str]:
    """The file in `filenames` that looks like `item` (a parsed sheet row),
    or None. Compares significant words of the title (before any ":"
    subtitle, first 6 words) against the file name: all of them must be
    there, or at least 60% when an author surname is in the name too. A
    title of one or two words also needs the author, so "Econometrics" by
    Hansen picks "Hansen - Econometrics.pdf" and "Causal Inference" by Hernán
    doesn't pick Cunningham's. Author surnames match on their first 6
    letters (Fontanarrossa/Fontanarrosa); with the author present, title
    words glued together in the name count too ("TheoryOptimumCurrency")."""
    title_toks = _tokens(item["title"].split(":")[0])[:6] or _tokens(item["title"])[:6]
    if not title_toks:
        return None
    author_prefixes = {t[:6] for t in _tokens(item.get("author") or "", min_len=3)} - {"et", "al"}
    best, best_score = None, None
    for name in filenames:
        file_toks = set(_norm(_file_stem(name)).split())
        author_hit = bool(author_prefixes & {t[:6] for t in file_toks})
        if author_hit:
            frac = sum(any(t in ft for ft in file_toks) for t in title_toks) / len(title_toks)
        else:
            frac = sum(t in file_toks for t in title_toks) / len(title_toks)
        ok = (frac == 1 and (len(title_toks) >= 3 or author_hit)) or (author_hit and frac >= 0.6)
        if not ok:
            continue
        score = (frac, author_hit, -len(name))
        if best_score is None or score > best_score:
            best, best_score = name, score
    return best


def display_name(item: dict) -> str:
    """"Autor - Título" for buttons and task titles: the title without its
    subtitle, both parts trimmed."""
    title = item["title"].split(":")[0].strip() or item["title"]
    if len(title) > 60:
        title = title[:59].rstrip() + "…"
    author = (item.get("author") or "").strip()
    if len(author) > 30:
        author = author[:29].rstrip() + "…"
    return f"{author} - {title}" if author else title


def build_queue(rows: list, state: dict, filenames: list) -> list:
    """Sheet rows that aren't in progress or already closed from the bot,
    texts with a file first, then by P and sheet order."""
    excluded = set(state["closed"]) | {a["key"] for a in state["active"] or []}
    queue = []
    for r in rows:
        key = text_key(r["author"], r["title"])
        if key in excluded:
            continue
        queue.append(dict(r, key=key, file=match_file(r, filenames)))
    queue.sort(key=lambda i: (i["file"] is None, i["p"], i["row"]))
    return queue


# ─── State ──────────────────────────────────────────────────────────────────

def _default_state() -> dict:
    return {
        "active": None,  # None until first seeded from the sheet
        "closed": {},  # key -> {"status": finished|abandoned, "date", "name"}
        "daily_count": config.READING_DEFAULT_DAILY,
        "next_id": 1,
        "today": {},  # {"date", "skipped", "nudged"}
        "tasks": {},  # str(task id) -> {"key", "date"}
        "project_id": None,
    }


def _load_state() -> dict:
    state = _default_state()
    state.update(_load_json(config.READING_STATE_FILE, {}))
    return state


def _save_state(state: dict) -> None:
    with _state_lock:
        _save_json(config.READING_STATE_FILE, state)


def _add_text(state: dict, item: dict) -> dict:
    text = {
        "id": state["next_id"],
        "key": item["key"],
        "name": display_name(item),
        "file": item.get("file"),
        "pages": item.get("pages"),
        "row": item.get("row"),
        "last_assigned": None,
    }
    state["next_id"] += 1
    if state["active"] is None:
        state["active"] = []
    state["active"].append(text)
    return text


def _ensure_active(state: dict) -> None:
    """First run: seed the texts in progress with the top of the queue."""
    if state["active"] is not None:
        return
    rows = load_sheet()
    if not rows:
        return
    state["active"] = []
    for item in build_queue(rows, state, _reading_files())[:config.READING_INITIAL_ACTIVE]:
        _add_text(state, item)


def _text_by_key(state: dict, key: str) -> Optional[dict]:
    return next((a for a in state["active"] or [] if a["key"] == key), None)


def _text_by_id(state: dict, text_id: int) -> Optional[dict]:
    return next((a for a in state["active"] or [] if a["id"] == text_id), None)


def pick_texts(active: list, n: int, exclude_keys: set, recent_first: bool = False) -> list:
    """The `n` texts in progress assigned longest ago (never-assigned
    first), skipping `exclude_keys`; ties keep the list order. With
    `recent_first`, the most recently assigned instead (never-assigned
    last): the daily pick, so what you were reading yesterday continues."""
    candidates = [a for a in active if a["key"] not in exclude_keys]
    candidates.sort(key=lambda a: a.get("last_assigned") or "", reverse=recent_first)
    return candidates[:max(0, n)]


# ─── Vikunja side ───────────────────────────────────────────────────────────

def _project_id(state: dict) -> int:
    """The reading project's id, creating the project if it doesn't exist.
    Uses _vk_get (which raises) rather than _real_projects (which swallows
    errors as []) so a Vikunja blip can't create a duplicate project."""
    projects: list = vk._vk_get("/projects")
    pid = state.get("project_id")
    if pid and any(p["id"] == pid and not p.get("is_archived") for p in projects):
        return pid
    match = next((p for p in projects if p["title"] == config.READING_PROJECT_TITLE and p["id"] > 0), None)
    if match is None:
        match = vk._vk_put("/projects", {"title": config.READING_PROJECT_TITLE})
        config.log.info("Created reading project %r (id %s)", config.READING_PROJECT_TITLE, match["id"])
    state["project_id"] = match["id"]
    return match["id"]


def _task_title(text: dict) -> str:
    title = f"📖 {text['name']}"
    if config.READING_ESTIMATE_MINUTES > 0:
        title = vk._set_estimate(title, config.READING_ESTIMATE_MINUTES)
    return title


def _task_description(text: dict) -> str:
    lines = []
    if text.get("file"):
        lines.append(f"Archivo: {html.escape(text['file'])}")
    if text.get("pages"):
        lines.append(f"Páginas: {text['pages']}")
    if text.get("row"):
        lines.append(f"Planilla: fila {text['row']}")
    return "<br>".join(lines)


def _create_reading_task(state: dict, text: dict, day: date) -> dict:
    pid = _project_id(state)
    task = vk._vk_put(f"/projects/{pid}/tasks", {
        "title": _task_title(text),
        "description": _task_description(text),
        "due_date": vk._day_to_due_iso(day),
    })
    state["tasks"][str(task["id"])] = {"key": text["key"], "date": day.isoformat()}
    text["last_assigned"] = day.isoformat()
    return task


def _recreate_task(state: dict, prev: dict) -> dict:
    """Puts back a reading task deleted by skip/abandon (for undo)."""
    task = vk._vk_put(f"/projects/{prev['project_id']}/tasks", {
        "title": prev["title"],
        "description": prev.get("description") or "",
        "due_date": prev.get("due_date") or "",
    })
    key = prev.get("_reading_key")
    if key:
        day = vk._task_local_date(task) or date.today()
        state["tasks"][str(task["id"])] = {"key": key, "date": day.isoformat()}
    return task


def _open_reading_tasks(state: dict) -> list:
    """Undone Vikunja tasks that are reading tasks this module created."""
    if not state["tasks"]:
        return []
    tasks: list = vk._vk_get("/tasks", {"filter": "done = false"})
    return [t for t in tasks if str(t["id"]) in state["tasks"]]


def _due_by(task: dict, day: date) -> bool:
    d = vk._task_local_date(task)
    return d is not None and d <= day


def _prune_task_map(state: dict, today: date) -> None:
    cutoff = (today - timedelta(days=_TASK_MAP_KEEP_DAYS)).isoformat()
    state["tasks"] = {k: v for k, v in state["tasks"].items() if v.get("date", "") >= cutoff}


def _snapshot(task: dict, state: dict) -> dict:
    snap = dict(task)
    info = state["tasks"].get(str(task["id"]))
    if info:
        snap["_reading_key"] = info["key"]
    return snap


# ─── Daily cycle ────────────────────────────────────────────────────────────

def ensure_today_readings(today: Optional[date] = None) -> bool:
    """Once a day: carry yesterday's undone readings over to today (each
    keeps its slot), then fill the remaining daily_count slots with the
    texts in progress read most recently (so a text continues day after day
    until it's finished, abandoned or swapped), after closing the texts
    marked Leído/Abandonado in the sheet. Returns True if it ran.
    Raises RequestException; the state is saved even on a partial failure
    (so created tasks are remembered) but the day is only marked done on
    success, so the next call retries."""
    today = today or date.today()
    with _reading_lock:
        state = _load_state()
        if state["today"].get("date") == today.isoformat():
            return False
        sync_with_sheet(today, force=True)
        state = _load_state()
        try:
            _ensure_active(state)
            if not state["active"]:
                return False
            assigned = set()
            for t in _open_reading_tasks(state):
                info = state["tasks"][str(t["id"])]
                d = vk._task_local_date(t)
                if d is None or d > today:
                    continue  # moved to the future on purpose — leave it alone
                if d < today:
                    vk._vk_task_update(t["id"], {"due_date": vk._day_to_due_iso(today)})
                    info["date"] = today.isoformat()
                assigned.add(info["key"])
                text = _text_by_key(state, info["key"])
                if text is not None:
                    text["last_assigned"] = today.isoformat()
            need = state["daily_count"] - len(assigned)
            for text in pick_texts(state["active"], need, assigned, recent_first=True):
                _create_reading_task(state, text, today)
            _prune_task_map(state, today)
            state["today"] = {"date": today.isoformat(), "skipped": False, "nudged": False}
            config.log.info("Reading tasks ready for %s (%d carried over)", today, len(assigned))
            return True
        finally:
            _save_state(state)


def check_reading_nudge(now: Optional[datetime] = None) -> None:
    """At READING_NUDGE_HOUR, once a day, lists the readings still pending
    (unless the day was skipped)."""
    now = now or datetime.now()
    if now.hour < config.READING_NUDGE_HOUR:
        return
    today = now.date()
    with _reading_lock:
        state = _load_state()
        day = state["today"]
        if day.get("date") != today.isoformat() or day.get("skipped") or day.get("nudged"):
            return
        try:
            pending = [t for t in _open_reading_tasks(state) if _due_by(t, today)]
        except requests.RequestException as e:
            config.log.error("Could not fetch reading tasks for the nudge: %s", e)
            return
        if pending:
            text = "📚 Todavía te falta leer hoy:\n" + "\n".join(
                f"• {html.escape(t['title'])}" for t in pending
            )
            keyboard = {"inline_keyboard": [
                [{"text": f"✅ {_short(t['title'])}", "callback_data": f"done:{t['id']}"}] for t in pending
            ]}
            try:
                _telegram_call("sendMessage", chat_id=config.CHAT_ID, text=text,
                               parse_mode="HTML", reply_markup=keyboard)
            except (requests.RequestException, RuntimeError) as e:
                config.log.error("Could not send reading nudge: %s", e)
                return
        day["nudged"] = True
        _save_state(state)
        config.log.info("Reading nudge: %d pending", len(pending))


# ─── Actions (each returns a message text, plus an undo entry if undoable) ──

def _short(s: str, n: int = 28) -> str:
    s = re.sub(r"^\[[^\]]*\]\s*", "", s).replace("📖 ", "")
    return s if len(s) <= n else s[:n - 1].rstrip() + "…"


def _todays_keys(state: dict, open_tasks: list, today: date) -> set:
    return {state["tasks"][str(t["id"])]["key"] for t in open_tasks if _due_by(t, today)}


def add_extra(today: Optional[date] = None) -> str:
    today = today or date.today()
    ensure_today_readings(today)
    with _reading_lock:
        state = _load_state()
        try:
            exclude = _todays_keys(state, _open_reading_tasks(state), today)
            picked = pick_texts(state["active"] or [], 1, exclude)
            if not picked:
                return "No hay otro texto en curso que no tengas ya hoy. Sumá uno con /leer cola."
            task = _create_reading_task(state, picked[0], today)
            state["today"]["skipped"] = False
            return f"➕ Para hoy: {html.escape(task['title'])}"
        finally:
            _save_state(state)


def skip_today(today: Optional[date] = None) -> tuple:
    """Deletes today's readings and silences the evening reminder."""
    today = today or date.today()
    ensure_today_readings(today)
    with _reading_lock:
        state = _load_state()
        try:
            todays = [t for t in _open_reading_tasks(state) if _due_by(t, today)]
            snaps = [_snapshot(t, state) for t in todays]
            for t in todays:
                vk._vk_delete(f"/tasks/{t['id']}")
                state["tasks"].pop(str(t["id"]), None)
            state["today"]["skipped"] = True
        finally:
            _save_state(state)
    if not snaps:
        return "😴 Hoy libre: no había lecturas pendientes, y no te recuerdo nada a la noche.", None
    return (
        "😴 Hoy libre. Saqué: " + ", ".join(html.escape(_short(s["title"], 40)) for s in snaps) +
        ". Mañana sigue todo normal.",
        {"action": "reading_skip", "tasks": snaps},
    )


def swap_task(task_id: int, today: Optional[date] = None) -> tuple:
    """Gives a reading task a different text in progress."""
    today = today or date.today()
    with _reading_lock:
        state = _load_state()
        info = state["tasks"].get(str(task_id))
        task = vk._find_task(task_id) if info else None
        if not info or task is None or task.get("done"):
            return "Esa lectura ya no está pendiente.", None
        try:
            exclude = _todays_keys(state, _open_reading_tasks(state), today) | {info["key"]}
            picked = pick_texts(state["active"] or [], 1, exclude)
            if not picked:
                return "No hay otro texto en curso para cambiar. Sumá uno con /leer cola.", None
            new = picked[0]
            vk._vk_task_update(task_id, {"title": _task_title(new), "description": _task_description(new)})
            prev_key = info["key"]
            info["key"] = new["key"]
            new["last_assigned"] = today.isoformat()
        finally:
            _save_state(state)
    return (
        f"🔄 Cambiado: ahora toca {html.escape(new['name'])}",
        {"action": "reading_swap", "task": task, "prev_key": prev_key},
    )


def close_text(text_id: int, status: str, today: Optional[date] = None) -> tuple:
    """Finishes (status "finished") or abandons ("abandoned") a text in
    progress: it leaves the rotation for good and the next one in the queue
    joins. Finishing marks its pending readings done (you did read);
    abandoning deletes them and gives today's slot to another text."""
    today = today or date.today()
    with _reading_lock:
        state = _load_state()
        text = _text_by_id(state, text_id)
        if text is None:
            return "Ese texto ya no está en curso.", None
        try:
            mine = [t for t in _open_reading_tasks(state) if state["tasks"][str(t["id"])]["key"] == text["key"]]
            undo = {
                "action": f"reading_{status}", "text": text, "index": state["active"].index(text),
                "tasks": [_snapshot(t, state) for t in mine], "added_id": None, "replacements": [],
            }
            state["active"].remove(text)
            state["closed"][text["key"]] = {"status": status, "date": today.isoformat(), "name": text["name"]}
            for t in mine:
                if status == "finished":
                    vk._vk_task_update(t["id"], {"done": True})
                else:
                    vk._vk_delete(f"/tasks/{t['id']}")
                    state["tasks"].pop(str(t["id"]), None)

            queue = build_queue(load_sheet(), state, _reading_files())
            added = _add_text(state, queue[0]) if queue else None
            if added:
                undo["added_id"] = added["id"]

            if status == "abandoned":
                slots = sum(1 for t in mine if _due_by(t, today))
                if slots:
                    exclude = _todays_keys(state, _open_reading_tasks(state), today)
                    for repl in pick_texts(state["active"], slots, exclude):
                        undo["replacements"].append(_create_reading_task(state, repl, today)["id"])
        finally:
            _save_state(state)

    verb = "🏁 Terminaste" if status == "finished" else "🗑 Abandonaste"
    column = "Leído" if status == "finished" else "Abandonado"
    lines = [f"{verb} {html.escape(text['name'])}."]
    if added:
        lines.append(f"Entra a la rotación: {html.escape(added['name'])}.")
    else:
        lines.append("La cola está vacía: no sumé otro texto.")
    if undo["replacements"]:
        lines.append("Hoy te toca otro texto en su lugar.")
    where = f" (fila {text['row']})" if text.get("row") else ""
    lines.append(f"Acordate de ponerle fecha en «{column}» en la planilla{where}.")
    return "\n".join(lines), undo


def sync_with_sheet(today: Optional[date] = None, force: bool = False) -> list:
    """Closes (as close_text does) the texts in progress that the sheet
    marks Leído/Abandonado. Returns their names. Does nothing if the sheet
    can't be read."""
    rows = load_sheet(force=force)
    closed = _sheet_cache.get("closed") or {}
    if not rows or not closed:
        return []
    names = []
    with _reading_lock:
        for text in list(_load_state()["active"] or []):
            status = closed.get(text["key"])
            if status:
                close_text(text["id"], status, today)
                names.append(text["name"])
                config.log.info("Reading %r closed from the sheet (%s)", text["name"], status)
    return names


def add_from_queue(row: int) -> str:
    with _reading_lock:
        state = _load_state()
        if state["active"] is None:
            state["active"] = []
        item = next((i for i in build_queue(load_sheet(), state, _reading_files()) if i["row"] == row), None)
        if item is None:
            return "Ese texto ya no está en la cola."
        text = _add_text(state, item)
        _save_state(state)
    return f"➕ En curso: {html.escape(text['name'])} (ahora son {len(state['active'])})."


def set_daily_count(n: int) -> None:
    with _reading_lock:
        state = _load_state()
        state["daily_count"] = n
        _save_state(state)


def undo(entry: dict) -> str:
    """Reverses a reading_* undo entry (see undo.py). Raises RequestException."""
    action = entry["action"]
    with _reading_lock:
        state = _load_state()
        try:
            if action == "reading_skip":
                for prev in entry["tasks"]:
                    _recreate_task(state, prev)
                if state["today"].get("date") == date.today().isoformat():
                    state["today"]["skipped"] = False
                return "↩️ Lecturas de hoy restauradas"
            if action == "reading_swap":
                prev = entry["task"]
                vk._vk_task_update(prev["id"], {"title": prev["title"], "description": prev.get("description") or ""})
                info = state["tasks"].get(str(prev["id"]))
                if info:
                    info["key"] = entry["prev_key"]
                return f"↩️ {prev['title']} — deshecho"
            # reading_finished / reading_abandoned
            text = entry["text"]
            for rid in entry.get("replacements") or []:
                vk._vk_delete(f"/tasks/{rid}")
                state["tasks"].pop(str(rid), None)
            if entry.get("added_id") is not None:
                state["active"] = [a for a in state["active"] or [] if a["id"] != entry["added_id"]]
            state["closed"].pop(text["key"], None)
            if _text_by_id(state, text["id"]) is None:
                state["active"] = state["active"] or []
                state["active"].insert(min(entry["index"], len(state["active"])), text)
            for prev in entry["tasks"]:
                if action == "reading_finished":
                    vk._vk_task_update(prev["id"], {"done": False})
                    stats.remove_latest_completion(prev["id"])
                else:
                    _recreate_task(state, prev)
            return f"↩️ {text['name']} vuelve a estar en curso"
        finally:
            _save_state(state)


# ─── Rendering ──────────────────────────────────────────────────────────────

def _fmt_day(iso: Optional[str], today: date) -> str:
    if not iso:
        return "todavía no tocó"
    d = date.fromisoformat(iso)
    delta = (today - d).days
    if delta == 0:
        return "hoy"
    if delta == 1:
        return "ayer"
    return f"hace {delta} días"


def format_overview(state: dict, open_tasks: list, today: date) -> tuple:
    pending = [t for t in open_tasks if _due_by(t, today)]
    lines = ["📚 <b>Lecturas de hoy</b>"]
    if state["today"].get("date") == today.isoformat() and state["today"].get("skipped") and not pending:
        lines.append("😴 Hoy libre.")
    elif pending:
        lines += [f"• {html.escape(t['title'])}" for t in pending]
    else:
        lines.append("✅ Nada pendiente.")

    active = state["active"] or []
    lines.append("")
    lines.append(f"<b>En curso</b> ({len(active)}) · {state['daily_count']} por día")
    for n, a in enumerate(active, start=1):
        extra = [x for x in ("📁" if a.get("file") else "", f"{a['pages']} p." if a.get("pages") else "") if x]
        lines.append(
            f"{n}. {html.escape(a['name'])}" + (f" ({' · '.join(extra)})" if extra else "") +
            f" — {_fmt_day(a.get('last_assigned'), today)}"
        )
    if not active:
        lines.append("Nada en curso: sumá textos con /leer cola.")

    rows = []
    for t in pending:
        rows.append([
            {"text": f"✅ {_short(t['title'])}", "callback_data": f"done:{t['id']}"},
            {"text": "🔄 Otro", "callback_data": f"rdswap:{t['id']}"},
        ])
    for n, a in enumerate(active, start=1):
        rows.append([
            {"text": f"🏁 {n}. Terminé", "callback_data": f"rdfin:{a['id']}"},
            {"text": f"🗑 {n}. Abandonar", "callback_data": f"rdaban:{a['id']}"},
        ])
    rows.append([
        {"text": "➕ Una más hoy", "callback_data": "rdmore:0"},
        {"text": "😴 Hoy libre", "callback_data": "rdfree:0"},
        {"text": "📋 Cola", "callback_data": "rdqueue:0"},
    ])
    return "\n".join(lines), {"inline_keyboard": rows}


def format_queue(items: list, heading: str = "📋 <b>Próximos en la cola</b>") -> tuple:
    if not items:
        return "La cola está vacía.", None
    lines = [heading]
    for n, i in enumerate(items, start=1):
        extra = [f"P{i['p']:g}"] + (["📁"] if i.get("file") else []) + ([f"{i['pages']} p."] if i.get("pages") else [])
        lines.append(f"{n}. {html.escape(display_name(i))} ({' · '.join(extra)})")
    lines.append("\n📁 = está en la carpeta Textos. ➕ lo suma a los textos en curso.")
    buttons = [{"text": f"➕ {n}", "callback_data": f"rdadd:{i['row']}"} for n, i in enumerate(items, start=1)]
    return "\n".join(lines), {"inline_keyboard": [buttons[k:k + 4] for k in range(0, len(buttons), 4)]}


# ─── Telegram entry points ──────────────────────────────────────────────────

_HELP = (
    "/leer — lecturas de hoy y textos en curso\n"
    "/leer más — una lectura más hoy\n"
    "/leer libre — hoy no leo (sin recordatorio)\n"
    "/leer cantidad N — lecturas por día\n"
    "/leer cola — próximos textos de la planilla\n"
    "/leer agregar &lt;texto&gt; — sumar un texto de la planilla a los en curso\n"
    "/leer actualizar — volver a leer la planilla"
)


def _send(chat_id, text: str, keyboard: Optional[dict] = None) -> None:
    _telegram_call("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=keyboard)


def _send_with_undo(chat_id, text: str, undo_entry: Optional[dict]) -> None:
    keyboard = None
    if undo_entry is not None:
        key = f"rd{int(time.time() * 1000)}"
        with _state_lock:
            state = _load_json(config.UNDO_STATE_FILE, {})
            state[key] = undo_entry
            _save_json(config.UNDO_STATE_FILE, state)
        keyboard = {"inline_keyboard": [[{"text": "↩️ Deshacer", "callback_data": f"undo:{key}"}]]}
    _send(chat_id, text, keyboard)


def _send_overview(chat_id) -> None:
    ensure_today_readings()
    with _reading_lock:
        state = _load_state()
        open_tasks = _open_reading_tasks(state)
    text, keyboard = format_overview(state, open_tasks, date.today())
    _send(chat_id, text, keyboard)


def _send_queue(chat_id) -> None:
    rows = load_sheet()
    if not rows and _sheet_cache["error"]:
        _send(chat_id, f"⚠️ No pude leer la planilla: {html.escape(_sheet_cache['error'])}")
        return
    with _reading_lock:
        state = _load_state()
    text, keyboard = format_queue(build_queue(rows, state, _reading_files())[:_QUEUE_PAGE])
    _send(chat_id, text, keyboard)


def handle_command(chat_id, arg: str) -> None:
    parts = arg.split(maxsplit=1)
    sub = _norm(parts[0]) if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    try:
        if sub == "":
            _send_overview(chat_id)
        elif sub == "mas":
            _send(chat_id, add_extra())
        elif sub == "libre":
            _send_with_undo(chat_id, *skip_today())
        elif sub == "cantidad":
            if not rest.isdigit() or not 1 <= int(rest) <= 6:
                _send(chat_id, "Usá /leer cantidad N, con N entre 1 y 6.")
                return
            set_daily_count(int(rest))
            _send(chat_id, f"Listo: {rest} lectura(s) por día desde mañana. Para sumar una hoy: /leer más")
        elif sub == "cola":
            _send_queue(chat_id)
        elif sub == "agregar":
            _handle_search(chat_id, rest)
        elif sub == "actualizar":
            closed = sync_with_sheet(force=True)
            if _sheet_cache["error"]:
                _send(chat_id, f"⚠️ No pude leer la planilla: {html.escape(_sheet_cache['error'])}")
            else:
                msg = f"🔄 Planilla releída: {len(_sheet_cache['rows'] or [])} textos sin leer."
                if closed:
                    msg += "\nSalen de los textos en curso: " + ", ".join(html.escape(n) for n in closed) + "."
                _send(chat_id, msg)
        else:
            _send(chat_id, _HELP)
    except requests.RequestException as e:
        config.log.error("/leer %s failed: %s", arg, e)
        _send(chat_id, f"Error: {html.escape(str(e))}")


def _handle_search(chat_id, query: str) -> None:
    q = _norm(query)
    if not q:
        _send(chat_id, "Usá /leer agregar &lt;autor o título&gt;. Ej: /leer agregar beccaria")
        return
    rows = load_sheet()
    with _reading_lock:
        state = _load_state()
    queue = build_queue(rows, state, _reading_files())
    matches = [i for i in queue if q in _norm(f"{i['author']} {i['title']}")]
    if not matches:
        _send(chat_id, f"No encontré «{html.escape(query)}» entre los textos sin leer de la planilla.")
    elif len(matches) == 1:
        _send(chat_id, add_from_queue(matches[0]["row"]))
    else:
        text, keyboard = format_queue(matches[:_QUEUE_PAGE], heading="🔎 <b>¿Cuál?</b>")
        _send(chat_id, text, keyboard)


def handle_callback(action: str, callback_id: str, chat_id, payload: str) -> None:
    try:
        if action == "rdswap":
            _send_with_undo(chat_id, *swap_task(int(payload)))
        elif action == "rdfin":
            _send_with_undo(chat_id, *close_text(int(payload), "finished"))
        elif action == "rdaban":
            _send_with_undo(chat_id, *close_text(int(payload), "abandoned"))
        elif action == "rdadd":
            _send(chat_id, add_from_queue(int(payload)))
        elif action == "rdmore":
            _send(chat_id, add_extra())
        elif action == "rdfree":
            _send_with_undo(chat_id, *skip_today())
        elif action == "rdqueue":
            _send_queue(chat_id)
    except (requests.RequestException, RuntimeError, ValueError) as e:
        config.log.error("Reading callback %s:%s failed: %s", action, payload, e)
        _telegram_call("answerCallbackQuery", callback_query_id=callback_id, text=f"Error: {e}", show_alert=True)
        return
    _telegram_call("answerCallbackQuery", callback_query_id=callback_id)
