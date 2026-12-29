"""What the templates say about a value: an age, a share, a state."""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlencode

import nh3
from markdown_it import MarkdownIt
from markupsafe import Markup, escape

from enggraph.web.args import URI_SAFE

MINUTE = 60
HOUR = 60 * MINUTE
DAY = 24 * HOUR
STALE_AFTER_DAYS = 1
OVERDUE_AFTER_DAYS = 7
# A project that indexes itself is expected to be minutes old.
INDEXED_WARN_SECONDS = 30 * MINUTE
INDEXED_LATE_SECONDS = HOUR

# One filled path each, drawn on a 24x24 grid.
ICONS = {
    "drop": (
        "M7 11v2h10v-2H7zm5-9C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 "
        "2 12 2zm0 18c-4.41 0-8-3.59-8-8s3.59-8 8-8 8 3.59 8 8-3.59 8-8 8z"
    ),
    "settings": (
        "M3 17v2h6v-2H3zM3 5v2h10V5H3zm10 16v-2h8v-2h-8v-2h-2v6h2zM7 "
        "9v2H3v2h4v2h2V9H7zm14 4v-2H11v2h10zm-6-4h2V7h4V5h-4V3h-2v6z"
    ),
    "index": "M8 5v14l11-7z",
    "pause": "M6 19h4V5H6v14zm8-14v14h4V5h-4z",
    "fresh": (
        "M17.65 6.35C16.2 4.9 14.21 4 12 4c-4.42 0-7.99 3.58-7.99 8s3.57 8 7.99 "
        "8c3.73 0 6.84-2.55 7.73-6h-2.08c-.82 2.33-3.04 4-5.65 4-3.31 "
        "0-6-2.69-6-6s2.69-6 6-6c1.66 0 3.14.69 4.22 1.78L13 11h7V4l-2.35 2.35z"
    ),
    "retry": (
        "M12 5V1L7 6l5 5V7c3.31 0 6 2.69 6 6s-2.69 6-6 6-6-2.69-6-6H4c0 4.42 3.58 "
        "8 8 8s8-3.58 8-8-3.58-8-8-8z"
    ),
    "running": "M12 4V2C6.48 2 2 6.48 2 12h2c0-4.42 3.58-8 8-8z",
    "up": "M4 12l1.41 1.41L11 7.83V20h2V7.83l5.58 5.59L20 12l-8-8-8 8z",
    "down": "M20 12l-1.41-1.41L13 16.17V4h-2v12.17l-5.58-5.59L4 12l8 8 8-8z",
    "back": "M20 11H7.83l5.59-5.59L12 4l-8 8 8 8 1.41-1.41L7.83 13H20v-2z",
    "add": "M19 13h-6v6h-2v-6H5v-2h6V5h2v6h6v2z",
    "close": (
        "M19 6.41L17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 "
        "17.59 19 19 17.59 13.41 12z"
    ),
    "logout": (
        "M17 7l-1.41 1.41L18.17 11H8v2h10.17l-2.58 2.58L17 17l5-5zM4 5h8V3H4c-1.1 "
        "0-2 .9-2 2v14c0 1.1.9 2 2 2h8v-2H4V5z"
    ),
    "error": (
        "M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm1 "
        "15h-2v-2h2v2zm0-4h-2V7h2v6z"
    ),
    "ask": "M20 2H4c-1.1 0-2 .9-2 2v18l4-4h14c1.1 0 2-.9 2-2V4c0-1.1-.9-2-2-2z",
    "projects": (
        "M10 4H4c-1.1 0-1.99.9-1.99 2L2 18c0 1.1.9 2 2 2h16c1.1 0 2-.9 "
        "2-2V8c0-1.1-.9-2-2-2h-8l-2-2z"
    ),
    "memories": "M17 3H7c-1.1 0-2 .9-2 2v16l7-3 7 3V5c0-1.1-.9-2-2-2z",
    "suggestions": (
        "M9 21c0 .55.45 1 1 1h4c.55 0 1-.45 1-1v-1H9v1zm3-19C8.14 2 5 5.14 5 9c0 "
        "2.38 1.19 4.47 3 5.74V17c0 .55.45 1 1 1h6c.55 0 1-.45 1-1v-2.26c1.81-1.27 "
        "3-3.36 3-5.74 0-3.86-3.14-7-7-7z"
    ),
    "skills": (
        "M5 13.18v4L12 21l7-3.82v-4L12 17l-7-3.82zM12 3L1 9l11 6 9-4.91V17h2V9L12 3z"
    ),
    "queues": (
        "M3 13h2v-2H3v2zm0 4h2v-2H3v2zm0-8h2V7H3v2zm4 4h14v-2H7v2zm0 4h14v-2H7v2z"
        "M7 7v2h14V7H7z"
    ),
    "tokens": (
        "M12.65 10C11.83 7.67 9.61 6 7 6c-3.31 0-6 2.69-6 6s2.69 6 6 6c2.61 0 "
        "4.83-1.67 5.65-4H17v4h4v-4h2v-4H12.65zM7 14c-1.1 0-2-.9-2-2s.9-2 2-2 2 .9 "
        "2 2-.9 2-2 2z"
    ),
    "agents": (
        "M20 13H4c-.55 0-1 .45-1 1v6c0 .55.45 1 1 1h16c.55 0 1-.45 "
        "1-1v-6c0-.55-.45-1-1-1zM7 19c-1.1 0-2-.9-2-2s.9-2 2-2 2 .9 2 2-.9 2-2 2z"
        "M20 3H4c-.55 0-1 .45-1 1v6c0 .55.45 1 1 1h16c.55 0 1-.45 "
        "1-1V4c0-.55-.45-1-1-1zM7 9c-1.1 0-2-.9-2-2s.9-2 2-2 2 .9 2 2-.9 2-2 2z"
    ),
}

