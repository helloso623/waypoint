"""Read-only bridge to the local Screenpipe recorder.

Screenpipe (https://github.com/mediar-ai/screenpipe) records which app/window/site is in
front of you into a local SQLite database (default ``~/.screenpipe/db.sqlite``). This module
reads ONLY the lightweight metadata columns of its ``frames`` table -- timestamp, app name,
window title, browser URL -- never OCR text, screenshots or audio. It opens the database with
``mode=ro`` so Waypoint can never modify or lock Screenpipe's data, and nothing here makes a
network call.

What it gives the rest of Waypoint:
  * ``sessions()``          -- the activity log: consecutive frames merged into sessions
  * ``summary()``           -- totals by app / site / category / hour, plus focus insights
  * ``time_spent()``        -- "how long did I spend on X" over a date range
  * ``hour_suggestions()``  -- per-hour dominant category, used to auto-fill the hour grid
  * ``chat_context()``      -- a compact summary block for chat turns that ask about time

Time accounting: Screenpipe captures on events (focus change, click, scroll, visual change,
idle tick), so the time between two frames is time spent on the earlier frame -- but only up
to ``MAX_GAP_S``. A longer gap means the machine was idle, asleep or not recording, and that
time is not counted.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import defaultdict
from datetime import date as date_cls, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

MAX_GAP_S = 120          # gap above this = idle / not recording; measured: 98.5% of gaps are <= 120s
MIN_FILL_S = 10 * 60     # an hour needs >= 10 classified minutes before auto-fill suggests a category
MAX_RANGE_DAYS = 92      # hard cap so a typo'd range can't scan the whole database on the UI thread
SETTINGS_ENABLED_KEY = "screenpipe_enabled"
SETTINGS_RULES_KEY = "screen_category_rules"
AUTOFILL_NOTE_PREFIX = "[screen]"

BROWSER_APPS = {
    "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "arc.exe",
    "vivaldi.exe", "google chrome", "microsoft edge", "firefox", "safari", "arc", "brave browser",
}

# Windows shell surfaces that show up as "focused" during transitions; not real activity.
SYSTEM_APPS = {
    "dwm.exe", "shellhost.exe", "lockapp.exe", "searchhost.exe", "shellexperiencehost.exe",
    "startmenuexperiencehost.exe", "logonui.exe", "textinputhost.exe", "systemsettingsbroker.exe",
}
SYSTEM_TITLES = {"unlockingwindow", "task switching", "program manager"}

APP_DISPLAY = {
    "chrome.exe": "Chrome",
    "msedge.exe": "Edge",
    "firefox.exe": "Firefox",
    "code.exe": "VS Code",
    "cursor.exe": "Cursor",
    "windowsterminal.exe": "Terminal",
    "whatsapp.root.exe": "WhatsApp",
    "discord.exe": "Discord",
    "chatgpt.exe": "ChatGPT",
    "explorer.exe": "File Explorer",
    "pythonw.exe": "Python app",
    "python.exe": "Python",
    "freecad.exe": "FreeCAD",
    "screenpipe-app.exe": "Screenpipe",
    "obsidian.exe": "Obsidian",
    "steam.exe": "Steam",
    "spotify.exe": "Spotify",
    "applicationframehost.exe": "Windows app",
}

# Window-title suffixes that only repeat the app name.
_TITLE_SUFFIXES = re.compile(
    r"\s+[-–—|]\s+(Google Chrome|Microsoft​? Edge|Mozilla Firefox|Brave|Opera|"
    r"Visual Studio Code|Cursor|Discord|Obsidian.*)$",
    re.I,
)

# Ordered: first match wins. Patterns match against "app | domain | title" in lower case.
DEFAULT_RULES = [
    {"match": "youtube|netflix|twitch|tiktok|reddit|primevideo|disneyplus|hulu|9gag|steam|epicgames|spotify|crunchyroll", "category": "free_time"},
    {"match": "instagram|facebook|messenger|whatsapp|telegram|snapchat|discord|x\\.com|twitter", "category": "social"},
    {"match": "mail\\.google|outlook|gmail|slack|teams|zoom|meet\\.google|calendly", "category": "work_with_people"},
    {"match": "code\\.exe|vs code|cursor|terminal|powershell|pycharm|freecad|kicad|arduino|github|gitlab|"
              "stackoverflow|localhost|127\\.0\\.0\\.1|claude\\.ai|chatgpt|openai|aleks|gradescope|brightspace|"
              "nyu\\.edu|100\\.\\d{1,3}\\.\\d{1,3}\\.\\d{1,3}|overleaf|docs\\.google|notion|obsidian|\\.pdf|waypoint|python app|jupyter|colab",
     "category": "work"},
]

_TIME_QUESTION = re.compile(
    r"\b(how (long|much time)|time (did|have|do) i|spent|spend|screen ?time|losing time|lose time|"
    r"wast(e|ed|ing)|where (did|does|do) my (day|time|hours)|what (did|was) i (do|doing|working)|"
    r"productiv|distract|focus(ed)? (time|today)|hours? (on|in))\b",
    re.I,
)


# --- database access ---------------------------------------------------------------------

def db_path() -> Path:
    override = (os.environ.get("SCREENPIPE_DB_PATH") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".screenpipe" / "db.sqlite"


def _connect():
    path = db_path()
    if not path.is_file():
        return None
    uri = "file:" + quote(path.resolve().as_posix(), safe="/:") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # Screenpipe writes constantly; never wait long on its write lock.
    conn.execute("PRAGMA busy_timeout = 3000")
    return conn


def _waypoint_settings():
    try:
        import db
        return db.get_settings()
    except Exception:
        return {}


def enabled() -> bool:
    return _waypoint_settings().get(SETTINGS_ENABLED_KEY) != "false"


def status() -> dict:
    path = db_path()
    info = {
        "enabled": enabled(),
        "db_path": str(path),
        "db_found": path.is_file(),
        "last_capture": None,
        "first_capture": None,
        "frames": 0,
        "error": None,
    }
    if not info["db_found"]:
        info["error"] = "Screenpipe database not found. Install/run Screenpipe or set SCREENPIPE_DB_PATH."
        return info
    try:
        conn = _connect()
        try:
            row = conn.execute("SELECT COUNT(*) AS n, MIN(timestamp) AS a, MAX(timestamp) AS b FROM frames").fetchone()
        finally:
            conn.close()
        info["frames"] = row["n"] or 0
        first, last = _parse_ts(row["a"]), _parse_ts(row["b"])
        info["first_capture"] = first.astimezone().isoformat(timespec="seconds") if first else None
        info["last_capture"] = last.astimezone().isoformat(timespec="seconds") if last else None
    except sqlite3.Error as exc:
        info["error"] = f"Could not read the Screenpipe database: {exc}"
    return info


# --- time helpers ------------------------------------------------------------------------

_FRACTION = re.compile(r"(\.\d{1,6})\d*")


def _parse_ts(value):
    """Parse Screenpipe's RFC3339 timestamps (nanosecond precision) into aware UTC datetimes."""
    if not value:
        return None
    text = str(value).strip().replace(" ", "T", 1)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = _FRACTION.sub(r"\1", text, count=1)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)  # Screenpipe stores UTC
    return parsed.astimezone(timezone.utc)


