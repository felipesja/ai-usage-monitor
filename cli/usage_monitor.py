#!/usr/bin/env python3
"""Terminal dashboard for Claude, Codex, Cursor, Grok, and Antigravity subscription usage."""

from __future__ import annotations

import argparse
import base64
import calendar
import concurrent.futures
import datetime as dt
import getpass
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

try:
    import curses
except ModuleNotFoundError:
    # Windows Python ships without curses. Only the TUI (`watch`) needs it; the
    # other commands — credential setup included — keep working.
    curses = None  # type: ignore[assignment]


APP = "ai-usage-monitor"
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / APP
CLAUDE_DIR = CONFIG_DIR / "claude"
CODEX_DIR = CONFIG_DIR / "codex"
CURSOR_CONFIG = CONFIG_DIR / "cursor.json"
# Unregistered live Codex CLI session — stored profiles use their directory name.
CODEX_LIVE_ACCOUNT = "ChatGPT"
CONFIG_FILE = CONFIG_DIR / "config.json"
# Percentages at which a limit fires a notification, each level once as usage
# rises through it. Editable in config.json ("alert_thresholds").
DEFAULT_ALERT_THRESHOLDS = [80, 90, 95, 98, 100]
# A level only re-arms once usage falls this many points below it, so a meter
# hovering on a boundary (e.g. Codex jittering around 80%) does not re-notify
# every refresh. A real reset drops usage to ~0, far past this margin.
ALERT_REARM_MARGIN = 5
CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLAUDE_PROFILE_URL = "https://api.anthropic.com/api/oauth/profile"
CLAUDE_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
CLAUDE_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
CLAUDE_SESSION_SECONDS = 5 * 3600  # the 5h quota window, also the standby horizon
CLAUDE_CONFIG_TIE_SECONDS = 600  # environments this close apart are both in use
CLAUDE_ACTIVE_ACCOUNT_FILE = CONFIG_DIR / "claude-active-account.json"
# CLIProxyAPI keeps one JSON credential per account in this directory next to
# the home it serves; a Codex CLI pointed at it burns the quota of the account
# *the proxy* picks, not the one in its own auth.json.
CLIPROXY_DIR_NAME = ".cli-proxy-api"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "0.0.0.0", "[::1]")
GROK_BILLING_URL = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
GROK_SETTINGS_URL = "https://cli-chat-proxy.grok.com/v1/settings"
GROK_TOKEN_URL = "https://auth.x.ai/oauth2/token"
# Refresh the Grok CLI token when under this many seconds remain, matching Claude.
GROK_REFRESH_BUFFER = 120
ANTIGRAVITY_LOAD_CODE_ASSIST_URL = "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist"
ANTIGRAVITY_QUOTA_SUMMARY_URL = "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary"
ANTIGRAVITY_AVAILABLE_MODELS_URL = "https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels"
ANTIGRAVITY_TOKEN_URL = "https://oauth2.googleapis.com/token"
ANTIGRAVITY_DEFAULT_CLIENT_ID = "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com"
ANTIGRAVITY_CACHE = CONFIG_DIR / "antigravity.json"
ANTIGRAVITY_USER_AGENT = "antigravity/cli/2.0.0"
ANTIGRAVITY_DEFAULT_PROJECT = "aicode-consumers"
ANTIGRAVITY_REFRESH_BUFFER = 120
CODEX_TOKEN_URL = "https://auth.openai.com/oauth/token"
CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CODEX_REFRESH_BUFFER = 120
CURSOR_EVENTS_URL = "https://cursor.com/api/dashboard/get-filtered-usage-events"
# Cursor caps pageSize at 1000 (400 above that); 5 pages covers any real cycle.
CURSOR_EVENTS_PAGE_SIZE = 1000
CURSOR_EVENTS_MAX_PAGES = 5
WEEK_SECONDS = 7 * 24 * 3600


@dataclass
class Meter:
    label: str
    percent: float | None = None
    reset_at: str | None = None
    used: str | None = None
    limit: str | None = None


@dataclass
class Provider:
    name: str
    account: str
    plan: str = ""
    email: str = ""
    standby: bool = False
    meters: list[Meter] = field(default_factory=list)
    details: list[str] = field(default_factory=list)
    error: str | None = None

    def label(self) -> str:
        return self.email or self.account


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    for candidate in (CONFIG_DIR, CLAUDE_DIR, CODEX_DIR, path):
        if candidate.exists():
            candidate.chmod(0o700)


def write_private_json(path: Path, value: dict[str, Any]) -> None:
    ensure_private_dir(path.parent)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    temp.chmod(0o600)
    temp.replace(path)


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def normalize_thresholds(values: Any) -> list[int]:
    """Sanitize a thresholds list: ints in 1..100, unique, ascending.

    Falls back to the defaults when the value is missing or unusable, so a
    hand-edited config that goes wrong still notifies instead of going silent.
    """
    if not isinstance(values, list):
        return list(DEFAULT_ALERT_THRESHOLDS)
    cleaned = set()
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        level = round(value)
        if 1 <= level <= 100:
            cleaned.add(level)
    return sorted(cleaned) if cleaned else list(DEFAULT_ALERT_THRESHOLDS)


def load_alert_thresholds() -> list[int]:
    """Notification levels from config.json, or the defaults if absent/broken."""
    try:
        return normalize_thresholds(read_json(CONFIG_FILE).get("alert_thresholds"))
    except (OSError, ValueError):
        return list(DEFAULT_ALERT_THRESHOLDS)


def ensure_config_file() -> None:
    """Write config.json with the default thresholds so the user has one to edit."""
    if CONFIG_FILE.exists():
        return
    try:
        write_private_json(CONFIG_FILE, {"alert_thresholds": list(DEFAULT_ALERT_THRESHOLDS)})
    except OSError:
        pass


def request_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 12,
) -> dict[str, Any]:
    data = json.dumps(body).encode() if body is not None else None
    all_headers = {"Accept": "application/json", **(headers or {})}
    if body is not None:
        all_headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=all_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        message = f"HTTP {exc.code}"
        try:
            payload = json.loads(exc.read().decode("utf-8"))
            message += f": {payload.get('error', payload.get('message', 'API failure'))}"
        except Exception:
            pass
        raise RuntimeError(message) from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"network unavailable: {exc.reason}") from None


def request_form(
    url: str,
    body: dict[str, str],
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 30,
) -> dict[str, Any]:
    """POST application/x-www-form-urlencoded — OIDC token refresh."""
    data = urllib.parse.urlencode(body).encode()
    all_headers = {
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
        **(headers or {}),
    }
    request = urllib.request.Request(url, data=data, headers=all_headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        message = f"HTTP {exc.code}"
        try:
            payload = json.loads(exc.read().decode("utf-8"))
            message += f": {payload.get('error', payload.get('message', 'API failure'))}"
        except Exception:
            pass
        raise RuntimeError(message) from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"network unavailable: {exc.reason}") from None


def safe_name(value: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9_.-]+", "-", value.strip()).strip("-.")
    if not value:
        raise ValueError("invalid profile name")
    return value


def claude_keychain_read() -> dict[str, Any] | None:
    """The Claude Code session from the macOS Keychain, or None.

    On macOS the CLI stores OAuth credentials in the Keychain (service
    "Claude Code-credentials") instead of `.credentials.json` — even when
    CLAUDE_CONFIG_DIR points elsewhere. The user may see a Keychain
    permission prompt on the first read.
    """
    if sys.platform != "darwin":
        return None
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(result.stdout)
    except (OSError, subprocess.CalledProcessError, json.JSONDecodeError):
        return None


def register_claude(name: str, data: dict[str, Any]) -> None:
    oauth = data.get("claudeAiOauth") or {}
    if not oauth.get("accessToken") or not oauth.get("refreshToken"):
        raise RuntimeError("the source does not contain a complete Claude OAuth session")
    target = CLAUDE_DIR / name / ".credentials.json"
    write_private_json(target, data)
    print(f"Claude profile '{name}' registered at {target.parent}")


def claude_add(name: str, source: Path) -> None:
    name = safe_name(name)
    if source.exists():
        data = read_json(source)
    else:
        # macOS: the active session lives in the Keychain, not on disk.
        data = claude_keychain_read()
        if data is None:
            raise RuntimeError(f"{source}: not found")
    register_claude(name, data)


def claude_login(name: str, email: str | None) -> None:
    name = safe_name(name)
    with tempfile.TemporaryDirectory(prefix="ai-usage-claude-login-") as temp:
        temp_dir = Path(temp)
        temp_dir.chmod(0o700)
        env = os.environ.copy()
        env["CLAUDE_CONFIG_DIR"] = str(temp_dir)
        command = ["claude", "auth", "login", "--claudeai"]
        if email:
            command.extend(["--email", email])
        try:
            subprocess.run(command, env=env, check=True)
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"Claude login exited with code {exc.returncode}") from None
        source = temp_dir / ".credentials.json"
        if source.exists():
            claude_add(name, source)
            return
        # macOS: the login lands in the Keychain even with CLAUDE_CONFIG_DIR
        # set, so capture it from there. Note that in this case the CLI also
        # replaced the default session's Keychain entry — the "does not disturb
        # open sessions" promise only holds where the temp profile works.
        data = claude_keychain_read()
        if data is None:
            raise RuntimeError("login finished without creating a credential")
        register_claude(name, data)


def default_codex_home() -> Path:
    override = os.environ.get("CODEX_HOME")
    return Path(override) if override else Path.home() / ".codex"


def jwt_claims(token: str) -> dict[str, Any]:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        return claims if isinstance(claims, dict) else {}
    except Exception:
        return {}


def jwt_email(token: str) -> str:
    return str(jwt_claims(token).get("email") or "")


def codex_email_from(home: Path) -> str:
    try:
        auth = read_json(home / "auth.json")
        token = (auth.get("tokens") or {}).get("id_token") or ""
        return jwt_email(token)
    except Exception:
        return ""