# Where a schedule was decided, in the words the settings page uses for it.
SCHEDULE_LEVELS = {
    "project": "set on the project",
    "organization": "set on an organization this project is part of",
    "global": "set as the global default",
    "default": "nothing set one",
}
RANK = {"down": 0, "unknown": 1, "ok": 2}

_markdown = MarkdownIt("commonmark").enable(["table", "strikethrough"])


def markdown(text: str | None) -> Markup:
    """Render markdown an agent wrote, cleaned: the database is no boundary."""
    return Markup(nh3.clean(_markdown.render(text or "")))  # noqa: S704


def thousands(value: float | None) -> str:
    """Spell a number with its thousands apart."""
    return f"{value or 0:,}"


def slug(value: object) -> str:
    """Turn a name into something an element id and a selector both carry."""
    return re.sub(r"[^A-Za-z0-9]+", "-", str(value))


def component(value: object) -> str:
    """Escape a value for one path segment or one query value."""
    return quote(str(value), safe=URI_SAFE)


def address(path: str, **params: object) -> str:
    """Build an address, leaving out the parameters that say nothing."""
    kept = {key: value for key, value in params.items() if value not in (None, "")}
    return f"{path}?{urlencode(kept, quote_via=quote)}" if kept else path


def go(path: str, name: str, **params: object) -> str:
    """Build the address a select navigates to, `{value}` standing for its choice."""
    base = address(path, **{key: value for key, value in params.items() if key != name})
    return f"{base}{'&' if '?' in base else '?'}{name}={{value}}"


def age(seconds: float) -> str:
    """Say how long ago, in the coarsest unit that still says something."""
    if seconds < MINUTE:
        return "just now"
    if seconds < HOUR:
        return f"{math.floor(seconds / MINUTE)} min ago"
    if seconds < DAY:
        return f"{math.floor(seconds / HOUR)} h ago"
    return f"{math.floor(seconds / DAY)} d ago"


def minutes(count: int) -> str:
    """Spell a duration the schedule stores, which is a count of minutes."""
    return f"{count} minute{'' if count == 1 else 's'}"


def freshness(stale_seconds: float | None) -> str:
    """Grade an age on the scale of days, for projects indexed by hand."""
    if stale_seconds is None or stale_seconds > OVERDUE_AFTER_DAYS * DAY:
        return "overdue"
    return "stale" if stale_seconds > STALE_AFTER_DAYS * DAY else "fresh"


def indexed_grade(stale_seconds: float) -> str:
    """Grade an age on the scale of an hour, for projects indexing themselves."""
    if stale_seconds < INDEXED_WARN_SECONDS:
        return "fresh"
    return "stale" if stale_seconds < INDEXED_LATE_SECONDS else "overdue"