def _parse_day(value, default=None) -> date_cls:
    if isinstance(value, date_cls):
        return value
    text = str(value or "").strip()
    if not text:
        return default or date_cls.today()
    try:
        return date_cls.fromisoformat(text[:10])
    except ValueError as exc:
        raise ValueError(f"invalid date {value!r}; use YYYY-MM-DD") from exc


def _local_midnight_utc(day: date_cls) -> datetime:
    # A naive datetime's astimezone() uses the machine's local zone, DST included.
    return datetime(day.year, day.month, day.day).astimezone().astimezone(timezone.utc)


def day_range(start_date=None, end_date=None):
    """Inclusive local dates -> [start_utc, end_utc). Raises ValueError on bad input."""
    start = _parse_day(start_date)
    end = _parse_day(end_date, default=start)
    if end < start:
        start, end = end, start
    if (end - start).days + 1 > MAX_RANGE_DAYS:
        start = end - timedelta(days=MAX_RANGE_DAYS - 1)
    return start, end, _local_midnight_utc(start), _local_midnight_utc(end + timedelta(days=1))


def _fmt_dur(seconds) -> str:
    seconds = int(round(seconds or 0))
    hours, rem = divmod(seconds, 3600)
    minutes = rem // 60
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m"
    return f"{seconds}s"


