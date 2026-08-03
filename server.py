"""CalDAV MCP server — calendar access for Claude (Desktop/Cowork/Code).

Multi-account CalDAV via accounts.json. Read operations (list calendars,
search events, read an event) work on every account. Write operations
(create/update/cancel events) require "allow_writes": true on the account
in accounts.json — without it every write tool refuses. There is no
delete: "cancel" sets STATUS:CANCELLED on the event (reversible), the
event itself stays on the server. Events never carry attendees, so the
server can never send scheduling invitations on our behalf.
"""

import json
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

import caldav
from caldav.lib import error as caldav_error
from mcp.server.fastmcp import FastMCP

CONFIG_PATH = Path(__file__).parent / "accounts.json"
DEFAULT_WINDOW_DAYS = 30       # search window when since/until are omitted
DESCRIPTION_PREVIEW_CHARS = 4000
KEYRING_SERVICE = "caldav-mcp"

mcp = FastMCP("caldav")


def _load_accounts() -> dict:
    if not CONFIG_PATH.exists():
        raise RuntimeError(
            f"Config file not found: {CONFIG_PATH}. "
            "Copy accounts.example.json to accounts.json and fill in credentials."
        )
    with open(CONFIG_PATH, encoding="utf-8") as f:
        data = json.load(f)
    accounts = data.get("accounts", {})
    if not accounts:
        raise RuntimeError(f"No accounts defined in {CONFIG_PATH}")
    return accounts


def _get_account(name: str) -> dict:
    accounts = _load_accounts()
    if name not in accounts:
        raise ValueError(
            f"Unknown account '{name}'. Available: {', '.join(sorted(accounts))}"
        )
    return accounts[name]


def _resolve_password(name: str, acc: dict) -> str:
    """Resolve the password for an account.

    Precedence: explicit "password" in accounts.json (legacy, discouraged)
    -> OS keychain (service "caldav-mcp", username = account name). Fails
    loudly so a misconfigured account surfaces at --check time rather
    than at first use."""
    if password := acc.get("password"):
        return password
    try:
        import keyring
        from keyring.errors import KeyringError
    except ImportError as exc:
        raise RuntimeError(
            f"Account '{name}' has no \"password\" in accounts.json and the "
            f"keyring package is not installed. Re-run setup, or add the "
            f"password to accounts.json."
        ) from exc
    try:
        password = keyring.get_password(KEYRING_SERVICE, name)
    except KeyringError as exc:
        # Headless Linux with no Secret Service is the common case here.
        raise RuntimeError(
            f"No OS keychain backend available for account '{name}'. Either "
            f"install a keyring backend or set \"password\" on the account "
            f"in accounts.json. Original error: {exc}"
        ) from exc
    if not password:
        raise RuntimeError(
            f"No password found for account '{name}' — either set "
            f"\"password\" in accounts.json or store one in the OS keychain "
            f"with: python server.py --set-password '{name}'"
        )
    return password


def _connect(name: str) -> caldav.DAVClient:
    acc = _get_account(name)
    return caldav.DAVClient(
        url=acc["url"],
        username=acc["username"],
        password=_resolve_password(name, acc),
        timeout=30,
    )


def _warn_if_synced(path: Path) -> None:
    """Warn (on stderr — stdout is the MCP protocol) when the config file
    lives in a folder that gets synced to a cloud service."""
    markers = ("Dropbox", "Mobile Documents", "CloudStorage", "iCloud",
               "OneDrive", "Google Drive")
    hit = next((m for m in markers if m in str(path)), None)
    if hit:
        print(
            f"WARNING: {path} appears to live in a synced folder ({hit}) — "
            f"plain-text credentials may be uploaded. Move the project, or "
            f"remove \"password\" from accounts.json and use "
            f"--set-password to keep passwords in the OS keychain.",
            file=sys.stderr,
        )


def _require_writes(name: str) -> dict:
    acc = _get_account(name)
    if not acc.get("allow_writes", False):
        raise PermissionError(
            f"Account '{name}' is read-only. Set \"allow_writes\": true on the "
            f"account in accounts.json to enable event create/update/cancel."
        )
    return acc


def _parse_when(value: str, param: str) -> date | datetime:
    """Parse 'YYYY-MM-DD' (all-day date) or an ISO datetime like
    '2026-08-03T14:30'. Naive datetimes are taken as local time."""
    try:
        if len(value) == 10:
            return datetime.strptime(value, "%Y-%m-%d").date()
        dt = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(
            f"{param} must be YYYY-MM-DD or an ISO datetime "
            f"(YYYY-MM-DDTHH:MM), got: {value!r}"
        )
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt


def _as_datetime(value: date | datetime) -> datetime:
    """Normalize a date to local midnight so ranges/sorting can compare."""
    if isinstance(value, datetime):
        return value
    return datetime.combine(value, time.min).astimezone()


def _is_all_day(value: date | datetime) -> bool:
    return not isinstance(value, datetime)


def _calendars(client: caldav.DAVClient) -> list:
    calendars = client.principal().calendars()
    if not calendars:
        raise RuntimeError("The account has no calendars.")
    return calendars


def _calendar_key(cal) -> str:
    """Stable identifier: the calendar's display name, falling back to the
    last path segment of its URL."""
    return cal.name or str(cal.url).rstrip("/").rsplit("/", 1)[-1]


def _find_calendar(calendars: list, name: str):
    for cal in calendars:
        if (cal.name or "").lower() == name.lower():
            return cal
    for cal in calendars:
        if str(cal.url).rstrip("/").rsplit("/", 1)[-1].lower() == name.lower():
            return cal
    raise ValueError(
        f"No calendar named {name!r}. Available: "
        f"{sorted(_calendar_key(c) for c in calendars)}"
    )


def _event_by_uid(calendars: list, uid: str):
    """Locate an event by UID across calendars. Returns (calendar, event)."""
    for cal in calendars:
        try:
            return cal, cal.event_by_uid(uid)
        except caldav_error.NotFoundError:
            continue
    searched = sorted(_calendar_key(c) for c in calendars)
    raise ValueError(f"No event with uid {uid!r} in calendars: {searched}")


def _prop_str(comp, name: str) -> str | None:
    value = comp.get(name)
    return str(value) if value else None


def _event_times(comp) -> tuple:
    """(start, end) from a VEVENT — DTEND, or DTSTART + DURATION, or start."""
    start_prop = comp.get("DTSTART")
    start = start_prop.dt if start_prop is not None else None
    end_prop = comp.get("DTEND")
    if end_prop is not None:
        end = end_prop.dt
    elif start is not None and comp.get("DURATION") is not None:
        end = start + comp.get("DURATION").dt
    else:
        end = start
    return start, end


def _event_summary(comp, calendar: str | None = None) -> dict:
    start, end = _event_times(comp)
    info = {
        "uid": _prop_str(comp, "UID"),
        "summary": _prop_str(comp, "SUMMARY") or "(no title)",
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
        "all_day": start is not None and _is_all_day(start),
        "location": _prop_str(comp, "LOCATION"),
        "status": _prop_str(comp, "STATUS"),
        "recurring": comp.get("RRULE") is not None
        or comp.get("RECURRENCE-ID") is not None,
    }
    rec_id = comp.get("RECURRENCE-ID")
    if rec_id is not None:
        info["recurrence_id"] = rec_id.dt.isoformat()
    if calendar is not None:
        info["calendar"] = calendar
    return info


def _set_prop(comp, name: str, value) -> None:
    comp.pop(name, None)
    comp.add(name, value)


def _bump_sequence(comp) -> None:
    current = comp.get("SEQUENCE")
    _set_prop(comp, "SEQUENCE", (int(current) if current is not None else 0) + 1)