def schedule_detail(schedule: dict[str, Any]) -> str:
    """Say what one schedule does, in the words a hover has room for."""
    if schedule["mode"] == "off":
        return "only the Index button starts a run"
    if schedule["mode"] == "periodic":
        return f"a run every {minutes(schedule['interval_minutes'])}"
    return (
        "watching the tree, at most once every "
        f"{minutes(schedule['debounce_minutes'])}, swept every "
        f"{minutes(schedule['interval_minutes'])}"
    )


def schedule_level(origin: str) -> str:
    """Say where a schedule was decided."""
    return SCHEDULE_LEVELS.get(origin, origin)


def percent_of(done: int, total: int) -> int | None:
    """Return a share as a whole percent, never 100 while one is missing."""
    if total == 0:
        return None
    share = math.floor(done / total * 100)
    return 99 if share == 100 and done < total else share


def waiting_of(queue: dict[str, int]) -> int:
    """Count the files still owed work: queued, or held by a worker."""
    return (
        (queue.get("pending") or 0)
        + (queue.get("running") or 0)
        + (queue.get("leased") or 0)
    )


def coverage_tone(done: int, total: int, waiting: int, failed: int) -> str | None:
    """Pick the colour of a queue's percent: done, working, or stopped short."""
    if total > 0 and done >= total:
        return "coverage-done"
    if waiting > 0:
        return "coverage-busy"
    return "coverage-failed" if failed > 0 else None


def embedding_badge(embedding: dict[str, Any]) -> dict[str, str]:
    """Return the state, the text and the title of a project's vectors."""
    percent = percent_of(embedding["files"], embedding["indexed_files"])
    queue = embedding["queue"]
    waiting = (queue.get("pending") or 0) + (queue.get("running") or 0)
    failed = queue.get("failed") or 0
    title = f"{embedding['files']} of {embedding['indexed_files']} file(s) embedded"
    title += ", nothing queued" if waiting == 0 else f", {waiting} queued"
    title += "" if failed == 0 else f", {failed} failed"
    return {
        "state": "done" if percent == 100 and waiting == 0 else "filling",
        "text": "-" if percent is None else f"{percent}%",
        "title": title,
    }


def _moment(stamp: str | datetime) -> datetime | None:
    """Read a stored moment in UTC, or None when it is not one."""
    if isinstance(stamp, str):
        try:
            stamp = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            return None
    return stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)


def when(stamp: str | datetime | None) -> str:
    """Spell a moment for a reader, or say there was none."""
    if stamp is None:
        return "never"
    moment = _moment(stamp)
    return f"{moment:%d/%m/%Y, %H:%M:%S} UTC" if moment else str(stamp)


def minute(stamp: str | datetime | None) -> str:
    """Spell a moment to the minute, or a date that carries no time as it is."""
    if stamp is None or stamp == "":
        return "-"
    moment = None if len(str(stamp)) == len("2026-01-31") else _moment(stamp)
    return f"{moment:%Y-%m-%d %H:%M}" if moment else str(stamp)


def ago(stamp: str | datetime | None) -> Markup:
    """Draw how long ago a moment was, the moment itself on hover."""
    moment = None if stamp is None else _moment(stamp)
    if moment is None:
        return escape(when(stamp))
    return Markup('<time datetime="{}" title="{}">{}</time>').format(
        moment.isoformat(),
        when(moment),
        age((datetime.now(UTC) - moment).total_seconds()),
    )


def day(stamp: str | datetime | None) -> str:
    """Spell the day of a moment, or say none was recorded."""
    return "no date recorded" if stamp is None else when(stamp).split(",")[0]


def inherits(value: object, origin: str | None) -> str:
    """Say what an empty box gets: the value it inherits, and from where."""
    if value is None or value == "":
        return "inherited: nothing set"
    if origin in ("default", "environment"):
        return f"{origin}: {value}"
    if origin is None:
        return f"inherited: {value}"
    return f"inherited from {origin}: {value}"


def placeholder(settled: dict[str, Any] | None, field: str) -> str:
    """Return the placeholder of one field of a feature, resolved above it."""
    settled = settled or {}
    above = settled.get("inherited") or {}
    value = above.get(field)
    value = settled.get(field) if value is None else value
    origin = (above.get("origins") or {}).get(field)
    if origin is None:
        origin = (settled.get("origins") or {}).get(field)
    return inherits(value, origin)