# --- labelling & classification ----------------------------------------------------------

def _domain(url):
    if not url:
        return None
    try:
        host = urlparse(url if "://" in url else "https://" + url).hostname or ""
    except ValueError:
        return None
    host = host.lower()
    return host[4:] if host.startswith("www.") else (host or None)


def _clean_title(title):
    title = (title or "").strip()
    return _TITLE_SUFFIXES.sub("", title).strip()


def app_display(app_name, title=None):
    raw = (app_name or "").strip()
    key = raw.lower()
    if key in ("pythonw.exe", "python.exe") and title and "waypoint" in title.lower():
        return "Waypoint"
    if key == "applicationframehost.exe" and title:
        return _clean_title(title)[:40] or "Windows app"
    if key in APP_DISPLAY:
        return APP_DISPLAY[key]
    if not raw:
        return "Unknown"
    return re.sub(r"\.exe$", "", raw, flags=re.I)


def _load_rules():
    raw = _waypoint_settings().get(SETTINGS_RULES_KEY)
    custom = []
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                custom = [r for r in parsed if isinstance(r, dict) and r.get("match") and r.get("category")]
        except (TypeError, ValueError):
            custom = []
    compiled = []
    for rule in custom + DEFAULT_RULES:  # custom rules take precedence
        try:
            compiled.append((re.compile(str(rule["match"]), re.I), str(rule["category"])))
        except re.error:
            continue
    return compiled


def _known_categories():
    try:
        import db
        conn = db.get_conn()
        try:
            return {r["key"] for r in conn.execute("SELECT key FROM categories").fetchall()}
        finally:
            conn.close()
    except Exception:
        return set()


def classify(app, domain, title, rules=None, known=None):
    haystack = " | ".join(x for x in (app or "", domain or "", title or "") if x).lower()
    for pattern, category in (rules if rules is not None else _load_rules()):
        if pattern.search(haystack):
            if known and category not in known:
                continue
            return category
    return None


# --- core: frames -> credited intervals -> sessions ------------------------------------------

def _intervals(start_utc: datetime, end_utc: datetime):
    """Yield one credited interval per frame, clipped to [start_utc, end_utc)."""
    conn = _connect()
    if conn is None:
        return []
    # Pad the SQL window: timestamps are compared as text, and the frame just after the range
    # tells us how long the last in-range frame lasted.
    lo = (start_utc - timedelta(seconds=MAX_GAP_S)).strftime("%Y-%m-%dT%H:%M:%S")
    hi = (end_utc + timedelta(seconds=MAX_GAP_S + 1)).strftime("%Y-%m-%dT%H:%M:%S")
    try:
        rows = conn.execute(
            """SELECT timestamp, app_name, window_name, browser_url
                 FROM frames
                WHERE timestamp >= ? AND timestamp < ?
                  AND (focused IS NULL OR focused = 1)
                ORDER BY timestamp""",
            (lo, hi),
        ).fetchall()
    finally:
        conn.close()

    frames = []
    for row in rows:
        ts = _parse_ts(row["timestamp"])
        if ts is not None:
            frames.append((ts, row))
    frames.sort(key=lambda item: item[0])

    rules, known = _load_rules(), _known_categories()
    label_cache = {}
    out = []
    for index, (ts, row) in enumerate(frames):
        nxt = frames[index + 1][0] if index + 1 < len(frames) else None
        gap = (nxt - ts).total_seconds() if nxt else 0.0
        credited_end = ts + timedelta(seconds=min(max(gap, 0.0), MAX_GAP_S))
        begin, finish = max(ts, start_utc), min(credited_end, end_utc)
        if finish <= begin:
            continue
        raw_app = row["app_name"] or ""
        title = _clean_title(row["window_name"])
        if raw_app.lower() in SYSTEM_APPS or title.lower() in SYSTEM_TITLES:
            continue
        url = row["browser_url"] or None
        domain = _domain(url) if raw_app.lower() in BROWSER_APPS or url else None
        cache_key = (raw_app, domain, title)
        if cache_key not in label_cache:
            app = app_display(raw_app, title)
            target = domain or title or app
            label_cache[cache_key] = (app, target, classify(app, domain, title, rules, known))
        app, target, category = label_cache[cache_key]
        out.append({
            "start": begin, "end": finish, "seconds": (finish - begin).total_seconds(),
            "app": app, "raw_app": raw_app, "target": target, "title": title,
            "domain": domain, "url": url, "category": category,
        })
    return out


