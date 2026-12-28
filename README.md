# AI Usage Monitor

Native desktop widget for **Windows and macOS** (Tauri) that pins the usage limits of multiple **Claude**, **Codex**, **Cursor Business**, **Grok**, and **Antigravity** accounts to the corner of your screen — always on top, out of the taskbar/Dock, and starting with the system.

It began as a terminal dashboard (TUI) and grew into the native app, which is now the primary way to use it. Accounts are added straight from the widget (which detects the credentials already on the machine); the Python collector — no external dependencies — offers the same setup from the terminal and doubles as a standalone dashboard.

<p align="center">
  <img src="docs/widget.png" alt="AI Usage widget showing Claude, Codex, and Cursor limits" width="320">
  &nbsp;&nbsp;
  <img src="docs/widget-desktop.png" alt="The widget pinned to the bottom-right corner of the desktop" width="320">
</p>

<p align="center"><em>Screenshots use sample account data; the usage figures are real.</em></p>

## Desktop widget (Windows & macOS)

Native Tauri v2 app (`widget/`; WebView2 on Windows, WKWebView on macOS):

- **Window**: borderless, always on top, out of the taskbar (Windows) / without a Dock icon and visible on every Space (macOS), pinned to the bottom-right corner. Starts hidden (no white flash) and is repositioned on every show.
- **Tray**: boots with just the tray/menu-bar icon. Left click toggles the widget; right click → "Quit".
- **Always fresh**: automatic background refresh with a spinner; `r` or the `↻` button force a refresh; `q`/`Esc`/`✕`/Alt+F4 hide to the tray.
- **Notifications**: a native notification as a limit rises through each configured threshold (default `80, 90, 95, 98, 100`% — see [Notification thresholds](#notification-thresholds)) — once per level, re-arming only after usage drops back below it.
- **Start on login**: the autostart entry (registry Run entry on Windows, LaunchAgent on macOS) is enabled on the first run of a release build.

Each provider uses its brand color (Claude coral, OpenAI green, Cursor white, Grok sand, Antigravity blue) and is identified by the account's real email. With more than one Claude account, the ones **not in use** get a cyan `◉ STANDBY` marker — the account in use is the one the Claude Code CLI is logged into, detected across environments (Windows and WSL alike), falling back to the open 5h session window when no CLI login is found. An external launcher or router can optionally publish `~/.config/ai-usage-monitor/claude-active-account.json` with `email` and Unix `updated_at`; a fresh hint takes precedence for one 5h window, and the app otherwise keeps its normal detection. Two or more Codex accounts get the same marker: the unbadged one is the Codex CLI login. Limits show up as `Session` (5h window) and `Weekly` (7-day window).

Build and implementation details: [`widget/README.md`](widget/README.md).

## How it works

The widget is **self-contained**: collection runs in Rust inside the app itself — no WSL, no Python, no external processes.

```
Tauri (Rust) → native collector → Claude, Codex, Cursor, Grok, and Antigravity APIs
```

Credentials live in `~/.config/ai-usage-monitor/` (`%USERPROFILE%\.config\ai-usage-monitor\` on Windows), in the same format the Python collector uses — both read the same store. Since the limits are server-side, the numbers are identical no matter where the read happens.

To diagnose collection without opening the window:

```powershell
ai-usage-widget.exe --probe   # Windows: prints the collected JSON and exits
```

```bash
"/Applications/AI Usage Widget.app/Contents/MacOS/ai-usage-widget" --probe   # macOS
```

## Terminal dashboard (optional)

The Python collector (`cli/usage_monitor.py`) runs straight in the terminal, on macOS, Linux/WSL, or Windows, and is also what registers the credentials:

```bash
ai-usage doctor   # check the configuration
ai-usage once     # a single reading (use --json for JSON output)
ai-usage watch    # live, responsive TUI with automatic refresh
```

On Windows, call it through Python (`python cli\usage_monitor.py <command>`). `watch` requires the `curses` module, which Windows Python does not ship — use `once` or the widget there.

In the TUI: `r` refreshes, `q` quits. Notifications apply here too, on the same thresholds as the widget (see below):

```bash
ai-usage watch --alert 90   # override config.json: alert from 90% up only
ai-usage watch --alert 0    # turn notifications off
```

Outside WSL/Windows the notification is a silent no-op.

## Notification thresholds

Both the widget and the TUI notify as a limit rises through each level in
`~/.config/ai-usage-monitor/config.json` (`%USERPROFILE%\.config\ai-usage-monitor\config.json` on Windows), created with the defaults on first run:

```json
{
  "alert_thresholds": [80, 90, 95, 98, 100]
}
```

Each level fires once and re-arms only after usage falls a few points below it, so a limit parked on a boundary is not re-announced every refresh. A window renewal drops usage to ~0, re-arming every level. Edit the list to change the levels (values outside 1–100 are ignored; an empty or unusable list falls back to the defaults). `ai-usage doctor` prints the levels in effect.

## Setting up accounts

### In the widget

Press `a` (or the `⚙` button) to open the accounts view:

- **Claude**: the widget detects the logins already on the machine — macOS Keychain entries (one per Claude Code config dir, including custom `CLAUDE_CONFIG_DIR` setups) and `~/.claude*/.credentials.json` files — and registers one per click. Sources whose account is already registered are hidden; adding reads the credential (macOS asks for permission), identifies the account, and names the profile after its email.
- **Codex**: the live Codex CLI session is detected automatically. Extra accounts are added with `+ add` (captures the current CLI login) or the CLI commands below.
- **Grok**: nothing to set up — detected automatically from a `grok login` session (`~/.grok/auth.json`).
- **Antigravity**: nothing to set up — detected automatically from an Antigravity CLI (`agy`) OAuth session in the OS keyring (`gemini` / `antigravity`).
- **Cursor**: pick the Cursor CLI session, or enter the Admin API key (plus your email) in the form.

The CLI commands below do the same from the terminal and remain the only path on headless setups.

### Two Claude accounts

Without changing the default authentication or disturbing open sessions:

```bash
ai-usage claude-login claude-2 --email second-account@example.com
```

The command uses an empty temporary profile, imports the session, and removes the temporary one when done.

Alternatively, to capture the currently active default session (repeat for each account):

```bash
claude auth login
ai-usage claude-add claude-1
```

Profiles are kept separate under `~/.config/ai-usage-monitor/claude/`, with private permissions. The monitor refreshes each profile's tokens independently.

### Two Codex accounts

The live Codex CLI session is always shown. To keep a second ChatGPT/Codex account on the panel without logging the CLI out of the first one:

```bash
ai-usage codex-login work
```

That runs `codex login` under an isolated `CODEX_HOME`, then stores the session. The default `~/.codex` login is left alone.

Alternatively, capture whichever account the CLI is logged into (repeat after switching):

```bash
codex login
ai-usage codex-add personal
```

In the widget, `⚙` → Codex → `+ add` does the same as `codex-add`, naming the profile after the email.

Profiles live under `~/.config/ai-usage-monitor/codex/`. Codex refresh tokens are single-use, so while the CLI is logged into a registered account the monitor reads that live `auth.json` (and keeps the stored copy in sync) instead of refreshing a fork that would sign the CLI out.

### Cursor Business

Preferred option for team administrators:

```bash
ai-usage cursor-admin --email your-email@company.com
```

The key is read from a hidden prompt. You can create one in Cursor Dashboard → Settings → Admin API Keys.

Without admin permission, use the Cursor CLI login (`cursor-agent login`), found on Windows and in running WSL distros:

```bash
ai-usage cursor-cli
```

The CLI token lasts about 60 days and the CLI renews it. On macOS the CLI keeps it in the Keychain, which is not read yet.

It relies on the dashboard's internal endpoint and may need adjusting if Cursor changes it. The old `cursor-cookie` method is gone: the browser cookie now expires within an hour. Existing cookie configs use the CLI login instead.

### Grok (SuperGrok)

Nothing to register — sign in with the Grok Build CLI and the widget picks the session up:

```bash
grok login
```

Usage is the SuperGrok / Grok Build weekly credit window, not xAI API prepaid credits. Sign out from the accounts view or with `grok logout`.

## Security

- Tokens, cookies, and keys never appear in the dashboard or in process arguments.
- Config directories use `0700` permissions; credential files use `0600`.
- Do not copy credentials into chats, issues, or repositories.

## License

MIT — see [LICENSE](LICENSE).

### Grok API spend (local CLI)

The monitor shows **Total** and **Today (UTC)** in USD without quota bars.
It sums `costUsdTicks` from `turn_completed` events in `updates.jsonl`,
using 10 billion ticks per dollar and the event timestamp for the UTC day.
This matches `~/scripts/grok-spend` and follows completed turns even when
`usage.json` has not been refreshed. Costs during an unfinished turn are
visible once the CLI writes its completion event. Logs last written before
the API-key period are skipped; older sessions resumed after that date remain
included. The widget caches parsed costs from unchanged logs and reads changed
logs in large blocks to reduce WSL file-sharing overhead.

The API-key period starts at `2026-09-22T13:58:03Z`, matching the existing
script. Set `GROK_API_KEY_SINCE` to override it. Windows also reads running
WSL distributions. No API key or additional credentials are needed.
Totals cover local Grok CLI events only, excluding other tools using the
same key and earlier subscription usage. Without completed local turns,
the existing SuperGrok collector is used.