def url_in_force(settled: dict[str, Any] | None, own: bool) -> str:
    """Say which server a level dials, and whether it chose it or inherited it."""
    settled = settled or {}
    above = settled.get("inherited") or {}
    url = settled.get("server_url") or above.get("server_url") or ""
    if url == "":
        return "No server URL in force: nothing is dialled from here."
    if own:
        return f"URL in force: {url} (set on this level)"
    origins = settled.get("origins") if settled.get("server_url") else None
    origins = origins if origins is not None else above.get("origins")
    origin = (origins or {}).get("server_url") or "the level above"
    return f"URL in force: {url} (inherited from {origin})"


def describe_server(server: dict[str, Any]) -> str:
    """Say what a server last did."""
    where = server["url"] or "no server URL"
    if server["state"] == "ok":
        return f"{where} answers (checked {when(server.get('checked_at'))})"
    if server["state"] == "down":
        since = when(server.get("since"))
        return f"{where} does not answer since {since}: {server.get('reason')}"
    return f"{where}: {server.get('reason')}"


def enabled_rows(
    rows: list[dict[str, Any]] | None, project: str | None = None
) -> list[dict[str, Any]]:
    """Keep the rows of the enabled projects, or of the one named."""
    return [
        row
        for row in rows or []
        if row["enabled"] and (project is None or row["project"] == project)
    ]


def addresses(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group rows by the server they dial, the one that is down first."""
    by_url: dict[str, dict[str, Any]] = {}
    for row in rows:
        entry = by_url.setdefault(
            row["server"]["url"], {"server": row["server"], "projects": []}
        )
        entry["projects"].append(row["project"])
    return sorted(by_url.values(), key=lambda one: RANK[one["server"]["state"]])


def worst(rows: list[dict[str, Any]]) -> str:
    """Return the worst state among the servers of some rows."""
    if any(row["server"]["state"] == "down" for row in rows):
        return "down"
    return "ok" if all(row["server"]["state"] == "ok" for row in rows) else "unknown"


def lamp(rows: list[dict[str, Any]], counted: bool) -> dict[str, str] | None:
    """Return the state and the title of one lamp, or None when it is unlit."""
    if not rows:
        return None
    lines = []
    for one in addresses(rows):
        line = describe_server(one["server"])
        if counted:
            line += f" - {len(one['projects'])} project(s)"
        lines.append(line)
    return {"state": worst(rows), "title": "\n".join(lines)}


def waiting_lamp(registrations: list[dict[str, Any]]) -> dict[str, str] | None:
    """Return the amber lamp of the agents an operator has yet to approve, or None."""
    waiting = [row for row in registrations if not row["approved_at"]]
    if not waiting:
        return None
    lines = [
        f"{row['name']} waits for approval, fingerprint {row['fingerprint']}"
        for row in waiting
    ]
    return {"state": "waiting", "title": "\n".join(lines), "to": "/agents"}


def project_entries(
    targets: list[dict[str, Any]], tagged: list[str] | None = None
) -> list[dict[str, str]]:
    """List organizations with their members, then the projects in none."""
    known = {target["name"] for target in targets}
    entries: list[dict[str, str]] = []
    for organization in targets:
        if organization["type"] != "organization":
            continue
        name = organization["name"]
        entries.append(
            {"value": name, "label": f"{name}, whole organization", "group": name}
        )
        entries.extend(
            {"value": member["name"], "label": member["name"], "group": name}
            for member in targets
            if name in member["organizations"]
        )
    entries.extend(
        {"value": target["name"], "label": target["name"], "group": "Projects"}
        for target in targets
        if target["type"] != "organization" and not target["organizations"]
    )
    entries.extend(
        {"value": name, "label": name, "group": "No longer a project"}
        for name in tagged or []
        if name not in known
    )
    return entries


HELPERS = {
    "ICONS": ICONS,
    "address": address,
    "addresses": addresses,
    "age": age,
    "ago": ago,
    "component": component,
    "coverage_tone": coverage_tone,
    "day": day,
    "describe_server": describe_server,
    "embedding_badge": embedding_badge,
    "enabled_rows": enabled_rows,
    "freshness": freshness,
    "go": go,
    "indexed_grade": indexed_grade,
    "markdown": markdown,
    "minute": minute,
    "minutes": minutes,
    "percent_of": percent_of,
    "placeholder": placeholder,
    "schedule_detail": schedule_detail,
    "schedule_level": schedule_level,
    "slug": slug,
    "thousands": thousands,
    "url_in_force": url_in_force,
    "waiting_of": waiting_of,
    "when": when,
}
