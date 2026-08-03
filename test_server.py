"""Offline tests for caldav-mcp: tool registration, validation and gating.

Runs without any CalDAV server or real credentials — a temporary config
is written and pointed to via server.CONFIG_PATH. Gating and input
validation must fire BEFORE any network connection; the fixture uses
.invalid hosts that can never resolve, so anything that reaches the
network fails loudly with a connection error.

    .venv/bin/python test_server.py        (macOS/Linux)
    .venv\\Scripts\\python.exe test_server.py  (Windows)
"""

import asyncio
import json
import sys
import tempfile
import types
from datetime import date, datetime
from pathlib import Path

# Fake keyring so the tests never touch the real OS keychain. Must be in
# sys.modules before server's lazy `import keyring` runs.
_keyring_store: dict[tuple[str, str], str] = {}
_fake_errors = types.ModuleType("keyring.errors")


class KeyringError(Exception):
    pass


_fake_errors.KeyringError = KeyringError
_fake_keyring = types.ModuleType("keyring")
_fake_keyring.errors = _fake_errors
_fake_keyring.get_password = lambda service, user: _keyring_store.get((service, user))
_fake_keyring.set_password = (
    lambda service, user, pw: _keyring_store.__setitem__((service, user), pw)
)
sys.modules["keyring"] = _fake_keyring
sys.modules["keyring.errors"] = _fake_errors

import server

FIXTURE = {
    "accounts": {
        "writable": {
            "url": "https://caldav.invalid/dav/",
            "username": "a@invalid",
            "password": "x",
            "allow_writes": True,
        },
        "readonly": {
            "url": "https://caldav.invalid/dav/",
            "username": "b@invalid",
            "password": "x",
        },
    }
}


async def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "accounts.json"
        cfg.write_text(json.dumps(FIXTURE), encoding="utf-8")
        server.CONFIG_PATH = cfg

        tools = await server.mcp.list_tools()
        names = sorted(t.name for t in tools)
        expected = {
            "list_accounts", "list_calendars", "search_events", "get_event",
            "create_event", "update_event", "cancel_event",
        }
        assert expected == set(names), f"tool mismatch: {expected ^ set(names)}"
        print("tool registration OK:", names)

        accounts = json.loads(server.list_accounts())
        assert [a["name"] for a in accounts] == ["readonly", "writable"]
        print("list_accounts OK")

        # unknown account is rejected with the available names listed
        try:
            server.list_calendars("nope")
            raise AssertionError("unknown account not rejected")
        except ValueError as e:
            assert "readonly" in str(e) and "writable" in str(e)
            print("unknown-account rejection OK")

        # write gating: no allow_writes -> refused before any connection
        for call in (
            lambda: server.create_event("readonly", "Personal", "Meeting",
                                        "2026-08-10T10:00"),
            lambda: server.update_event("readonly", "uid-1", summary="New"),
            lambda: server.cancel_event("readonly", "uid-1"),
        ):
            try:
                call()
                raise AssertionError("write on read-only account not refused")
            except PermissionError:
                pass
        print("write gating OK (create/update/cancel)")

        # date parsing: bare date -> all-day, ISO datetime -> aware local
        assert server._parse_when("2026-08-03", "x") == date(2026, 8, 3)
        parsed = server._parse_when("2026-08-03T14:30", "x")
        assert isinstance(parsed, datetime) and parsed.tzinfo is not None
        try:
            server._parse_when("03-08-2026", "since")
            raise AssertionError("bad date not rejected")
        except ValueError as e:
            assert "since" in str(e)
        print("date parsing OK")

        # bad dates rejected before any connection
        try:
            server.search_events("writable", since="not-a-date")
            raise AssertionError("bad search date not rejected")
        except ValueError:
            print("search date validation OK")
        try:
            server.create_event("writable", "Personal", "Meeting",
                                "2026-08-10T12:00", end="2026-08-10T10:00")
            raise AssertionError("end before start not rejected")
        except ValueError as e:
            assert "after" in str(e)
            print("start/end ordering validation OK")
        try:
            server.create_event("writable", "Personal", "Meeting",
                                "2026-08-10", end="2026-08-10T12:00")
            raise AssertionError("mixed all-day/timed not rejected")
        except ValueError as e:
            assert "all-day" in str(e)
            print("mixed date/datetime validation OK")

        # update with nothing to change rejected before any connection
        try:
            server.update_event("writable", "uid-1")
            raise AssertionError("empty update not rejected")
        except ValueError:
            print("empty-update validation OK")

        # valid create passes validation, then fails at connect —
        # .invalid can never resolve, which is exactly what we want here
        try:
            server.create_event("writable", "Personal", "Meeting",
                                "2026-08-10T10:00")
            raise AssertionError("should have failed at the connection stage")
        except (ValueError, PermissionError):
            raise AssertionError("valid create wrongly refused")
        except Exception:
            print("create pass-through OK (failed at connect as expected)")

        # password resolution: explicit config password wins
        assert server._resolve_password("writable", FIXTURE["accounts"]["writable"]) == "x"
        # keychain fallback when "password" is absent
        _keyring_store[(server.KEYRING_SERVICE, "kc")] = "s3cret"
        assert server._resolve_password("kc", {"username": "c@invalid"}) == "s3cret"
        del _keyring_store[(server.KEYRING_SERVICE, "kc")]
        print("password precedence OK")

        # missing everywhere -> loud error pointing at --set-password
        try:
            server._resolve_password("kc", {"username": "c@invalid"})
            raise AssertionError("missing password not rejected")
        except RuntimeError as e:
            assert "--set-password" in str(e)
            print("missing-password error OK")

        # no keychain backend (headless Linux) -> actionable error
        def _no_backend(service, user):
            raise KeyringError("no backend")

        _fake_keyring.get_password = _no_backend
        try:
            server._resolve_password("kc", {"username": "c@invalid"})
            raise AssertionError("keyring backend error not surfaced")
        except RuntimeError as e:
            assert "keychain backend" in str(e)
            print("no-backend error OK")
        finally:
            _fake_keyring.get_password = (
                lambda service, user: _keyring_store.get((service, user))
            )

    print("ALL CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