def _merge_sessions(intervals):
    sessions = []
    for item in intervals:
        last = sessions[-1] if sessions else None
        if (
            last
            and last["app"] == item["app"]
            and last["target"] == item["target"]
            and (item["start"] - last["_end"]).total_seconds() <= MAX_GAP_S
        ):
            last["_end"] = item["end"]
            last["seconds"] += item["seconds"]
            if item["title"]:
                last["title"] = item["title"]
            continue
        sessions.append({**item, "_start": item["start"], "_end": item["end"]})
    for s in sessions:
        s["start"] = s.pop("_start").astimezone().isoformat(timespec="seconds")
        s["end"] = s.pop("_end").astimezone().isoformat(timespec="seconds")
        s["seconds"] = int(round(s["seconds"]))
        s["duration"] = _fmt_dur(s["seconds"])
        s.pop("raw_app", None)
    return sessions


def sessions(start_date=None, end_date=None, min_seconds=0, query=None, limit=2000):
    start, end, lo, hi = day_range(start_date, end_date)
    merged = _merge_sessions(_intervals(lo, hi))
    if query:
        needle = str(query).lower()
        merged = [s for s in merged if needle in " ".join(
            str(s.get(k) or "") for k in ("app", "target", "title", "url")).lower()]
    if min_seconds:
        merged = [s for s in merged if s["seconds"] >= int(min_seconds)]
    total = len(merged)
    if limit and total > limit:
        merged = merged[-int(limit):]  # keep the most recent
    return {"start_date": start.isoformat(), "end_date": end.isoformat(),
            "count": total, "truncated": total > len(merged), "sessions": merged}


def _top(mapping, n):
    rows = sorted(mapping.items(), key=lambda kv: kv[1], reverse=True)[:n]
    return [{"name": k, "seconds": int(round(v)), "duration": _fmt_dur(v)} for k, v in rows]