@mcp.tool()
def list_accounts() -> str:
    """List the configured CalDAV account names (use these as the 'account'
    parameter in the other tools). Does not connect to any server."""
    accounts = _load_accounts()
    result = [
        {"name": name, "url": acc["url"], "username": acc["username"]}
        for name, acc in sorted(accounts.items())
    ]
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
def list_calendars(account: str) -> str:
    """List the calendars on an account (name to use as the 'calendar'
    parameter in the other tools)."""
    with _connect(account) as client:
        result = [
            {"calendar": _calendar_key(cal), "url": str(cal.url)}
            for cal in _calendars(client)
        ]
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
def search_events(
    account: str,
    calendar: str | None = None,
    text: str | None = None,
    since: str | None = None,
    until: str | None = None,
    include_cancelled: bool = False,
    limit: int = 50,
) -> str:
    """Search events in a time window, soonest first. Read-only.

    Searches one calendar, or every calendar on the account when
    `calendar` is omitted — each result then says which calendar it is
    in. since/until: YYYY-MM-DD or ISO datetime (since inclusive, until
    exclusive); the default window is today until +30 days. Recurring
    events are expanded into their individual occurrences within the
    window. text: case-insensitive substring match on title, location
    and description. Cancelled events are hidden unless
    include_cancelled=true.
    """
    start = _parse_when(since, "since") if since else date.today()
    end = _parse_when(until, "until") if until else None
    start_dt = _as_datetime(start)
    end_dt = _as_datetime(end) if end else start_dt + timedelta(days=DEFAULT_WINDOW_DAYS)
    if end_dt <= start_dt:
        raise ValueError(f"until ({end_dt}) must be after since ({start_dt})")

    results = []
    with _connect(account) as client:
        calendars = _calendars(client)
        if calendar is not None:
            calendars = [_find_calendar(calendars, calendar)]
        searched = []
        for cal in calendars:
            cal_key = _calendar_key(cal)
            searched.append(cal_key)
            for event in cal.search(start=start_dt, end=end_dt, event=True,
                                    expand=True):
                comp = event.icalendar_component
                if comp is None:
                    continue
                status = (_prop_str(comp, "STATUS") or "").upper()
                if status == "CANCELLED" and not include_cancelled:
                    continue
                if text:
                    haystack = " ".join(
                        _prop_str(comp, p) or ""
                        for p in ("SUMMARY", "LOCATION", "DESCRIPTION")
                    )
                    if text.lower() not in haystack.lower():
                        continue
                results.append(_event_summary(comp, calendar=cal_key))

    results.sort(key=lambda e: e["start"] or "")
    truncated = len(results) > limit
    return json.dumps(
        {
            "results": results[:limit],
            "total_found": len(results),
            "truncated": truncated,
            "window": {"since": start_dt.isoformat(), "until": end_dt.isoformat()},
            "calendars_searched": searched,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def get_event(account: str, uid: str, calendar: str | None = None) -> str:
    """Fetch one event by uid: full details including description,
    organizer and attendees (read-only display — this server never
    modifies or emails attendees). Searches all calendars unless
    `calendar` is given."""
    with _connect(account) as client:
        calendars = _calendars(client)
        if calendar is not None:
            calendars = [_find_calendar(calendars, calendar)]
        cal, event = _event_by_uid(calendars, uid)
        comp = event.icalendar_component

        info = _event_summary(comp, calendar=_calendar_key(cal))
        description = _prop_str(comp, "DESCRIPTION") or ""
        info["description"] = description[:DESCRIPTION_PREVIEW_CHARS]
        info["description_truncated"] = len(description) > DESCRIPTION_PREVIEW_CHARS
        organizer = comp.get("ORGANIZER")
        info["organizer"] = (
            str(organizer).removeprefix("mailto:") if organizer else None
        )
        attendees = comp.get("ATTENDEE")
        if attendees is not None:
            if not isinstance(attendees, list):
                attendees = [attendees]
            info["attendees"] = [
                str(a).removeprefix("mailto:") for a in attendees
            ]
        rrule = comp.get("RRULE")
        if rrule is not None:
            info["rrule"] = rrule.to_ical().decode()
    return json.dumps(info, ensure_ascii=False, indent=2)


@mcp.tool()
def create_event(
    account: str,
    calendar: str,
    summary: str,
    start: str,
    end: str | None = None,
    location: str | None = None,
    description: str | None = None,
) -> str:
    """Create an event (requires allow_writes on the account).

    start/end: YYYY-MM-DD for an all-day event, or an ISO datetime like
    2026-08-03T14:30 (naive times are local time). When end is omitted
    it defaults to +1 hour (timed) or +1 day (all-day). start and end
    must be the same kind (both dates or both datetimes). Attendees are
    deliberately not supported — this server never sends invitations."""
    _require_writes(account)
    start_val = _parse_when(start, "start")
    if end is not None:
        end_val = _parse_when(end, "end")
        if _is_all_day(start_val) != _is_all_day(end_val):
            raise ValueError(
                "start and end must both be dates (all-day) or both datetimes"
            )
    elif _is_all_day(start_val):
        end_val = start_val + timedelta(days=1)
    else:
        end_val = start_val + timedelta(hours=1)
    if end_val <= start_val:
        raise ValueError(f"end ({end_val}) must be after start ({start_val})")

    extras = {}
    if location:
        extras["location"] = location
    if description:
        extras["description"] = description

    with _connect(account) as client:
        cal = _find_calendar(_calendars(client), calendar)
        event = cal.save_event(
            dtstart=start_val, dtend=end_val, summary=summary, **extras
        )
        comp = event.icalendar_component
        result = _event_summary(comp, calendar=_calendar_key(cal))
    result["created"] = True
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
def update_event(
    account: str,
    uid: str,
    calendar: str | None = None,
    summary: str | None = None,
    start: str | None = None,
    end: str | None = None,
    location: str | None = None,
    description: str | None = None,
) -> str:
    """Update fields on an existing event (requires allow_writes).
    Omitted parameters are left unchanged; moving start without end keeps
    the event's duration. On a recurring event this changes the whole
    series (the master), not a single occurrence. Attendees can never be
    added or changed here."""
    _require_writes(account)
    if all(v is None for v in (summary, start, end, location, description)):
        raise ValueError(
            "Provide at least one of summary/start/end/location/description"
        )
    start_val = _parse_when(start, "start") if start is not None else None
    end_val = _parse_when(end, "end") if end is not None else None
    if (start_val is not None and end_val is not None
            and _is_all_day(start_val) != _is_all_day(end_val)):
        raise ValueError(
            "start and end must both be dates (all-day) or both datetimes"
        )

    with _connect(account) as client:
        calendars = _calendars(client)
        if calendar is not None:
            calendars = [_find_calendar(calendars, calendar)]
        cal, event = _event_by_uid(calendars, uid)
        comp = event.icalendar_component

        if start_val is not None or end_val is not None:
            old_start, old_end = _event_times(comp)
            new_start = start_val if start_val is not None else old_start
            if end_val is not None:
                new_end = end_val
            elif (start_val is not None and old_start is not None
                    and old_end is not None
                    and _is_all_day(start_val) == _is_all_day(old_start)):
                new_end = start_val + (old_end - old_start)  # keep duration
            elif start_val is not None and old_start is not None:
                raise ValueError(
                    "Changing between all-day and timed requires an explicit end"
                )
            else:
                new_end = old_end
            if new_start is None:
                raise ValueError("Event has no start — provide both start and end")
            if new_end is not None and new_end <= new_start:
                raise ValueError(
                    f"end ({new_end}) must be after start ({new_start})"
                )
            _set_prop(comp, "DTSTART", new_start)
            if new_end is not None:
                comp.pop("DURATION", None)  # DTEND and DURATION are exclusive
                _set_prop(comp, "DTEND", new_end)

        if summary is not None:
            _set_prop(comp, "SUMMARY", summary)
        if location is not None:
            _set_prop(comp, "LOCATION", location)
        if description is not None:
            _set_prop(comp, "DESCRIPTION", description)
        _bump_sequence(comp)
        event.save()
        result = _event_summary(comp, calendar=_calendar_key(cal))
    result["updated"] = True
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
def cancel_event(
    account: str, uid: str, calendar: str | None = None, cancelled: bool = True
) -> str:
    """Mark an event as cancelled (requires allow_writes). This is the
    ONLY removal this server offers — the event stays on the server with
    STATUS:CANCELLED and can be restored with cancelled=false; nothing is
    ever deleted. Cancelled events are hidden from search_events unless
    include_cancelled=true."""
    _require_writes(account)
    with _connect(account) as client:
        calendars = _calendars(client)
        if calendar is not None:
            calendars = [_find_calendar(calendars, calendar)]
        cal, event = _event_by_uid(calendars, uid)
        comp = event.icalendar_component
        _set_prop(comp, "STATUS", "CANCELLED" if cancelled else "CONFIRMED")
        _bump_sequence(comp)
        event.save()
        result = _event_summary(comp, calendar=_calendar_key(cal))
    result["cancelled"] = cancelled
    return json.dumps(result, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    if "--set-password" in sys.argv:
        idx = sys.argv.index("--set-password")
        if idx + 1 >= len(sys.argv):
            print("Usage: server.py --set-password <account>", file=sys.stderr)
            sys.exit(2)
        name = sys.argv[idx + 1]
        if name not in _load_accounts():
            print(
                f"Unknown account {name!r}. Available: "
                f"{', '.join(sorted(_load_accounts()))}",
                file=sys.stderr,
            )
            sys.exit(2)
        import getpass

        import keyring

        # getpass keeps the secret out of shell history and the process table
        password = getpass.getpass(f"Password for {name!r}: ")
        if not password:
            print("Empty password — nothing stored.", file=sys.stderr)
            sys.exit(2)
        keyring.set_password(KEYRING_SERVICE, name, password)
        print(f"Stored password for {name!r} in the OS keychain. You can now "
              f"remove \"password\" from that account in accounts.json.")
        sys.exit(0)

    if "--check" in sys.argv:
        accounts = _load_accounts()
        _warn_if_synced(CONFIG_PATH)
        failed = []
        for name, acc in sorted(accounts.items()):
            try:
                _resolve_password(name, acc)
            except RuntimeError as e:
                failed.append(name)
                print(f"  {name}: NO PASSWORD — {e}")
                continue
            source = "accounts.json" if acc.get("password") else "OS keychain"
            print(f"  {name}: password from {source}")
        if failed:
            print(f"Config INCOMPLETE: no password for {', '.join(failed)}")
            sys.exit(1)
        print(f"Config OK: {len(accounts)} account(s): {', '.join(sorted(accounts))}")
        sys.exit(0)

    _warn_if_synced(CONFIG_PATH)
    mcp.run()
