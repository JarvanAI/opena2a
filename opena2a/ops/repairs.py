"""Report failed tool runs to the service and run the repairs a2aops may request."""

from contextlib import closing
import sqlite3

from ..daemon.events import open_tool_failure, tool_failure
from ..quota.accounts import AccountError, is_agyw_profile, load_accounts
from ..store import StoreError, open_db
from ..timeutil import format_utc


def sync_agy_profiles(home, accounts):
    """Keep the default HOME's status line in every tracked agyw profile HOME."""
    from ..router.launch import sync_agy_display_settings

    profiles = sorted({account.agyw_profile for account in accounts
                       if account.agent == 'antigravity' and account.tracked and is_agyw_profile(account.agyw_profile)})
    return [profile for profile in profiles if not sync_agy_display_settings(home, profile, bootstrapped_only=True)]


def _agy_display_settings():
    from .agy_switch_host import default_home

    return not sync_agy_profiles(default_home(), load_accounts())


# Each repair is idempotent, changes only OpenA2A-managed local state and checks its own result.
REPAIRS = {'agy_display_settings': _agy_display_settings}
_FIXES = {('agy_launch', 'launch_statusline_skipped'): ('agy_display_settings',)}


def repairs_for(view):
    """The repairs that can fix this event's reported failure."""
    failure = tool_failure(view.get('evidence')) if view.get('code') == 'tool_failed' else None
    return _FIXES.get(failure, ())


def run_repair(action):
    try:
        return REPAIRS[action]() is True
    except (AccountError, OSError, ValueError):
        return False


def report_failure(tool, code):
    """Open a `tool_failed` event so a2aops can repair or escalate it; never fails the caller."""
    try:
        with closing(open_db()) as conn:
            open_tool_failure(conn, tool, code, format_utc(), agent='antigravity')
    except (OSError, ValueError, StoreError, sqlite3.Error):
        pass