def refresh_codex_auth(home: Path, force: bool = False) -> dict[str, Any]:
    """Renew the ChatGPT access token in `$CODEX_HOME/auth.json` when it is stale."""
    path = home / "auth.json"
    data = read_json(path)
    tokens = data.get("tokens") or {}
    access = str(tokens.get("access_token") or "")
    refresh = str(tokens.get("refresh_token") or "")
    expires = float(jwt_claims(access).get("exp") or 0)
    if not force and expires > time.time() + CODEX_REFRESH_BUFFER:
        return data
    if not refresh:
        raise RuntimeError("session expired — log into this account in the Codex CLI, then add it again")
    response = request_json(
        CODEX_TOKEN_URL,
        method="POST",
        body={
            "client_id": CODEX_CLIENT_ID,
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "scope": "openid profile email",
        },
        timeout=30,
    )
    if not response.get("access_token"):
        raise RuntimeError("ChatGPT token refresh did not return an access token")
    tokens["access_token"] = response["access_token"]
    if response.get("refresh_token"):
        tokens["refresh_token"] = response["refresh_token"]
    if response.get("id_token"):
        tokens["id_token"] = response["id_token"]
    data["tokens"] = tokens
    data["last_refresh"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    write_private_json(path, data)
    return data


def _codex_window(block: Any) -> dict[str, Any] | None:
    if not isinstance(block, dict) or not block:
        return None
    seconds = block.get("limit_window_seconds", block.get("window_seconds"))
    minutes = (float(seconds) / 60) if isinstance(seconds, (int, float)) else block.get("windowDurationMins")
    reset = block.get("reset_at", block.get("resets_at", block.get("resetsAt")))
    percent = block.get("used_percent", block.get("usedPercent"))
    return {"usedPercent": percent, "windowDurationMins": minutes, "resetsAt": reset}


def _codex_usage_headers(tokens: dict[str, Any]) -> dict[str, str]:
    access = str(tokens.get("access_token") or "")
    if not access:
        raise RuntimeError("Codex auth.json has no access token")
    headers = {
        "Authorization": f"Bearer {access}",
        "User-Agent": "codex-cli",
        "Accept": "application/json",
    }
    account_id = str(tokens.get("account_id") or "")
    if account_id:
        headers["ChatGPT-Account-Id"] = account_id
    return headers


def codex_http(home: Path) -> dict[str, Any]:
    data = refresh_codex_auth(home)
    try:
        usage = request_json(CODEX_USAGE_URL, headers=_codex_usage_headers(data.get("tokens") or {}))
    except RuntimeError as exc:
        if "401" not in str(exc) and "403" not in str(exc):
            raise
        data = refresh_codex_auth(home, force=True)
        usage = request_json(CODEX_USAGE_URL, headers=_codex_usage_headers(data.get("tokens") or {}))
    rate = usage.get("rate_limit") or usage.get("rateLimit") or {}
    return {
        "rateLimits": {
            "planType": usage.get("plan_type") or usage.get("planType") or "",
            "primary": _codex_window(rate.get("primary_window") or rate.get("primary")),
            "secondary": _codex_window(rate.get("secondary_window") or rate.get("secondary")),
            "credits": usage.get("credits") or rate.get("credits") or {},
        }
    }


def emails_match(left: str, right: str) -> bool:
    return bool(left) and left.lower() == right.lower()


def codex_profile_dirs() -> list[Path]:
    if not CODEX_DIR.exists():
        return []
    return sorted(
        path
        for path in CODEX_DIR.iterdir()
        if not path.name.startswith(".") and (path / "auth.json").is_file()
    )


def write_codex_file_store(home: Path) -> None:
    """Force file-backed credentials so a stored profile owns its auth.json."""
    ensure_private_dir(home)
    path = home / "config.toml"
    path.write_text('cli_auth_credentials_store = "file"\n', encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def copy_codex_auth(source_home: Path, dest_home: Path) -> None:
    source = source_home / "auth.json"
    if not source.is_file():
        raise RuntimeError(f"{source}: not found; run `codex login` first")
    data = read_json(source)
    tokens = data.get("tokens") or {}
    if not tokens.get("id_token"):
        raise RuntimeError("the source does not contain a Codex login")
    write_private_json(dest_home / "auth.json", data)
    write_codex_file_store(dest_home)


def sync_codex_auth(source_home: Path, dest_home: Path) -> None:
    source = source_home / "auth.json"
    dest = dest_home / "auth.json"
    if not source.is_file() or not dest.is_file():
        return
    try:
        write_private_json(dest, read_json(source))
    except (OSError, ValueError):
        pass


def sync_live_codex_profiles() -> None:
    """Keep stored copies of the live CLI account on the same token lineage.

    Codex refresh tokens are single-use. While the CLI is logged into a
    registered account, the live `auth.json` is the one that gets refreshed;
    copies would go stale (or invalidate the CLI) unless they are overwritten
    with that current file.
    """
    live = default_codex_home()
    live_email = codex_email_from(live)
    if not live_email:
        return
    for path in codex_profile_dirs():
        if emails_match(codex_email_from(path), live_email):
            sync_codex_auth(live, path)


def register_codex(name: str, source_home: Path) -> None:
    name = safe_name(name)
    copy_codex_auth(source_home, CODEX_DIR / name)
    print(f"Codex profile '{name}' registered at {CODEX_DIR / name}")


def codex_add(name: str, source: Path | None = None) -> None:
    source_home = source if source is not None else default_codex_home()
    if source is not None and source.name == "auth.json":
        source_home = source.parent
    register_codex(name, source_home)


def codex_login(name: str) -> None:
    name = safe_name(name)
    with tempfile.TemporaryDirectory(prefix="ai-usage-codex-login-") as temp:
        temp_dir = Path(temp)
        try:
            temp_dir.chmod(0o700)
        except OSError:
            pass
        write_codex_file_store(temp_dir)
        env = os.environ.copy()
        binary = codex_bin()
        env["PATH"] = f"{Path(binary).parent}{os.pathsep}{env.get('PATH', '')}"
        env["CODEX_HOME"] = str(temp_dir)
        try:
            subprocess.run([*codex_argv("login")], env=env, check=True)
        except FileNotFoundError:
            raise RuntimeError("Codex CLI not found") from None
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"Codex login exited with code {exc.returncode}") from None
        if not (temp_dir / "auth.json").is_file():
            raise RuntimeError("login finished without creating auth.json")
        register_codex(name, temp_dir)


def refresh_claude(path: Path, data: dict[str, Any]) -> dict[str, Any]:
    oauth = data["claudeAiOauth"]
    expires_at = float(oauth.get("expiresAt") or 0)
    if expires_at > time.time() * 1000 + 120_000:
        return data
    scopes = oauth.get("scopes") or []
    response = request_json(
        CLAUDE_TOKEN_URL,
        method="POST",
        headers={"User-Agent": "claude-code/2"},
        body={
            "grant_type": "refresh_token",
            "refresh_token": oauth["refreshToken"],
            "client_id": CLAUDE_CLIENT_ID,
            "scope": " ".join(scopes),
        },
        timeout=30,
    )
    oauth["accessToken"] = response["access_token"]
    oauth["refreshToken"] = response.get("refresh_token", oauth["refreshToken"])
    oauth["expiresAt"] = int(time.time() * 1000 + int(response.get("expires_in", 28_800)) * 1000)
    if response.get("refresh_token_expires_in"):
        oauth["refreshTokenExpiresAt"] = int(
            time.time() * 1000 + int(response["refresh_token_expires_in"]) * 1000
        )
    if response.get("scope"):
        oauth["scopes"] = response["scope"].split()
    write_private_json(path, data)
    return data


def collect_claude(profile_dir: Path) -> Provider:
    name = profile_dir.name
    try:
        path = profile_dir / ".credentials.json"
        data = refresh_claude(path, read_json(path))
        oauth = data["claudeAiOauth"]
        auth_headers = {
            "Authorization": f"Bearer {oauth['accessToken']}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "claude-code/2",
        }
        usage = request_json(CLAUDE_USAGE_URL, headers=auth_headers)
        email = ""
        try:
            profile = request_json(CLAUDE_PROFILE_URL, headers=auth_headers)
            email = str((profile.get("account") or {}).get("email") or "")
        except Exception:
            pass
        result = Provider("Claude", name, str(oauth.get("subscriptionType", "")).title(), email)
        labels = (("five_hour", "Session"), ("seven_day", "Weekly"), ("seven_day_sonnet", "Weekly Sonnet"))
        for key, label in labels:
            block = usage.get(key)
            if block:
                result.meters.append(Meter(label, float(block.get("utilization", 0)), block.get("resets_at")))
        detail = extra_usage_detail(usage.get("extra_usage") or {})
        if detail:
            result.details.append(detail)
        return result
    except Exception as exc:
        return Provider("Claude", name, error=str(exc))


CURRENCY_SYMBOLS = {"USD": "$", "BRL": "R$", "EUR": "€", "GBP": "£"}


def money(minor: float, currency: str, places: int) -> str:
    """Minor units (`used_credits`, `monthly_limit`) as a readable amount."""
    symbol = CURRENCY_SYMBOLS.get(currency.upper()) or (f"{currency.upper()} " if currency else "")
    return f"{symbol}{minor / (10 ** places):.{places}f}"


def cursor_money(cents: float) -> str:
    """Format Cursor's included-usage cents as dollars."""
    if cents.is_integer() and cents % 100 == 0:
        return f"${cents / 100:.0f}"
    return f"${cents / 100:.2f}"


def cursor_plan_usage(plan: dict[str, Any]) -> tuple[float, float, float]:
    """Cursor's `plan.used`/`limit` saturate at the included allowance, so an
    account with bonus credits sits at a permanent 100%. `breakdown` carries the
    real balance (included + bonus) and `totalPercentUsed` the real share of it.
    Returns (used_cents, total_cents, included_cents); falls back to the plain
    used/limit pair when the payload has no breakdown."""
    breakdown = plan.get("breakdown") or {}
    included = float(breakdown.get("included", plan.get("limit", 0)) or 0)
    total = float(breakdown.get("total", included) or 0)
    percent = plan.get("totalPercentUsed")
    if percent is not None and total > 0:
        used = float(percent) / 100 * total
    else:
        used = float(plan.get("used", 0) or 0)
    return min(used, total), total, included


def parse_iso(value: Any) -> float | None:
    """ISO-8601 → epoch seconds, or None. Sub-microsecond precision (what Go
    writes) is truncated first — `fromisoformat` rejects it."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = re.sub(r"(\.\d{6})\d+", r"", value.strip()).replace("Z", "+00:00")
    try:
        moment = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return moment.timestamp()


def cursor_epoch(value: Any) -> float | None:
    """`billingCycleStart`/`End` as epoch seconds. The dashboard payload uses
    ISO-8601 strings; accept a raw epoch-ms number too, defensively."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) / 1000
    return parse_iso(value)


def cursor_events(token: str, start: float, end: float) -> list[tuple[float, float]]:
    """(epoch seconds, raw cost in cents) for every usage event in the window.

    Undocumented dashboard endpoint. It rejects the request without an `Origin`
    header (403 "Invalid origin for state-changing request") — `Referer` alone
    does not satisfy it."""
    headers = {
        "Cookie": f"WorkosCursorSessionToken={token}",
        "User-Agent": APP,
        "Origin": "https://cursor.com",
    }
    events: list[tuple[float, float]] = []
    page = 1
    while page <= CURSOR_EVENTS_MAX_PAGES:
        payload = request_json(
            CURSOR_EVENTS_URL,
            method="POST",
            headers=headers,
            body={
                "startDate": str(int(start * 1000)),
                "endDate": str(int(end * 1000)),
                "page": page,
                "pageSize": CURSOR_EVENTS_PAGE_SIZE,
            },
        )
        for item in payload.get("usageEventsDisplay") or []:
            try:
                moment = float(item.get("timestamp")) / 1000
                cost = float((item.get("tokenUsage") or {}).get("totalCents") or 0)
            except (TypeError, ValueError):
                continue
            events.append((moment, cost))
        total = int(payload.get("totalUsageEventsCount") or 0)
        if page * CURSOR_EVENTS_PAGE_SIZE >= total:
            break
        page += 1
    return events


def cursor_week_window(cycle_start: float, cycle_end: float, now: float) -> tuple[float, float]:
    """The cycle-aligned week `now` falls in. Aligning to the cycle keeps the
    weekly budget an exact share of the monthly quota; the trailing week is
    short and gets a proportionally smaller budget."""
    index = max(0, int((now - cycle_start) // WEEK_SECONDS))
    start = cycle_start + WEEK_SECONDS * index
    return start, min(start + WEEK_SECONDS, cycle_end)


def cursor_weekly_meter(
    cycle_start: float,
    cycle_end: float,
    now: float,
    plan_total: float,
    events: list[tuple[float, float]],
) -> Meter | None:
    """Pace gauge: this cycle-week's raw spend against its share of the monthly
    limit. Before the plan overflows, the limit is charged in the same raw
    model-cost units the events endpoint reports, so no quota-dollar conversion
    is needed — `used` is simply the window's `tokenUsage.totalCents`. The
    percent is deliberately not clamped — over 100% is the signal that the burn
    rate is above what the cycle can sustain."""
    if cycle_end <= cycle_start or plan_total <= 0:
        return None
    start, end = cursor_week_window(cycle_start, cycle_end, now)
    if end <= start:
        return None
    budget = plan_total * (end - start) / (cycle_end - cycle_start)
    if budget <= 0:
        return None
    used = sum(cost for moment, cost in events if start <= moment < end)
    reset_at = dt.datetime.fromtimestamp(end, dt.timezone.utc).isoformat()
    return Meter("Weekly", used * 100 / budget, reset_at)


def extra_usage_detail(extra: dict[str, Any]) -> str:
    """One line describing the extra-usage credits, or "" when there are none.

    `utilization` is only filled in when the account has a monthly cap — with
    pay-as-you-go credits it comes back null, so the amount spent
    (`used_credits`, in minor units) is the field that always carries meaning.
    Credits already spent still show up after the account turns extra usage off
    (or gets it capped), flagged with `off`.
    """
    used = extra.get("used_credits")
    if used is None:
        return ""
    enabled = bool(extra.get("is_enabled"))
    if not enabled and not used:
        return ""
    places = int(extra.get("decimal_places") or 0)
    currency = str(extra.get("currency") or "")
    text = f"Extra usage: {money(float(used), currency, places)}"
    limit = extra.get("monthly_limit")
    if limit:
        percent = extra.get("utilization")
        if percent is None:
            percent = float(used) / float(limit) * 100
        text += f" / {money(float(limit), currency, places)} ({float(percent):.0f}%)"
    return text if enabled else f"{text} · off"


def rpc_read(proc: subprocess.Popen[str], messages: queue.Queue[dict[str, Any]], wanted: int, timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            message = messages.get(timeout=max(0.1, deadline - time.monotonic()))
        except queue.Empty:
            break
        if message.get("id") == wanted:
            if "error" in message:
                raise RuntimeError(str(message["error"]))
            return message["result"]
    raise RuntimeError("Codex did not respond in time")


def codex_bin() -> str:
    if os.name == "nt":
        # Some npm versions install only the extensionless POSIX shim and
        # codex.ps1 in the global bin directory. Prefer a regular executable
        # from PATH, then the native binary shipped by @openai/codex.
        found = shutil.which("codex.exe")
        if found:
            return found
        npm_dir = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "npm"
        cmd = npm_dir / "codex.cmd"
        if cmd.is_file():
            return str(cmd)
        openai = npm_dir / "node_modules" / "@openai"
        package_roots = [openai / "codex" / "node_modules" / "@openai", openai]
        for root in package_roots:
            candidates = sorted(root.glob("codex-win32-*/vendor/**/bin/codex.exe"), reverse=True)
            if candidates:
                return str(candidates[0])
        return "codex.exe"

    # On WSL the nvm PATH is not loaded in non-interactive shells, and the
    # Windows PATH offers an npm shim from /mnt/c that cannot run there —
    # only accept `which` if it points at a native Linux binary.
    found = shutil.which("codex")
    if found and not found.startswith("/mnt/"):
        return found
    candidates = sorted(Path.home().glob(".nvm/versions/node/*/bin/codex"))
    return str(candidates[-1]) if candidates else (found or "codex")


def codex_argv(*args: str) -> list[str]:
    # On Windows `which` resolves to the npm shim `codex.CMD`, which
    # CreateProcess cannot execute directly — it has to go through cmd.exe.
    binary = codex_bin()
    if os.name == "nt" and binary.lower().endswith((".cmd", ".bat")):
        return ["cmd.exe", "/C", binary, *args]
    return [binary, *args]


def codex_live(home: Path) -> dict[str, Any]:
    binary = codex_bin()
    env = os.environ.copy()
    # codex is a Node script: make sure the node from the same dir is on PATH.
    env["PATH"] = f"{Path(binary).parent}{os.pathsep}{env.get('PATH', '')}"
    env["CODEX_HOME"] = str(home)
    home.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        codex_argv("app-server", "--stdio"),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        bufsize=1,
        start_new_session=True,
        env=env,
    )
    messages: queue.Queue[dict[str, Any]] = queue.Queue()

    def reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            try:
                messages.put(json.loads(line))
            except json.JSONDecodeError:
                continue

    threading.Thread(target=reader, daemon=True).start()
    assert proc.stdin is not None
    try:
        init = {
            "method": "initialize",
            "id": 1,
            "params": {
                "clientInfo": {"name": APP, "title": "AI Usage Monitor", "version": "0.1.0"},
                "capabilities": None,
            },
        }
        proc.stdin.write(json.dumps(init) + "\n")
        proc.stdin.flush()
        try:
            rpc_read(proc, messages, 1, 5)
        except RuntimeError as exc:
            raise RuntimeError(f"{exc} (init phase, exit={proc.poll()})") from None
        proc.stdin.write('{"method":"initialized"}\n')
        proc.stdin.write('{"method":"account/rateLimits/read","id":2}\n')
        proc.stdin.flush()
        try:
            return rpc_read(proc, messages, 2, 15)
        except RuntimeError as exc:
            raise RuntimeError(f"{exc} (rateLimits phase, exit={proc.poll()})") from None
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()


def codex_cached(home: Path) -> dict[str, Any]:
    session_dir = home / "sessions"
    files = list(session_dir.rglob("*.jsonl")) if session_dir.exists() else []
    if not files:
        raise RuntimeError("no local session found")
    latest = max(files, key=lambda path: path.stat().st_mtime)
    found: dict[str, Any] | None = None
    with latest.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                payload = json.loads(line).get("payload", {})
                if payload.get("type") == "token_count" and payload.get("rate_limits"):
                    found = payload["rate_limits"]
            except json.JSONDecodeError:
                continue
    if found is None:
        raise RuntimeError("no limits were found in the local sessions")
    return {"rateLimits": found}


def is_live_codex_home(home: Path) -> bool:
    try:
        return home.resolve() == default_codex_home().resolve()
    except OSError:
        return home == default_codex_home()


def collect_codex(home: Path | None = None, account: str = CODEX_LIVE_ACCOUNT) -> Provider:
    home = home or default_codex_home()
    email = codex_email_from(home)
    try:
        live_error = ""
        try:
            # Live CLI home: let the Codex process refresh `~/.codex/auth.json`.
            # Stored profiles: HTTP + our own refresh, so a stale copy still works
            # without spawning a second app-server (and without touching the CLI).
            data = codex_live(home) if is_live_codex_home(home) else codex_http(home)
        except Exception as exc:
            live_error = str(exc) or type(exc).__name__
            try:
                log_path = Path(tempfile.gettempdir()) / "ai-usage-codex.log"
                with log_path.open("a", encoding="utf-8") as log:
                    log.write(f"{dt.datetime.now():%H:%M:%S} codex collect failed: {live_error}\n")
            except OSError:
                pass
            try:
                data = codex_cached(home)
            except Exception:
                return Provider("Codex", account, email=email, error=codex_error_message(live_error))
        raw = data.get("rateLimits") or {}
        plan = raw.get("planType", raw.get("plan_type", ""))
        result = Provider("Codex", account, str(plan).replace("_", " ").title(), email)
        if live_error:
            result.details.append(f"⚠ local cache · {codex_error_message(live_error)}")
        for key in ("primary", "secondary"):
            block = raw.get(key)
            if not block:
                continue
            minutes = block.get("windowDurationMins", block.get("window_minutes"))
            label = "Session" if minutes == 300 else "Weekly" if minutes == 10_080 else f"{minutes} min"
            percent = block.get("usedPercent", block.get("used_percent"))
            reset = block.get("resetsAt", block.get("resets_at"))
            if isinstance(reset, (int, float)):
                reset = dt.datetime.fromtimestamp(reset, dt.timezone.utc).isoformat()
            result.meters.append(Meter(label, float(percent), reset))
        credits = raw.get("credits") or {}
        if credits.get("hasCredits", credits.get("has_credits")):
            result.details.append(f"Credits: {credits.get('balance', '?')}")
        return result
    except Exception as exc:
        return Provider("Codex", account, email=email, error=codex_error_message(str(exc)))


def codex_error_message(live_error: str) -> str:
    text = live_error.lower()
    if any(part in text for part in ("authentication required", "unauthorized", "invalid_grant", "401", "403")):
        return "session expired — log into this account in the Codex CLI, then add it again"
    return live_error


def live_codex_present() -> bool:
    live = default_codex_home()
    return (live / "auth.json").is_file() or (live / "sessions").exists()


def codex_collect_jobs() -> list[tuple[Path, str]]:
    """Homes to query: stored profiles plus the live CLI when it is a new account.

    A registered profile whose email matches the live CLI is collected from
    the live home (and labeled with the profile name) so token refresh hits
    the CLI's `auth.json`, not a copy.
    """
    sync_live_codex_profiles()
    live = default_codex_home()
    live_email = codex_email_from(live)
    jobs: list[tuple[Path, str]] = []
    live_used = False
    for path in codex_profile_dirs():
        if live_email and emails_match(codex_email_from(path), live_email):
            if not live_used:
                jobs.append((live, path.name))
                live_used = True
        else:
            jobs.append((path, path.name))
    if not live_used and (not jobs or live_codex_present()):
        jobs.append((live, CODEX_LIVE_ACCOUNT))
    return jobs


def next_month(epoch_ms: int) -> str:
    value = dt.datetime.fromtimestamp(epoch_ms / 1000, dt.timezone.utc)
    year, month = value.year, value.month + 1
    if month == 13:
        year, month = year + 1, 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day).isoformat()


def collect_cursor() -> Provider:
    if not CURSOR_CONFIG.exists():
        return Provider("Cursor", "Business", "Team", error="set it up with: ai-usage cursor-cookie or cursor-admin")
    try:
        config = read_json(CURSOR_CONFIG)
        if config["method"] == "dashboard_cookie":
            token = config["session_cookie"]
            cookie_headers = {"Cookie": f"WorkosCursorSessionToken={token}", "User-Agent": APP}
            data = request_json("https://cursor.com/api/usage-summary", headers=cookie_headers)
            email = ""
            try:
                email = str(request_json("https://cursor.com/api/auth/me", headers=cookie_headers).get("email") or "")
            except Exception:
                pass
            result = Provider("Cursor", "Business", str(data.get("membershipType", "Team")).title(), email)
            individual = data.get("individualUsage") or {}
            # Team/enterprise seats report a plain `overall` (used/limit in
            # cents) instead of the consumer `plan` block.
            plan = individual.get("plan") or individual.get("overall") or {}
            used, total, included = cursor_plan_usage(plan)
            percent = used * 100 / total if total else None

            result.meters.append(
                Meter(
                    "Usage",
                    percent,
                    data.get("billingCycleEnd"),
                )
            )
            # Pace gauge over the cycle-aligned week. Best effort: the events
            # endpoint is undocumented, so a failure just drops the meter and
            # leaves the monthly bar alone.
            try:
                cycle_start = cursor_epoch(data.get("billingCycleStart"))
                cycle_end = cursor_epoch(data.get("billingCycleEnd"))
                if cycle_start is not None and cycle_end is not None:
                    week = cursor_weekly_meter(
                        cycle_start,
                        cycle_end,
                        time.time(),
                        total,
                        cursor_events(token, cycle_start, cycle_end),
                    )
                    if week is not None:
                        result.meters.append(week)
            except Exception:
                pass
            if used - included > 0:
                result.details.append(f"Extra usage: {cursor_money(used - included)}")
            auto_percent = plan.get("autoPercentUsed")
            if auto_percent:
                result.meters.append(Meter("Auto usage", float(auto_percent), data.get("billingCycleEnd")))
            demand = (data.get("individualUsage") or {}).get("onDemand") or {}
            if demand.get("enabled"):
                result.details.append(f"On demand: ${float(demand.get('used', 0)) / 100:.2f}")
            return result

        key = config["admin_key"]
        auth = base64.b64encode(f"{key}:".encode()).decode()
        data = request_json(
            "https://api.cursor.com/teams/spend",
            method="POST",
            headers={"Authorization": f"Basic {auth}"},
            body={"searchTerm": config.get("email", ""), "page": 1, "pageSize": 10},
        )
        members = data.get("teamMemberSpend") or []
        email = config.get("email", "")
        member = next((item for item in members if item.get("email", "").lower() == email.lower()), members[0] if members else {})
        if not member:
            raise RuntimeError("user not found in the team response")
        reset = next_month(int(data["subscriptionCycleStart"])) if data.get("subscriptionCycleStart") else None
        result = Provider("Cursor", "Business", "Team", email)
        for key_name, label in (("totalPercentUsed", "Total usage"), ("autoPercentUsed", "Auto")):
            if member.get(key_name) is not None:
                result.meters.append(Meter(label, float(member[key_name]), reset))
        spent = float(member.get("spendCents", 0)) / 100
        limit = member.get("monthlyLimitDollars") or member.get("hardLimitOverrideDollars")
        result.details.append(f"Spend: ${spent:.2f}" + (f" / ${float(limit):.2f}" if limit else ""))
        return result
    except Exception as exc:
        return Provider("Cursor", "Business", error=str(exc))


def grok_home() -> Path:
    override = os.environ.get("GROK_HOME")
    return Path(override) if override else Path.home() / ".grok"


def grok_auth_path() -> Path:
    return grok_home() / "auth.json"


def grok_session(data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The most recently expiring Grok CLI session in auth.json."""
    best: tuple[str, dict[str, Any], float] | None = None
    for key, account in data.items():
        if not isinstance(account, dict) or not account.get("key"):
            continue
        expires = grok_expires_epoch(account) or 0.0
        if best is None or expires >= best[2]:
            best = (key, account, expires)
    if best is None:
        raise RuntimeError("no local session found")
    return best[0], best[1]


def grok_expires_epoch(account: dict[str, Any]) -> float | None:
    text = account.get("expires_at")
    if not text:
        return None
    try:
        return dt.datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def grok_numeric(value: Any) -> float:
    if isinstance(value, dict):
        value = value.get("val")
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def refresh_grok(path: Path, data: dict[str, Any], session_key: str, *, force: bool = False) -> dict[str, Any]:
    """Renew the Grok CLI access token when it is close to expiry, writing it back.

    The file belongs to the Grok CLI; persisting the rotated pair is required
    because OIDC refresh tokens are single-use — keeping the old one would
    lock the CLI out of the next refresh.
    """
    account = data[session_key]
    expires = grok_expires_epoch(account)
    if not force and expires is not None and expires > time.time() + GROK_REFRESH_BUFFER:
        return data
    refresh_token = account.get("refresh_token")
    client_id = account.get("oidc_client_id")
    if not refresh_token or not client_id:
        if expires is not None and expires <= time.time():
            raise RuntimeError("Grok session expired; run grok login")
        return data
    response = request_form(
        GROK_TOKEN_URL,
        {
            "grant_type": "refresh_token",
            "refresh_token": str(refresh_token),
            "client_id": str(client_id),
        },
        headers={"User-Agent": APP},
    )
    access = response.get("access_token")
    if not access:
        raise RuntimeError("Grok token refresh returned no access_token")
    account["key"] = access
    if response.get("refresh_token"):
        account["refresh_token"] = response["refresh_token"]
    expires_in = int(response.get("expires_in") or 28_800)
    account["expires_at"] = (
        dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=expires_in)
    ).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    data[session_key] = account
    write_private_json(path, data)
    return data


def grok_from_billing(config: dict[str, Any], email: str, plan: str) -> Provider:
    result = Provider("Grok", "SuperGrok", plan, email)
    period = config.get("currentPeriod") or {}
    period_type = str(period.get("type") or "")
    if "WEEKLY" in period_type.upper():
        label = "Weekly"
    elif "MONTHLY" in period_type.upper():
        label = "Monthly"
    else:
        label = "Credits"

    percent = config.get("creditUsagePercent")
    if percent is None:
        for item in config.get("productUsage") or []:
            if str(item.get("product") or "") == "GrokBuild" and item.get("usagePercent") is not None:
                percent = item["usagePercent"]
                break
    if percent is None:
        cap = grok_numeric(config.get("onDemandCap"))
        used = grok_numeric(config.get("onDemandUsed"))
        if cap:
            percent = used / cap * 100
        elif period:
            percent = 0.0

    reset = period.get("end") or config.get("billingPeriodEnd")
    if percent is not None:
        result.meters.append(Meter(label, float(percent), reset))

    on_used = grok_numeric(config.get("onDemandUsed"))
    on_cap = grok_numeric(config.get("onDemandCap"))
    if on_used:
        result.details.append(f"On demand: {on_used:g}" + (f" / {on_cap:g}" if on_cap else ""))
    prepaid = grok_numeric(config.get("prepaidBalance"))
    if prepaid:
        result.details.append(f"Prepaid: {prepaid:g}")
    return result


def collect_grok_spend() -> Provider | None:
    """Mirror ~/scripts/grok-spend's completed turns since API-key use."""
    since = dt.datetime.fromisoformat(os.environ.get(
        "GROK_API_KEY_SINCE", "2026-09-22T13:58:03Z").replace("Z", "+00:00")).timestamp()
    roots = [grok_home() / "sessions", *(home / ".grok" / "sessions" for home in machine_homes())]
    seen = set()
    total = daily = count = 0
    today = dt.datetime.now(dt.timezone.utc).date().isoformat()
    for root in roots:
        try:
            canonical = root.resolve()
            if canonical in seen or not root.is_dir():
                continue
            seen.add(canonical)
            for path in root.rglob("updates.jsonl"):
                try:
                    if path.stat().st_mtime < since:
                        continue
                except OSError:
                    continue
                created = None
                try:
                    stamp = read_json(path.parent / "summary.json").get("created_at")
                    if stamp:
                        created = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
                except (OSError, ValueError, TypeError):
                    pass
                try:
                    with path.open(encoding="utf-8") as stream:
                        for line in stream:
                            if "turn_completed" not in line:
                                continue
                            try:
                                event = json.loads(line)
                                update = (event.get("params") or {}).get("update") or {}
                                if update.get("sessionUpdate") != "turn_completed":
                                    continue
                                stamp = event.get("timestamp")
                                if stamp is None:
                                    stamp = created
                                if stamp is None or stamp < since:
                                    continue
                                ticks = int((update.get("usage") or {}).get("costUsdTicks") or 0)
                                if ticks < 0:
                                    continue
                                day = dt.datetime.fromtimestamp(stamp, dt.timezone.utc).date().isoformat()
                                total += ticks
                                count += 1
                                if day == today:
                                    daily += ticks
                            except (ValueError, TypeError, OverflowError):
                                continue
                except OSError:
                    continue
        except OSError:
            continue
    if not count:
        return None
    return Provider("Grok", "API usage", plan="API - local CLI", meters=[
        Meter("Total", used=f"${total / 10_000_000_000:.2f}"),
        Meter("Today (UTC)", used=f"${daily / 10_000_000_000:.2f}"),
    ])


def collect_grok() -> Provider:
    spend = collect_grok_spend()
    if spend is not None:
        return spend
    path = grok_auth_path()
    if not path.exists():
        return Provider("Grok", "SuperGrok", error="no local session found")
    try:
        data = read_json(path)
        session_key, _ = grok_session(data)
        data = refresh_grok(path, data, session_key)
        account = data[session_key]
        token = str(account["key"])
        email = str(account.get("email") or "")
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "x-xai-token-auth": "xai-grok-cli",
            "User-Agent": APP,
        }
        try:
            billing = request_json(GROK_BILLING_URL, headers=headers)
        except RuntimeError as exc:
            if "HTTP 401" not in str(exc):
                raise
            data = refresh_grok(path, data, session_key, force=True)
            headers["Authorization"] = f"Bearer {data[session_key]['key']}"
            billing = request_json(GROK_BILLING_URL, headers=headers)
        plan = "SuperGrok"
        try:
            settings = request_json(GROK_SETTINGS_URL, headers=headers)
            plan = str(settings.get("subscription_tier_display") or plan)
        except Exception:
            pass
        return grok_from_billing(billing.get("config") or billing, email, plan)
    except Exception as exc:
        return Provider("Grok", "SuperGrok", error=str(exc))


def antigravity_keyring_read() -> str | None:
    """Read the Antigravity CLI (`agy`) OAuth credential from the OS keyring
    (service `gemini`, user `antigravity`)."""
    if sys.platform == "win32":
        import ctypes
        import ctypes.wintypes as w

        class CREDENTIALW(ctypes.Structure):
            _fields_ = [
                ("Flags", w.DWORD),
                ("Type", w.DWORD),
                ("TargetName", w.LPWSTR),
                ("Comment", w.LPWSTR),
                ("LastWritten", w.FILETIME),
                ("CredentialBlobSize", w.DWORD),
                ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                ("Persist", w.DWORD),
                ("AttributeCount", w.DWORD),
                ("Attributes", ctypes.c_void_p),
                ("TargetAlias", w.LPWSTR),
                ("UserName", w.LPWSTR),
            ]

        advapi32 = ctypes.windll.advapi32
        advapi32.CredReadW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.POINTER(ctypes.POINTER(CREDENTIALW))]
        advapi32.CredReadW.restype = w.BOOL
        advapi32.CredFree.argtypes = [ctypes.c_void_p]
        pcred = ctypes.POINTER(CREDENTIALW)()
        if not advapi32.CredReadW("gemini:antigravity", 1, 0, ctypes.byref(pcred)) or not pcred:
            return None
        try:
            size = pcred.contents.CredentialBlobSize
            raw = bytes(pcred.contents.CredentialBlob[:size]) if size else b""
        finally:
            advapi32.CredFree(pcred)
        if not raw:
            return None
        for encoding in ("utf-8", "utf-16-le"):
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                continue
        return None

    if sys.platform == "darwin":
        cmd = ["security", "find-generic-password", "-s", "gemini", "-a", "antigravity", "-w"]
    else:
        cmd = ["secret-tool", "lookup", "service", "gemini", "username", "antigravity"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    text = proc.stdout.strip()
    return text or None


def antigravity_parse_session(raw: str) -> tuple[str, str | None, float | None, str]:
    text = raw.strip()
    if text.startswith("go-keyring-base64:"):
        text = base64.b64decode(text[len("go-keyring-base64:") :].strip()).decode("utf-8")
    data = json.loads(text)
    if not isinstance(data, dict):
        raise RuntimeError("Antigravity keyring entry is not a JSON object")
    token_obj = data.get("token") if isinstance(data.get("token"), dict) else data
    access_token = str(token_obj.get("access_token") or "")
    if not access_token:
        raise RuntimeError("Antigravity session has no access token")
    refresh_token = str(token_obj.get("refresh_token") or "") or None
    expiry: float | None = None
    expiry_raw = token_obj.get("expiry")
    if isinstance(expiry_raw, str) and expiry_raw:
        try:
            expiry = dt.datetime.fromisoformat(expiry_raw.replace("Z", "+00:00")).timestamp()
        except ValueError:
            expiry = None
    email = str(data.get("id_token_email") or data.get("email") or "")
    return access_token, refresh_token, expiry, email


def antigravity_merge_cache(
    access_token: str, refresh_token: str | None, expiry: float | None, email: str
) -> tuple[str, str | None, float | None, str]:
    try:
        cached = read_json(ANTIGRAVITY_CACHE)
    except Exception:
        return access_token, refresh_token, expiry, email
    cached_email = str(cached.get("email") or "")
    if email and cached_email and email.lower() != cached_email.lower():
        return access_token, refresh_token, expiry, email
    cached_token = str(cached.get("access_token") or "")
    cached_expiry_raw = str(cached.get("expiry") or "")
    if not cached_token or not cached_expiry_raw:
        return access_token, refresh_token, expiry, email
    try:
        cached_expiry = dt.datetime.fromisoformat(cached_expiry_raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return access_token, refresh_token, expiry, email
    if expiry is not None and expiry >= cached_expiry:
        return access_token, refresh_token, expiry, email
    return cached_token, refresh_token, cached_expiry, email or cached_email


def antigravity_config_str(env_key: str, json_key: str) -> str | None:
    env_val = os.environ.get(env_key, "").strip()
    if env_val:
        return env_val
    try:
        val = str(read_json(CONFIG_FILE).get(json_key) or "").strip()
        return val or None
    except Exception:
        return None


def antigravity_find_agy() -> str | None:
    found = shutil.which("agy")
    if found:
        return found
    home = Path.home()
    candidates: list[Path] = []
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidates.append(Path(local_app) / "agy" / "bin" / "agy.exe")
        candidates.extend([
            home / "AppData" / "Local" / "agy" / "bin" / "agy.exe",
            home / ".local" / "bin" / "agy.exe",
            home / "AppData" / "Local" / "Programs" / "antigravity" / "agy.exe",
        ])
    else:
        candidates.extend([
            home / ".agy" / "bin" / "agy",
            home / ".local" / "bin" / "agy",
            home / "bin" / "agy",
            Path("/opt/homebrew/bin/agy"),
            Path("/usr/local/bin/agy"),
        ])
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def antigravity_refresh_session(
    access_token: str, refresh_token: str | None, email: str
) -> tuple[str, str | None, float | None, str]:
    """Refresh directly via OAuth when client_secret is configured, otherwise
    delegate to `agy` in the background (`agy models`, then `agy acp --stdio`)."""
    client_secret = antigravity_config_str("ANTIGRAVITY_CLIENT_SECRET", "antigravity_client_secret")
    if client_secret and refresh_token:
        try:
            client_id = antigravity_config_str("ANTIGRAVITY_CLIENT_ID", "antigravity_client_id") or ANTIGRAVITY_DEFAULT_CLIENT_ID
            body = request_form(
                ANTIGRAVITY_TOKEN_URL,
                {
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            )
            new_token = str(body.get("access_token") or "")
            if new_token:
                expires_in = int(body.get("expires_in") or 3600)
                new_expiry = time.time() + expires_in
                expiry_iso = dt.datetime.fromtimestamp(new_expiry, tz=dt.timezone.utc).isoformat()
                try:
                    write_private_json(ANTIGRAVITY_CACHE, {"access_token": new_token, "expiry": expiry_iso, "email": email})
                except Exception:
                    pass
                return new_token, refresh_token, new_expiry, email
        except Exception:
            pass

    binary = antigravity_find_agy()
    if not binary:
        raise RuntimeError("Antigravity session expired; run `agy` to sign in again")
    kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "timeout": 20,
        "check": False,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    subprocess.run([binary, "models"], stdin=subprocess.DEVNULL, **kwargs)
    raw = antigravity_keyring_read()
    if raw:
        tok, rtok, exp, mail = antigravity_parse_session(raw)
        if tok != access_token or (exp is not None and exp > time.time() + ANTIGRAVITY_REFRESH_BUFFER):
            return tok, rtok, exp, mail

    init_msg = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}}) + "\n"
    subprocess.run([binary, "acp", "--stdio"], input=init_msg.encode("utf-8"), **kwargs)
    raw = antigravity_keyring_read()
    if not raw:
        raise RuntimeError("Antigravity session missing after refresh")
    tok, rtok, exp, mail = antigravity_parse_session(raw)
    if tok == access_token and exp is not None and exp <= time.time() + ANTIGRAVITY_REFRESH_BUFFER:
        raise RuntimeError("Antigravity session expired; run `agy` to sign in again")
    return tok, rtok, exp, mail


def antigravity_fraction_to_used(remaining: float) -> float:
    return round(min(1.0, max(0.0, 1.0 - remaining)) * 100.0, 1)


def antigravity_window_sort_key(bucket: dict[str, Any]) -> int:
    window = str(bucket.get("window") or "").lower()
    bucket_id = str(bucket.get("bucketId") or bucket.get("id") or "").lower()
    if "5h" in window or "session" in window or "5h" in bucket_id:
        return 0
    if "week" in window or "7d" in window or "week" in bucket_id:
        return 1
    return 2


def antigravity_gemini_window_label(bucket: dict[str, Any]) -> str | None:
    key = antigravity_window_sort_key(bucket)
    if key == 0:
        return "Session"
    if key == 1:
        return "Weekly"
    return None


def antigravity_gemini_meters(models_payload: dict[str, Any]) -> list[Meter]:
    models = models_payload.get("models")
    if not isinstance(models, dict):
        return []
    min_session: tuple[float, str | None] | None = None
    min_weekly: tuple[float, str | None] | None = None
    for model_id, entry in models.items():
        if not isinstance(entry, dict) or not str(model_id).lower().startswith("gemini"):
            continue
        info = entry.get("quotaInfo")
        if isinstance(info, dict):
            rem = float(info.get("remainingFraction", 0.0))
            reset = str(info.get("resetTime") or "") or None
            if min_session is None or rem < min_session[0]:
                min_session = (rem, reset)
        weekly = entry.get("weeklyQuotaInfo")
        if isinstance(weekly, dict):
            rem = float(weekly.get("remainingFraction", 0.0))
            reset = str(weekly.get("resetTime") or "") or None
            if min_weekly is None or rem < min_weekly[0]:
                min_weekly = (rem, reset)

    out: list[Meter] = []
    if min_session is not None:
        used = antigravity_fraction_to_used(min_session[0])
        out.append(Meter("Session", used, min_session[1] if used > 0 else None))
    if min_weekly is not None:
        used = antigravity_fraction_to_used(min_weekly[0])
        out.append(Meter("Weekly", used, min_weekly[1] if used > 0 else None))
    return out


def antigravity_email_from_lca(lca: dict[str, Any]) -> str:
    uri = lca.get("manageSubscriptionUri") or (lca.get("currentTier") or {}).get("upgradeSubscriptionUri")
    if not isinstance(uri, str) or "?" not in uri:
        return ""
    params = urllib.parse.parse_qs(urllib.parse.urlparse(uri).query)
    for key, values in params.items():
        if key.lower() == "email" and values and values[0]:
            return values[0]
    return ""


def antigravity_show_third_party() -> bool:
    """Whether to also show Antigravity's shared Claude/GPT quota buckets."""
    try:
        data = read_json(CONFIG_FILE)
        return bool(data.get("antigravity_show_third_party", False))
    except Exception:
        return False


def collect_antigravity() -> Provider:
    raw = antigravity_keyring_read()
    if not raw:
        return Provider("Antigravity", "Google", error="no local session found")
    try:
        access_token, refresh_token, expiry, email = antigravity_merge_cache(*antigravity_parse_session(raw))
        if expiry is not None and expiry <= time.time() + ANTIGRAVITY_REFRESH_BUFFER:
            try:
                access_token, refresh_token, expiry, email = antigravity_refresh_session(access_token, refresh_token, email)
            except Exception:
                pass
        headers = {
            "Authorization": f"Bearer {access_token}",
            "User-Agent": ANTIGRAVITY_USER_AGENT,
        }
        lca_body = {"metadata": {"ideType": "ANTIGRAVITY"}}
        try:
            lca = request_json(ANTIGRAVITY_LOAD_CODE_ASSIST_URL, method="POST", headers=headers, body=lca_body)
        except RuntimeError as exc:
            if "HTTP 401" not in str(exc):
                raise
            access_token, refresh_token, _, email = antigravity_refresh_session(access_token, refresh_token, email)
            headers["Authorization"] = f"Bearer {access_token}"
            lca = request_json(ANTIGRAVITY_LOAD_CODE_ASSIST_URL, method="POST", headers=headers, body=lca_body)

        project = str(lca.get("cloudaicompanionProject") or ANTIGRAVITY_DEFAULT_PROJECT)
        paid_tier = lca.get("paidTier") if isinstance(lca.get("paidTier"), dict) else {}
        current_tier = lca.get("currentTier") if isinstance(lca.get("currentTier"), dict) else {}
        plan = str(paid_tier.get("name") or current_tier.get("name") or "Antigravity")
        if not email:
            email = antigravity_email_from_lca(lca)

        show_third_party = antigravity_show_third_party()
        project_body = {"project": project}
        summary: dict[str, Any] | None = None
        try:
            summary = request_json(ANTIGRAVITY_QUOTA_SUMMARY_URL, method="POST", headers=headers, body=project_body)
        except Exception:
            pass

        result = Provider("Antigravity", "Google", plan, email)
        third_party_meters: list[Meter] = []
        if summary is not None:
            groups = summary.get("groups")
            if groups is None and isinstance(summary.get("response"), dict):
                groups = summary["response"].get("groups")
            for group in groups or []:
                if not isinstance(group, dict):
                    continue
                group_name = str(group.get("displayName") or "")
                group_lower = group_name.lower()
                buckets = [b for b in (group.get("buckets") or []) if isinstance(b, dict)]
                buckets.sort(key=antigravity_window_sort_key)
                for bucket in buckets:
                    bucket_id = str(bucket.get("bucketId") or bucket.get("id") or "").lower()
                    is_gemini = "gemini" in group_lower or bucket_id.startswith("gemini")
                    is_third_party = "claude" in group_lower or "gpt" in group_lower or bucket_id.startswith("3p")
                    if not is_gemini and not (show_third_party and is_third_party):
                        continue
                    label = antigravity_gemini_window_label(bucket)
                    if not label:
                        continue
                    used = antigravity_fraction_to_used(float(bucket.get("remainingFraction", 0.0)))
                    reset = (str(bucket.get("resetTime") or "") or None) if used > 0 else None
                    if is_gemini:
                        result.meters.append(Meter(label, used, reset))
                    else:
                        tp_label = "Claude/GPT 5h" if label == "Session" else "Claude/GPT Weekly"
                        third_party_meters.append(Meter(tp_label, used, reset))

        if not result.meters:
            models: dict[str, Any] | None = None
            try:
                models = request_json(ANTIGRAVITY_AVAILABLE_MODELS_URL, method="POST", headers=headers, body=project_body)
            except Exception:
                pass
            if summary is None and models is None:
                raise RuntimeError("Antigravity quota endpoints returned no data")
            if models is not None:
                result.meters.extend(antigravity_gemini_meters(models))
        result.meters.extend(third_party_meters)
        return result
    except Exception as exc:
        return Provider("Antigravity", "Google", error=str(exc))


def session_active(provider: Provider) -> bool:
    """Whether the account has a live 5h session window — i.e. it burned quota
    recently enough that the window has not rolled over yet."""
    meter = next((item for item in provider.meters if item.label == "Session"), None)
    if meter is None or not meter.percent:
        return False
    if not meter.reset_at:
        return True
    try:
        moment = dt.datetime.fromisoformat(meter.reset_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    return moment > dt.datetime.now(dt.timezone.utc)


def wsl_homes() -> list[Path]:
    """Home directories inside WSL, seen from Windows.

    Only *running* distros are listed: reaching into `\\\\wsl.localhost\\<name>`
    of a stopped one would boot its VM on every refresh. `wsl.exe --list` reads
    the registry, boots nothing, and answers in ~200 ms.
    """
    try:
        proc = subprocess.run(
            ["wsl.exe", "--list", "--running", "--quiet"],
            capture_output=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return []
    # wsl.exe writes UTF-16LE.
    names = [line.strip() for line in proc.stdout.decode("utf-16-le", "ignore").splitlines()]
    homes: list[Path] = []
    for name in filter(None, names):
        root = Path(f"\\\\wsl.localhost\\{name}")
        homes.append(root / "root")
        try:
            homes.extend(sorted((root / "home").iterdir()))
        except OSError:
            pass
    return homes


def windows_homes() -> list[Path]:
    """The Windows user profiles, seen from WSL through /mnt."""
    if not Path("/mnt").is_dir():
        return []
    try:
        return sorted(Path("/mnt").glob("*/Users/*"))
    except OSError:
        return []


def other_side_homes() -> list[Path]:
    """Home directories of the *other* environment on this machine.

    Windows and WSL run separate CLIs against the same accounts; macOS has no
    second side, so there the local home is the whole story.
    """
    if os.name == "nt":
        return wsl_homes()
    if sys.platform.startswith("linux"):
        return windows_homes()
    return []


def machine_homes() -> list[Path]:
    """Every home directory a CLI on this machine may write to."""
    return list(dict.fromkeys([Path.home(), *other_side_homes()]))


def other_side_claude_configs() -> list[tuple[Path, Path]]:
    """The Claude CLI configs living in the other environment."""
    paths: list[tuple[Path, Path]] = []
    for home in other_side_homes():
        paths.append(default_claude_source(home))
        paths.extend(custom_dir_claude_configs(home))
    return paths


def default_claude_source(home: Path) -> tuple[Path, Path]:
    """The default layout: `.claude.json` next to the `~/.claude` dir."""
    return (home / ".claude.json", home / ".claude" / "history.jsonl")


def custom_dir_claude_configs(base: Path) -> list[tuple[Path, Path]]:
    """(config, history) inside each `.claude*` dir under `base`.

    A CLI running with a custom `CLAUDE_CONFIG_DIR` keeps both files *inside*
    that dir (the default layout keeps them next to `~/.claude` / in it) — the
    `~/.claude*` naming is the discoverable convention for those setups.
    """
    try:
        return sorted(
            (p / ".claude.json", p / "history.jsonl") for p in base.glob(".claude*") if p.is_dir()
        )
    except OSError:
        return []


def claude_config_sources() -> list[tuple[Path, Path]]:
    """Every (`.claude.json`, `history.jsonl`) pair the Claude Code CLI may have
    written on this machine, on both sides of WSL — the answer has to be the
    same from Windows or Linux; macOS has no second side. The config carries
    the account, the history carries liveness (see `claude_active_emails`)."""
    sources = []
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    if override:
        sources.append((Path(override) / ".claude.json", Path(override) / "history.jsonl"))
    sources.append(default_claude_source(Path.home()))
    sources.extend(custom_dir_claude_configs(Path.home()))
    sources.extend(other_side_claude_configs())
    return list(dict.fromkeys(sources))


def claude_active_emails() -> set[str]:
    """Accounts the CLI is logged into right now, lowercased.

    Each environment's freshness is the newest of its `.claude.json` (rewritten
    on session events) and its `history.jsonl` (appended on every prompt) — the
    config alone goes untouched during a long-running session, which would make
    an actively working account look idle. The freshest environment names the
    session in use; anything within `CLAUDE_CONFIG_TIE_SECONDS` of it counts
    too: with a CLI working on each side, both accounts really are burning
    quota, and without the tolerance the badge would bounce between them.
    An environment untouched for longer than a session window says nothing
    about what is running now — it is dropped, and the caller falls back to
    the meters.
    """
    stale = time.time() - CLAUDE_SESSION_SECONDS
    found: list[tuple[float, str]] = []
    for config, history in claude_config_sources():
        try:
            stamp = config.stat().st_mtime
        except OSError:
            continue
        try:
            stamp = max(stamp, history.stat().st_mtime)
        except OSError:
            pass
        if stamp < stale:
            continue
        try:
            email = str((read_json(config).get("oauthAccount") or {}).get("emailAddress") or "")
        except Exception:
            continue
        if email:
            found.append((stamp, email.lower()))
    if not found:
        return set()
    newest = max(stamp for stamp, _ in found)
    return {email for stamp, email in found if stamp >= newest - CLAUDE_CONFIG_TIE_SECONDS}


def external_active_claude_emails() -> set[str]:
    """An optional active-account hint supplied by an external tool.

    The app does not require or create this file. Standard Claude Code setups
    keep using `claude_active_emails`.
    """
    try:
        hint = read_json(CLAUDE_ACTIVE_ACCOUNT_FILE)
        updated_at = int(hint.get("updated_at") or 0)
        email = str(hint.get("email") or "").strip().lower()
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return set()
    if not email or updated_at <= 0 or time.time() - updated_at > CLAUDE_SESSION_SECONDS:
        return set()
    return {email}


def mark_standby(results: list[Provider]) -> None:
    """Flag the Claude accounts that are not the one in use.

    An optional external activity hint takes precedence when present. This lets
    launchers or routers report the upstream account without making them a
    dependency of the app. Without a fresh hint, use the most recently touched
    `.claude.json` across environments.
    When no `.claude.json` names a known account (usage driven from claude.ai or
    the desktop app), fall back to the session window: an account whose 5h
    window already rolled over cannot be the one burning quota. If nothing
    distinguishes the accounts, nothing is flagged.
    """
    claude = [item for item in results if item.name == "Claude" and item.error is None]
    if len(claude) < 2:
        return
    active_emails = external_active_claude_emails() or claude_active_emails()
    in_use = {item.account for item in claude if item.email.lower() in active_emails}
    if not in_use:
        in_use = {item.account for item in claude if session_active(item)}
    if not in_use or len(in_use) == len(claude):
        return
    for item in claude:
        item.standby = item.account not in in_use


def codex_homes() -> list[Path]:
    """Every Codex CLI home on this machine that holds a login, both sides of WSL."""
    homes = [default_codex_home(), *(home / ".codex" for home in machine_homes())]
    return [home for home in dict.fromkeys(homes) if (home / "auth.json").is_file()]


def codex_home_activity(home: Path) -> float:
    """When this CLI home was last used, as an epoch.

    `history.jsonl` is appended on every prompt, so it tracks real use; a token
    refresh rewrites `auth.json` on its own, which is why that file only stands
    in for a home that has no history yet (a fresh login).
    """
    for name in ("history.jsonl", "auth.json"):
        try:
            return (home / name).stat().st_mtime
        except OSError:
            continue
    return 0.0


def codex_active_home() -> Path:
    """The Codex CLI home in use — the most recently used one."""
    homes = codex_homes()
    return max(homes, key=codex_home_activity) if homes else default_codex_home()


def codex_local_proxy_home(home: Path) -> Path | None:
    """The local proxy this Codex home routes through, or None.

    A `model_provider` pointing at a loopback `base_url` means the CLI does not
    talk to ChatGPT with its own `auth.json` — a router in front of it picks the
    account, so `auth.json` says nothing about which quota is burning.
    """
    try:
        text = (home / "config.toml").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    provider = re.search(r'^\s*model_provider\s*=\s*"([^"]+)"', text, re.M)
    if not provider or provider.group(1) == "openai":
        return None
    block = re.search(
        rf'^\s*\[model_providers\.{re.escape(provider.group(1))}\]([^\[]*)', text, re.M
    )
    if not block:
        return None
    url = re.search(r'^\s*base_url\s*=\s*"([^"]+)"', block.group(1), re.M)
    if not url or not any(host in url.group(1) for host in LOOPBACK_HOSTS):
        return None
    return home.parent


def cliproxy_auth_dir(home: Path) -> Path:
    """CLIProxyAPI's credential directory for this home (`auth-dir` in its config)."""
    default = home / CLIPROXY_DIR_NAME
    try:
        text = (default / "config.yaml").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return default
    match = re.search(r'^\s*auth-dir:\s*"?([^"\n#]+)"?', text, re.M)
    if not match:
        return default
    value = match.group(1).strip()
    if value.startswith("~"):
        return home / value.lstrip("~/\\") if value not in ("~", "~/") else home
    return Path(value)


def cliproxy_cooling_auth(path: Path, now: float) -> str:
    """The credential a `.cds` cooldown sidecar parks, or "".

    The proxy writes one of these next to the credential when a provider turns
    it away (`save-cooldown-status`), and keeps it after recovery — a record
    only means the account is out while its retry time is still ahead.
    """
    try:
        data = read_json(path)
    except (OSError, ValueError):
        return ""
    for record in data.get("records") or []:
        if not isinstance(record, dict):
            continue
        retry = record.get("next_retry_after") or (record.get("quota") or {}).get("next_recover_at")
        moment = parse_iso(retry)
        if moment is not None and moment > now:
            return str(data.get("auth_id") or path.name)
    return ""


def cliproxy_codex_emails(home: Path) -> list[str]:
    """The proxy's Codex accounts in the order it would spend them, lowercased.

    Each credential is one JSON file in the proxy's auth dir. Under the
    `fill-first` strategy the enabled entry with the highest `priority` goes
    first (ties to the most recently refreshed one), and `quota-exceeded`
    failover moves to the next one as each is spent — so the head of this list
    is the account paying for the traffic right now.
    """
    directory = cliproxy_auth_dir(home)
    try:
        files = sorted(directory.iterdir())
    except OSError:
        return []
    now = time.time()
    cooling = {
        auth
        for path in files
        if path.suffix == ".cds" and (auth := cliproxy_cooling_auth(path, now))
    }
    candidates: list[tuple[float, str, str]] = []
    for path in files:
        if path.suffix != ".json" or path.name in cooling:
            continue
        try:
            data = read_json(path)
        except (OSError, ValueError):
            continue
        if str(data.get("type") or "") != "codex" or data.get("disabled"):
            continue
        email = str(data.get("email") or "").strip().lower()
        if email:
            candidates.append((float(data.get("priority") or 0), str(data.get("last_refresh") or ""), email))
    candidates.sort(reverse=True)
    return [email for _, _, email in candidates]


def codex_active_email() -> str:
    """The ChatGPT account that is burning Codex quota right now, lowercased."""
    home = codex_active_home()
    proxy_home = codex_local_proxy_home(home)
    if proxy_home is not None:
        emails = cliproxy_codex_emails(proxy_home)
        if emails:
            return emails[0]
    return codex_email_from(home).lower()


def mark_codex_standby(results: list[Provider]) -> None:
    """Flag the Codex accounts that are not the one in use.

    The account in use is the login of the Codex CLI that was used last (see
    `codex_active_email`) — which is not always the local `~/.codex/auth.json`:
    the CLI may live on the other side of WSL, and it may route through a local
    proxy that picks the account itself.
    """
    items = [item for item in results if item.name == "Codex" and item.error is None]
    if len(items) < 2:
        return
    live_email = codex_active_email()
    if not live_email:
        return
    in_use = {item.account for item in items if item.email.lower() == live_email}
    if not in_use or len(in_use) == len(items):
        return
    for item in items:
        item.standby = item.account not in in_use


def collect_all() -> list[Provider]:
    claude_profiles = sorted(path.parent for path in CLAUDE_DIR.glob("*/.credentials.json")) if CLAUDE_DIR.exists() else []
    jobs: list[tuple[str, Path | None, str | None]] = [
        ("claude", profile, None) for profile in claude_profiles
    ]
    codex_jobs = [("codex", home, name) for home, name in codex_collect_jobs()]
    jobs.extend((("cursor", None, None), ("grok", None, None), ("antigravity", None, None)))

    def run(job: tuple[str, Path | None, str | None]) -> Provider:
        kind, path, account = job
        if kind == "claude":
            assert path is not None
            return collect_claude(path)
        if kind == "codex":
            assert path is not None
            return collect_codex(path, account or CODEX_LIVE_ACCOUNT)
        if kind == "cursor":
            return collect_cursor()
        if kind == "grok":
            return collect_grok()
        return collect_antigravity()

    # Two Codex app-servers at once time out or steal each other's auth.
    # Collect those homes one after another; everything else can overlap.
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(jobs))) as pool:
        other = [pool.submit(run, job) for job in jobs]
        codex_results = [run(job) for job in codex_jobs]
        results = [future.result() for future in other[: len(claude_profiles)]]
        results.extend(codex_results)
        results.extend(future.result() for future in other[len(claude_profiles) :])
    sync_live_codex_profiles()
    mark_standby(results)
    mark_codex_standby(results)
    return results


def reset_remaining(value: str | None) -> str:
    if not value:
        return ""
    try:
        moment = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return ""
    seconds = max(0, int((moment - dt.datetime.now(dt.timezone.utc)).total_seconds()))
    if seconds >= 86_400:
        return f"{seconds // 86_400}d {(seconds % 86_400) // 3600}h"
    if seconds >= 3600:
        return f"{seconds // 3600}h {(seconds % 3600) // 60}m"
    return f"{seconds // 60}m"


def reset_text(value: str | None) -> str:
    if not value:
        return ""
    remaining = reset_remaining(value)
    try:
        local = dt.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return value
    return f"renews {local:%b %d %H:%M} ({remaining})" if remaining else value


WINDOWS_POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"


def notify_windows(title: str, body: str) -> None:
    """Native Windows toast via WinRT; no-op outside WSL."""
    powershell = WINDOWS_POWERSHELL if os.path.exists(WINDOWS_POWERSHELL) else shutil.which("powershell.exe")
    if not powershell:
        return

    def quote(value: str) -> str:
        return "'" + value.replace("'", "''") + "'"

    script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null;"
        "$template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
        "[Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
        "$texts = $template.GetElementsByTagName('text');"
        f"$null = $texts.Item(0).AppendChild($template.CreateTextNode({quote(title)}));"
        f"$null = $texts.Item(1).AppendChild($template.CreateTextNode({quote(body)}));"
        "$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe';"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show("
        "[Windows.UI.Notifications.ToastNotification]::new($template))"
    )
    try:
        subprocess.Popen(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


def notify_macos(title: str, body: str) -> None:
    """Native macOS notification via osascript."""
    # json.dumps produces valid AppleScript string literals (double quotes,
    # backslash escapes), keeping the values inert inside the script.
    # ensure_ascii=False: AppleScript does not understand \uXXXX escapes,
    # and the meter separator is a literal "·".
    def quote(value: str) -> str:
        return json.dumps(value, ensure_ascii=False)

    script = f"display notification {quote(body)} with title {quote(title)}"
    try:
        subprocess.Popen(
            ["osascript", "-e", script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


def notify(title: str, body: str) -> None:
    if sys.platform == "darwin":
        notify_macos(title, body)
    else:
        notify_windows(title, body)


def alert_meters(
    results: list[Provider],
    thresholds: list[int],
    fired: dict[tuple[str, str], int],
) -> None:
    """Notify once as a meter rises through each configured threshold.

    `fired` holds the highest threshold already announced per meter (a
    high-water mark). A level re-arms only after usage falls `ALERT_REARM_MARGIN`
    points below it, so a meter parked on a boundary is not announced on every
    refresh; a genuine window renewal drops usage far enough to re-arm every
    level. reset_at is kept out of the key because some providers jitter it
    between fetches.
    """
    if not thresholds:
        return
    for provider in results:
        for meter in provider.meters:
            if meter.percent is None:
                continue
            key = (provider.label(), meter.label)
            mark = fired.get(key, 0)
            # Re-arm: forget any announced level the meter has now dropped
            # clearly below (window renewed, or usage genuinely fell).
            if mark and meter.percent < mark - ALERT_REARM_MARGIN:
                mark = max((t for t in thresholds if meter.percent >= t), default=0)
                fired[key] = mark
            level = max((t for t in thresholds if meter.percent >= t), default=0)
            if level <= mark:
                continue
            fired[key] = level
            remaining = reset_remaining(meter.reset_at)
            body = f"{meter.label} at {meter.percent:.0f}%" + (f" · renews in {remaining}" if remaining else "")
            notify(f"{provider.name} · {provider.label()}", body)


def bar(percent: float | None, width: int = 24) -> str:
    if percent is None:
        return "[" + "?" * width + "]"
    used = min(width, max(0, round(percent * width / 100)))
    return "[" + "█" * used + "░" * (width - used) + "]"


def plain(results: list[Provider]) -> str:
    lines: list[str] = []
    for provider in results:
        title = f"{provider.name} · {provider.label()}" + (f" · {provider.plan}" if provider.plan else "")
        if provider.standby:
            title += " · STANDBY"
        lines.append(title)
        if provider.error:
            lines.append(f"  ! {provider.error}")
        for meter in provider.meters:
            percent = "--" if meter.percent is None else f"{meter.percent:.0f}%"
            raw = (f" ({meter.used}/{meter.limit})" if meter.limit else f" ({meter.used})") if meter.used else ""
            lines.append(f"  {meter.label:<15} {bar(meter.percent)} {percent:>4}{raw} {reset_text(meter.reset_at)}".rstrip())
        lines.extend(f"  {item}" for item in provider.details)
        lines.append("")
    return "\n".join(lines).rstrip()


def tui_colors() -> dict[str, int]:
    try:
        curses.start_color()
        curses.use_default_colors()
        rich = getattr(curses, "COLORS", 0) >= 256
        palette = {
            "cyan": 80 if rich else curses.COLOR_CYAN,
            "claude": 173 if rich else curses.COLOR_RED,
            "openai": 36 if rich else curses.COLOR_GREEN,
            "cursor": 252 if rich else curses.COLOR_WHITE,
            "grok": 180 if rich else curses.COLOR_YELLOW,
            "antigravity": 75 if rich else curses.COLOR_BLUE,
            "amber": 214 if rich else curses.COLOR_YELLOW,
            "green": 78 if rich else curses.COLOR_GREEN,
            "red": 203 if rich else curses.COLOR_RED,
            "muted": 245 if rich else curses.COLOR_WHITE,
            "dim": 240 if rich else curses.COLOR_WHITE,
            "text": 255 if rich else curses.COLOR_WHITE,
        }
        for number, color in enumerate(palette.values(), start=1):
            curses.init_pair(number, color, -1)
        return {name: curses.color_pair(number) for number, name in enumerate(palette, start=1)}
    except curses.error:
        return {name: 0 for name in ("cyan", "claude", "openai", "cursor", "grok", "antigravity", "amber", "green", "red", "muted", "dim", "text")}


def tui_add(screen: Any, y: int, x: int, value: str, width: int, attr: int = 0) -> None:
    height, screen_width = screen.getmaxyx()
    if y < 0 or y >= height or x < 0 or x >= screen_width or width <= 0:
        return
    try:
        screen.addnstr(y, x, value, min(width, screen_width - x - 1), attr)
    except curses.error:
        pass


def tui_value(meter: Meter) -> str:
    if meter.used is not None and meter.limit is None:
        return meter.used
    if meter.used not in (None, "None") and meter.limit not in (None, "None"):
        base = f"{meter.used}/{meter.limit}"
        return f"{base} · {meter.percent:.0f}%" if meter.percent is not None else base
    return "--" if meter.percent is None else f"{meter.percent:.0f}%"


def tui_bar(percent: float | None, width: int) -> str:
    width = max(4, width)
    if percent is None:
        return "?" * width
    filled = min(width, max(0, round(percent * width / 100)))
    return "█" * filled + "░" * (width - filled)


PROVIDER_COLOR = {"Claude": "claude", "Codex": "openai", "Cursor": "cursor", "Grok": "grok", "Antigravity": "antigravity"}


def provider_accent(index: int, provider: Provider, colors: dict[str, int]) -> int:
    return colors[PROVIDER_COLOR.get(provider.name, "text")]


def meter_attr(percent: float | None, accent: int, colors: dict[str, int]) -> int:
    if percent is None:
        return colors["muted"]
    if percent >= 85:
        return colors["red"]
    if percent >= 65:
        return colors["amber"]
    return accent


def draw_card(
    screen: Any,
    y: int,
    x: int,
    height: int,
    width: int,
    provider: Provider,
    index: int,
    colors: dict[str, int],
) -> None:
    accent = provider_accent(index, provider, colors)
    border_attr = accent
    tui_add(screen, y, x, "╭" + "─" * (width - 2) + "╮", width, border_attr)
    for row in range(1, height - 1):
        tui_add(screen, y + row, x, "│", 1, border_attr)
        tui_add(screen, y + row, x + width - 1, "│", 1, border_attr)
    tui_add(screen, y + height - 1, x, "╰" + "─" * (width - 2) + "╯", width, border_attr)

    plan = provider.plan.upper() if provider.plan else ""
    tui_add(screen, y + 1, x + 2, provider.name, width - len(plan) - 5, accent | curses.A_BOLD)
    if provider.standby:
        tui_add(screen, y + 1, x + 3 + len(provider.name), "◉ STANDBY", width - len(plan) - 6 - len(provider.name), colors["cyan"] | curses.A_BOLD)
    if plan:
        tui_add(screen, y + 1, x + max(2, width - len(plan) - 3), plan, len(plan), colors["muted"])
    tui_add(screen, y + 2, x + 2, provider.label(), width - 4, colors["dim"])

    if provider.error:
        tui_add(screen, y + 4, x + 3, "! " + provider.error, width - 6, colors["red"])
        return

    inner_width = width - 6
    for meter_index, meter in enumerate(provider.meters):
        row = y + 3 + meter_index * 2
        if row + 1 > y + height - 2:
            break
        value = tui_value(meter)
        tui_add(screen, row, x + 3, meter.label, inner_width - len(value) - 1, colors["text"])
        tui_add(screen, row, x + width - len(value) - 3, value, len(value), curses.A_BOLD)
        if meter.used is not None and meter.limit is None:
            continue
        attr = meter_attr(meter.percent, accent, colors)
        reset = reset_remaining(meter.reset_at) or "idle"
        tui_add(screen, row + 1, x + 3, tui_bar(meter.percent, inner_width - len(reset) - 2), inner_width - len(reset) - 2, attr)
        tui_add(screen, row + 1, x + width - len(reset) - 3, reset, len(reset), colors["muted"])


def draw_compact_tui(screen: Any, results: list[Provider], top: int, colors: dict[str, int]) -> None:
    height, width = screen.getmaxyx()
    row = top
    inner_width = width - 4
    label_w = 16
    bar_x = 4 + label_w + 1
    reset_end = width - 2
    pct_end = reset_end - 8 - 2
    bar_w = pct_end - 4 - 1 - bar_x
    for index, provider in enumerate(results):
        if row >= height - 2:
            break
        accent = provider_accent(index, provider, colors)
        plan = provider.plan.upper() if provider.plan else ""
        tui_add(screen, row, 2, provider.name, inner_width - len(plan) - 1, accent | curses.A_BOLD)
        if provider.standby:
            tui_add(screen, row, 3 + len(provider.name), "◉ STANDBY", inner_width - len(plan) - len(provider.name) - 2, colors["cyan"] | curses.A_BOLD)
        if plan:
            tui_add(screen, row, max(2, width - len(plan) - 2), plan, len(plan), colors["muted"])
        row += 1
        tui_add(screen, row, 2, provider.label(), inner_width, colors["dim"])
        row += 1
        if provider.error:
            tui_add(screen, row, 2, "! " + provider.error, inner_width, colors["red"])
            row += 2
            continue
        for meter in provider.meters:
            if row >= height - 2:
                break
            if meter.used is not None and meter.limit is None:
                tui_add(screen, row, 4, meter.label, inner_width - len(meter.used) - 2, colors["text"])
                tui_add(screen, row, width - len(meter.used) - 2, meter.used, len(meter.used), accent | curses.A_BOLD)
                row += 1
                continue
            label = meter.label
            has_fraction = meter.used not in (None, "None") and meter.limit not in (None, "None")
            pct = "--" if meter.percent is None else f"{meter.percent:.0f}%"
            if has_fraction:
                if bar_w >= 4:
                    label = f"{label} {meter.used}/{meter.limit}"
                else:
                    pct = f"{meter.used}/{meter.limit}"
            reset = reset_remaining(meter.reset_at) or "idle"
            attr = meter_attr(meter.percent, accent, colors)
            tui_add(screen, row, 4, label, min(label_w, max(1, pct_end - len(pct) - 5)), colors["text"])
            if bar_w >= 4:
                tui_add(screen, row, bar_x, tui_bar(meter.percent, bar_w), bar_w, attr)
            tui_add(screen, row, max(4, pct_end - len(pct)), pct, len(pct), attr | curses.A_BOLD)
            tui_add(screen, row, max(4, reset_end - len(reset)), reset, len(reset), colors["muted"])
            row += 1
        row += 1


MAX_CARD_WIDTH = 52
SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def tui(screen: Any, interval: int, thresholds: list[int]) -> None:
    curses.curs_set(0)
    screen.timeout(150)
    colors = tui_colors()

    lock = threading.Lock()
    state: dict[str, Any] = {"results": [], "updated_at": None, "fetching": True}
    wake_event = threading.Event()
    stop_event = threading.Event()
    fired: dict[tuple[str, str], int] = {}

    def fetch_loop() -> None:
        while not stop_event.is_set():
            with lock:
                state["fetching"] = True
            results = collect_all()
            with lock:
                state["results"] = results
                state["updated_at"] = dt.datetime.now()
                state["fetching"] = False
            alert_meters(results, thresholds, fired)
            wake_event.wait(interval)
            wake_event.clear()

    threading.Thread(target=fetch_loop, daemon=True).start()

    frame = 0
    last_draw_key: Any = None
    force_full = False

    def handle_key(key: int) -> bool:
        nonlocal force_full, last_draw_key
        if key in (ord("q"), 27):
            stop_event.set()
            wake_event.set()
            return True
        if key == ord("r"):
            wake_event.set()
        elif key == curses.KEY_RESIZE:
            # Repaint from scratch after a resize: drop the curses diff and
            # clear the artifacts left on screen.
            curses.update_lines_cols()
            force_full = True
            last_draw_key = None
        return False

    while True:
        with lock:
            results = state["results"]
            updated_at = state["updated_at"]
            fetching = state["fetching"]
        spinner_frame = frame % len(SPINNER_FRAMES) if fetching else -1
        draw_key = (id(results), updated_at, fetching, spinner_frame, screen.getmaxyx(), int(time.monotonic() // 15))
        if draw_key == last_draw_key and not force_full:
            frame += 1
            if handle_key(screen.getch()):
                return
            continue
        last_draw_key = draw_key
        screen.erase()
        height, width = screen.getmaxyx()
        tui_add(screen, 1, 2, "◆ AI USAGE", 14, colors["cyan"] | curses.A_BOLD)
        if width >= 60:
            tui_add(screen, 1, 15, "/ overview", 15, colors["muted"])
        if fetching:
            status = f"{SPINNER_FRAMES[frame % len(SPINNER_FRAMES)]} refreshing"
            status_attr = colors["amber"]
        else:
            status = f"● {updated_at:%H:%M:%S}" if updated_at else "○ loading"
            status_attr = colors["green"]
        tui_add(screen, 1, max(2, width - len(status) - 3), status, len(status), status_attr)
        info = f"{len(results)} accounts · auto {interval}s" if width < 60 else f"{len(results)} subscriptions · auto-refresh every {interval}s"
        tui_add(screen, 2, 2, info, width - 4, colors["muted"])

        content_top = 4
        footer_row = height - 2
        cards = results[:4]
        max_meters = max((len(p.meters) for p in cards if not p.error), default=1)
        card_height = 4 + 2 * max(1, min(max_meters, 4))
        gap = 2
        columns = 2 if width >= 96 else 1
        card_width = min(MAX_CARD_WIDTH, (width - 4 - gap * (columns - 1)) // columns)
        rows_of_cards = (len(cards) + columns - 1) // columns
        needed = content_top + rows_of_cards * (card_height + 1)
        if card_width >= 34 and needed <= footer_row:
            grid_width = columns * card_width + gap * (columns - 1)
            left = max(2, (width - grid_width) // 2)
            for index, provider in enumerate(cards):
                card_y = content_top + (index // columns) * (card_height + 1)
                card_x = left + (index % columns) * (card_width + gap)
                draw_card(screen, card_y, card_x, card_height, card_width, provider, index, colors)
        else:
            draw_compact_tui(screen, results, content_top, colors)

        footer = "r refresh · q quit"
        tui_add(screen, height - 2, 2, footer, width - 4, colors["muted"])
        if force_full:
            force_full = False
            screen.redrawwin()
        # Synchronized output (DEC 2026): the terminal composes the frame
        # atomically, with no tearing mid-redraw.
        sys.stdout.write("\x1b[?2026h")
        sys.stdout.flush()
        screen.refresh()
        sys.stdout.write("\x1b[?2026l")
        sys.stdout.flush()
        frame += 1
        if handle_key(screen.getch()):
            return


def cursor_cookie() -> None:
    value = getpass.getpass("WorkosCursorSessionToken (hidden input): ").strip()
    value = value.removeprefix("WorkosCursorSessionToken=")
    if not value:
        raise RuntimeError("empty cookie")
    # Pasting into a hidden prompt fails silently on some consoles (the value
    # arrives truncated). Without this check the error would only surface later,
    # as an opaque HTTP 400 during collection.
    if len(value) < 100 or not ("%3A%3A" in value or "::" in value):
        raise RuntimeError(
            "the cookie does not look like a complete WorkosCursorSessionToken "
            f"(got {len(value)} characters); check whether the paste worked"
        )
    write_private_json(CURSOR_CONFIG, {"method": "dashboard_cookie", "session_cookie": value})
    print(f"Cursor session saved to {CURSOR_CONFIG}")


def cursor_admin(email: str) -> None:
    key = getpass.getpass("Cursor Admin API Key (hidden input): ").strip()
    if not key.startswith("key_"):
        raise RuntimeError("the key must start with key_")
    write_private_json(CURSOR_CONFIG, {"method": "admin_key", "admin_key": key, "email": email})
    print(f"Cursor admin key saved to {CURSOR_CONFIG}")


def doctor() -> None:
    ensure_config_file()
    print(f"Config: {CONFIG_DIR}")
    print(f"Claude: {len(list(CLAUDE_DIR.glob('*/.credentials.json'))) if CLAUDE_DIR.exists() else 0} profile(s)")
    print(f"Codex: {len(codex_profile_dirs())} profile(s); CLI: {'ok' if shutil.which('codex') else 'not found'}")
    print(f"Cursor: {'configured' if CURSOR_CONFIG.exists() else 'not configured'}")
    print(f"Grok: {'logged in' if grok_auth_path().exists() else 'no local session'}")
    print(f"Antigravity: {'logged in' if antigravity_keyring_read() else 'no local session'}")
    print(f"Alerts: {', '.join(f'{t}%' for t in load_alert_thresholds())} ({CONFIG_FILE.name})")


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    sub = result.add_subparsers(dest="command")
    watch = sub.add_parser("watch", help="open the TUI")
    watch.add_argument("--interval", type=int, default=60)
    watch.add_argument(
        "--alert",
        type=int,
        default=None,
        help="notify only from N%% up, overriding config.json (0 disables notifications)",
    )
    once = sub.add_parser("once", help="print a single reading and exit")
    once.add_argument("--json", action="store_true")
    add = sub.add_parser("claude-add", help="capture the currently active Claude session")
    add.add_argument("name")
    add.add_argument("--source", type=Path, default=Path.home() / ".claude" / ".credentials.json")
    login = sub.add_parser("claude-login", help="authenticate a Claude account without changing the default session")
    login.add_argument("name")
    login.add_argument("--email")
    sub.add_parser("claude-list", help="list Claude profiles")
    codex_add_cmd = sub.add_parser("codex-add", help="capture the currently active Codex session")
    codex_add_cmd.add_argument("name")
    codex_add_cmd.add_argument("--source", type=Path, default=None)
    sub.add_parser("codex-login", help="authenticate a Codex account without changing the default session").add_argument("name")
    sub.add_parser("codex-list", help="list Codex profiles")
    sub.add_parser("cursor-cookie", help="register the Cursor dashboard cookie")
    admin = sub.add_parser("cursor-admin", help="register a Cursor Admin API Key")
    admin.add_argument("--email", required=True)
    sub.add_parser("doctor", help="check the configuration")
    return result


def main() -> int:
    # The Windows console defaults to a legacy code page, and the bars, badges
    # and currency symbols are not in it — force UTF-8 so `once` prints the same
    # everywhere instead of dying with an encoding error.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, OSError):
            pass
    args = parser().parse_args()
    command = args.command or ("watch" if sys.stdout.isatty() else "once")
    try:
        if command == "claude-add":
            claude_add(args.name, args.source)
        elif command == "claude-login":
            claude_login(args.name, args.email)
        elif command == "claude-list":
            for path in sorted(CLAUDE_DIR.glob("*/.credentials.json")) if CLAUDE_DIR.exists() else []:
                print(path.parent.name)
        elif command == "codex-add":
            codex_add(args.name, args.source)
        elif command == "codex-login":
            codex_login(args.name)
        elif command == "codex-list":
            for path in codex_profile_dirs():
                email = codex_email_from(path)
                print(f"{path.name}\t{email}" if email else path.name)
        elif command == "cursor-cookie":
            cursor_cookie()
        elif command == "cursor-admin":
            cursor_admin(args.email)
        elif command == "doctor":
            doctor()
        elif command == "once":
            results = collect_all()
            print(json.dumps([asdict(item) for item in results], indent=2) if getattr(args, "json", False) else plain(results))
        else:
            if curses is None:
                raise RuntimeError("the TUI needs the curses module, missing in this Python; use 'once' or the widget")
            ensure_config_file()
            # --alert overrides the config file: a value pins a single threshold,
            # 0 turns notifications off. Without it, use the configured levels.
            alert = getattr(args, "alert", None)
            thresholds = load_alert_thresholds() if alert is None else ([alert] if alert > 0 else [])
            curses.wrapper(tui, getattr(args, "interval", 60), thresholds)
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
