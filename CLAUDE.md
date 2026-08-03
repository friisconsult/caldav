# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

`caldav-mcp` is a single-file Python MCP server (`server.py`, FastMCP over stdio) that gives Claude Desktop/Cowork/Code access to plain CalDAV calendars (SOGo, Nextcloud, Radicale, …) — the calendars not covered by the official Google/M365 connectors. It is the sibling of `../imap` (imap-mcp) and deliberately mirrors its structure and safety model: `server.py` holds all tools, `test_server.py` the tests, `install.py` the Claude Desktop registration.

## Commands

```bash
bash setup.sh                        # create .venv, install deps, register in Claude Desktop (idempotent)
.venv/bin/python server.py --check   # validate accounts.json + password resolution without starting the server
.venv/bin/python server.py --set-password "<account>"  # store a password in the OS keychain
.venv/bin/python test_server.py      # run tests (offline — no CalDAV server, no framework, plain asserts)
```

On Windows use `.\setup.ps1` and `.venv\Scripts\python.exe`. There is no pytest/lint setup; the test file is a script that prints per-check status and `ALL CHECKS PASSED`.

Configuration lives in `accounts.json` (gitignored, credentials — never commit or print it). `accounts.example.json` is the template; `install.py` copies it on first setup and registers the server as `caldav` in Claude Desktop's config.

## Architecture: config-level safety gating

As in imap-mcp, **all guardrails live in `accounts.json`, not in prompts or tool descriptions**, so they hold under prompt injection from event content. Every tool falls into one of two tiers, and any new tool must be gated the same way:

1. **Read tools** (list_accounts, list_calendars, search_events, get_event) — always allowed.
2. **Write tools** (create_event, update_event, cancel_event) — must call `_require_writes(account)` first, which raises `PermissionError` unless the account has `"allow_writes": true`. Deletion does not exist: `cancel_event` only sets `STATUS:CANCELLED` (reversible via `cancelled=false`); never add a real delete/`.delete()` call.
3. **There is no send tier at all** — events can never carry attendees (`create_event`/`update_event` deliberately have no attendee parameter), so the CalDAV server can never emit iTIP/iMIP invitation emails on our behalf. Do not add attendee support.

Gating and input validation run **before** any network connection (the tests rely on this — they use `.invalid` hosts that can never resolve).

Other invariants worth knowing:

- **Date/time inputs** go through `_parse_when()`: `YYYY-MM-DD` → `date` (all-day), ISO datetime → `datetime` (naive taken as local time). start and end must be the same kind; end must be after start. All of this fires pre-connection.
- **Recurring events** are expanded into occurrences by `search_events` (caldav `search(expand=True)`, client-side fallback via `recurring-ical-events`). `update_event` edits the series master — changing a single occurrence is not supported.
- **`update_event` with start but no end preserves the event's duration**; switching between all-day and timed requires an explicit end. `DURATION` is popped whenever `DTEND` is set (they are mutually exclusive per RFC 5545). Every write bumps `SEQUENCE`.
- **Connections** go through `_connect()` (caldav `DAVClient`, 30 s timeout). Config is re-read from disk on every call — no caching, so edits to `accounts.json` take effect immediately.
- **Passwords** resolve via `_resolve_password()`: explicit `"password"` in `accounts.json` wins, otherwise the OS keychain (`keyring`, service `caldav-mcp`, username = account name). Missing/broken resolution raises `RuntimeError` with the fix in the message; `--check` resolves every account. Tests inject a fake `keyring` into `sys.modules` (the import in `_resolve_password` is deliberately lazy to allow this).
- **stdout is the MCP protocol** — any diagnostic output (e.g. `_warn_if_synced`) must go to stderr.
- **Tool output** is always a JSON string (`json.dumps(..., ensure_ascii=False)`); user-facing errors are raised as `ValueError`/`PermissionError`/`RuntimeError` with messages that tell the model (or user) how to fix the problem, including what to change in `accounts.json`.
- **Calendar lookup** (`_find_calendar`) matches display name first, then the last URL path segment, both case-insensitive. `get_event`/`update_event`/`cancel_event` search all calendars when `calendar` is omitted.

## Adding or changing a tool

- Update the `expected` tool-name set in `test_server.py` — the tests assert exact tool registration.
- Add offline gating/validation tests there; input validation (dates, empty updates) must fire before any connection attempt.
- Update the tool table in `README.md`.