def summary(start_date=None, end_date=None, top=12):
    start, end, lo, hi = day_range(start_date, end_date)
    intervals = _intervals(lo, hi)
    merged = _merge_sessions(intervals)

    by_app, by_target, by_category = defaultdict(float), defaultdict(float), defaultdict(float)
    by_hour = defaultdict(float)
    by_day = defaultdict(float)
    for item in intervals:
        by_app[item["app"]] += item["seconds"]
        by_target[f'{item["target"]}' if item["target"] == item["app"] else f'{item["target"]} ({item["app"]})'] += item["seconds"]
        by_category[item["category"] or "unclassified"] += item["seconds"]
        local = item["start"].astimezone()
        by_hour[local.hour] += item["seconds"]
        by_day[local.date().isoformat()] += item["seconds"]

    total = sum(i["seconds"] for i in intervals)
    days = (end - start).days + 1
    active_hours = max(1.0, total / 3600.0)
    longest = max(merged, key=lambda s: s["seconds"], default=None)
    # Focus blocks: same app+target for at least 25 minutes.
    focus_blocks = [s for s in merged if s["seconds"] >= 25 * 60]
    short_hops = [s for s in merged if s["seconds"] < 60]
    leisure = by_category.get("free_time", 0) + by_category.get("social", 0)

    insights = []
    if total:
        insights.append(f"{_fmt_dur(total)} of active screen time across {days} day(s).")
        insights.append(
            f"{len(merged)} sessions, {len(merged) / active_hours:.0f} context switches per active hour; "
            f"{len(short_hops)} were under a minute."
        )
        if longest:
            insights.append(f"Longest unbroken stretch: {longest['duration']} on {longest['target']} ({longest['app']}).")
        insights.append(
            f"{len(focus_blocks)} focus block(s) of 25+ min, totalling {_fmt_dur(sum(s['seconds'] for s in focus_blocks))}."
        )
        if leisure:
            insights.append(f"Free time + social apps: {_fmt_dur(leisure)} ({leisure / total:.0%} of screen time).")
        unclassified = by_category.get("unclassified", 0)
        if unclassified / total > 0.3:
            insights.append(
                f"{unclassified / total:.0%} of time is unclassified -- add category rules on the Screen tab "
                "so auto-fill can use it."
            )

    return {
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "days": days,
        "total_seconds": int(round(total)),
        "total": _fmt_dur(total),
        "session_count": len(merged),
        "switches_per_active_hour": round(len(merged) / active_hours, 1) if total else 0,
        "longest_session": longest,
        "focus_blocks": len(focus_blocks),
        "by_app": _top(by_app, top),
        "by_target": _top(by_target, top),
        "by_category": _top(by_category, 20),
        "by_hour": [{"hour": h, "seconds": int(round(by_hour.get(h, 0)))} for h in range(24)],
        "by_day": [{"date": d, "seconds": int(round(s))} for d, s in sorted(by_day.items())],
        "insights": insights,
    }


def time_spent(query, start_date=None, end_date=None, days=None):
    query = str(query or "").strip()
    if not query:
        raise ValueError("query is required")
    if days and not start_date:
        end = _parse_day(end_date)
        start_date, end_date = (end - timedelta(days=max(1, int(days)) - 1)).isoformat(), end.isoformat()
    start, end, lo, hi = day_range(start_date, end_date)
    needle = query.lower()
    matched = [
        i for i in _intervals(lo, hi)
        if needle in " ".join(str(i.get(k) or "") for k in ("app", "raw_app", "target", "title", "url")).lower()
    ]
    per_day, per_target = defaultdict(float), defaultdict(float)
    for item in matched:
        per_day[item["start"].astimezone().date().isoformat()] += item["seconds"]
        per_target[item["title"] or item["target"]] += item["seconds"]
    total = sum(i["seconds"] for i in matched)
    return {
        "query": query,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "total_seconds": int(round(total)),
        "total": _fmt_dur(total),
        "sessions": len(_merge_sessions(matched)),
        "per_day": [{"date": d, "seconds": int(round(s)), "duration": _fmt_dur(s)} for d, s in sorted(per_day.items())],
        "top_titles": _top(per_target, 8),
    }


def hour_suggestions(day=None):
    """Per local hour of ``day``: dominant classified category + the apps behind it."""
    start, _end, lo, hi = day_range(day, day)
    buckets = defaultdict(lambda: {"total": 0.0, "cats": defaultdict(float), "apps": defaultdict(float)})
    for item in _intervals(lo, hi):
        # Split intervals that straddle an hour boundary.
        cursor = item["start"]
        while cursor < item["end"]:
            local = cursor.astimezone()
            boundary = (local.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)).astimezone(timezone.utc)
            piece_end = min(item["end"], boundary)
            secs = (piece_end - cursor).total_seconds()
            bucket = buckets[local.hour]
            bucket["total"] += secs
            if item["category"]:
                bucket["cats"][item["category"]] += secs
            bucket["apps"][item["target"]] += secs
            cursor = piece_end

    now = datetime.now()
    out = []
    for hour in range(24):
        if hour not in buckets:
            continue
        bucket = buckets[hour]
        category, cat_secs = (None, 0.0)
        if bucket["cats"]:
            category, cat_secs = max(bucket["cats"].items(), key=lambda kv: kv[1])
        top_apps = sorted(bucket["apps"].items(), key=lambda kv: kv[1], reverse=True)[:3]
        note = AUTOFILL_NOTE_PREFIX + " " + ", ".join(f"{name[:40]} {_fmt_dur(s)}" for name, s in top_apps)
        finished = start < now.date() or (start == now.date() and hour < now.hour)
        out.append({
            "hour": hour,
            "active_seconds": int(round(bucket["total"])),
            "category": category if cat_secs >= MIN_FILL_S else None,
            "category_seconds": int(round(cat_secs)),
            "note": note[:240],
            "finished": finished,
        })
    return {"date": start.isoformat(), "hours": out}


def autofill_hours(day=None, apply=False):
    """Fill EMPTY hours of the Waypoint hour grid from Screenpipe. Never overwrites a category."""
    import db

    suggestions = hour_suggestions(day)
    day_iso = suggestions["date"]
    conn = db.get_conn()
    try:
        existing = {
            r["hour"]: r for r in conn.execute(
                "SELECT hour, category, note FROM hours WHERE date = ?", (day_iso,)
            ).fetchall()
        }
        plan = []
        for s in suggestions["hours"]:
            current = existing.get(s["hour"])
            filled = bool(current and (current["category"] or "").strip())
            action = "skip"
            reason = None
            if filled:
                reason = f"already set to {current['category']}"
            elif not s["finished"]:
                reason = "hour not finished yet"
            elif not s["category"]:
                reason = "not enough classified screen time"
            else:
                action = "fill"
            plan.append({**s, "action": action, "reason": reason,
                         "current": current["category"] if current else None})
        if apply:
            for row in plan:
                if row["action"] != "fill":
                    continue
                conn.execute(
                    """INSERT INTO hours (date, hour, category, note) VALUES (?, ?, ?, ?)
                       ON CONFLICT(date, hour) DO UPDATE SET
                           category = excluded.category,
                           note = COALESCE(NULLIF(hours.note, ''), excluded.note)
                       WHERE hours.category IS NULL OR TRIM(hours.category) = ''""",
                    (day_iso, row["hour"], row["category"], row["note"]),
                )
            conn.commit()
    finally:
        conn.close()
    return {"date": day_iso, "applied": bool(apply),
            "filled": sum(1 for r in plan if r["action"] == "fill"), "hours": plan}


# --- chat integration --------------------------------------------------------------------

def is_time_question(message) -> bool:
    return bool(_TIME_QUESTION.search(str(message or "")))


def chat_context(message=None, force=False) -> str:
    """A compact screen-time block for a chat prompt; '' when not relevant or unavailable."""
    if not force and not is_time_question(message):
        return ""
    if not enabled() or not db_path().is_file():
        return ""
    try:
        today = date_cls.today()
        today_sum = summary(today, today, top=8)
        week_sum = summary(today - timedelta(days=6), today, top=8)
    except Exception:
        return ""

    def line(items):
        return ", ".join(f"{i['name']} {i['duration']}" for i in items) or "none"

    return (
        "SCREEN ACTIVITY (local Screenpipe log: app/site/window metadata only, idle gaps excluded):\n"
        f"- Today {today_sum['start_date']}: {today_sum['total']} active; apps: {line(today_sum['by_app'])}; "
        f"sites/windows: {line(today_sum['by_target'])}; categories: {line(today_sum['by_category'])}.\n"
        f"- Last 7 days: {week_sum['total']} active; apps: {line(week_sum['by_app'])}; "
        f"sites/windows: {line(week_sum['by_target'])}; categories: {line(week_sum['by_category'])}.\n"
        + "".join(f"- {s}\n" for s in week_sum["insights"])
        + "Use these numbers when the user asks where their time goes; say they are estimates from screen "
        "captures. For a specific app/site/topic or other dates, call the screen_time_spent / "
        "screen_time_summary tools if they are available.\n\n"
    )
