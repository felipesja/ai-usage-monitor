//! Location and I/O for the credential store, mirroring the Python collector's
//! layout: `~/.config/ai-usage-monitor/`. On Unix, writes keep Python's
//! 0600/0700 permissions (`ensure_private_dir`/`write_private_json`); on
//! Windows they are a no-op and we rely on the user profile's ACL.

use std::fs;
use std::path::{Path, PathBuf};

use serde_json::Value;

pub fn home() -> PathBuf {
    std::env::var_os("USERPROFILE")
        .or_else(|| std::env::var_os("HOME"))
        .map(PathBuf::from)
        .unwrap_or_default()
}

pub fn config_dir() -> PathBuf {
    home().join(".config").join("ai-usage-monitor")
}

pub fn claude_dir() -> PathBuf {
    config_dir().join("claude")
}

pub fn codex_dir() -> PathBuf {
    config_dir().join("codex")
}

/// Live Codex CLI home: `$CODEX_HOME` or `~/.codex`.
pub fn default_codex_home() -> PathBuf {
    std::env::var_os("CODEX_HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| home().join(".codex"))
}

/// Account name for an unregistered live CLI session. Stored profiles use
/// their directory name, like Claude.
pub const CODEX_LIVE_ACCOUNT: &str = "ChatGPT";

pub fn cursor_config() -> PathBuf {
    config_dir().join("cursor.json")
}

pub fn grok_home() -> PathBuf {
    std::env::var_os("GROK_HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| home().join(".grok"))
}

pub fn grok_auth() -> PathBuf {
    grok_home().join("auth.json")
}

pub fn config_file() -> PathBuf {
    config_dir().join("config.json")
}

/// Cached Antigravity access token written by direct OAuth refresh.
pub fn antigravity_cache() -> PathBuf {
    config_dir().join("antigravity.json")
}

/// Marks that the user removed Codex from the widget's Accounts view. Codex
/// owns no credential this app writes — `codex logout` clears its CLI auth,
/// but the local session cache can still make `collect()` succeed against
/// stale data. This marker suppresses the provider until a fresh `codex
/// login` produces live data again, at which point it is cleared automatically.
pub fn codex_removed_marker() -> PathBuf {
    config_dir().join("codex-removed")
}

/// Marks that the user removed Grok from the widget's Accounts view. Suppresses
/// both local CLI API-spend session logs and any lingering CLI auth until
/// restored from Accounts.
pub fn grok_removed_marker() -> PathBuf {
    config_dir().join("grok-removed")
}

/// Percentages at which a limit fires a notification. Mirrors
/// `DEFAULT_ALERT_THRESHOLDS` in `cli/usage_monitor.py`.
pub fn default_alert_thresholds() -> Vec<f64> {
    vec![80.0, 90.0, 95.0, 98.0, 100.0]
}

/// Ints in 1..=100, unique, ascending; the defaults when absent or unusable, so
/// a hand-edited config that goes wrong still notifies instead of going silent.
fn normalize_thresholds(value: Option<&Value>) -> Vec<f64> {
    let Some(items) = value.and_then(Value::as_array) else {
        return default_alert_thresholds();
    };
    let mut levels: Vec<i64> = items
        .iter()
        .filter(|v| !v.is_boolean())
        .filter_map(Value::as_f64)
        .map(|n| n.round() as i64)
        .filter(|n| (1..=100).contains(n))
        .collect();
    levels.sort_unstable();
    levels.dedup();
    if levels.is_empty() {
        default_alert_thresholds()
    } else {
        levels.into_iter().map(|n| n as f64).collect()
    }
}

/// Notification levels from config.json, or the defaults if absent/broken.
/// Writes the default file when missing so the user has one to edit — mirrors
/// `load_alert_thresholds` + `ensure_config_file` in the Python collector.
pub fn alert_thresholds() -> Vec<f64> {
    let path = config_file();
    if !path.exists() {
        let defaults = default_alert_thresholds();
        let json = serde_json::json!({ "alert_thresholds": defaults });
        let _ = write_json(&path, &json);
        return defaults;
    }
    match read_json(&path) {
        Ok(value) => normalize_thresholds(value.get("alert_thresholds")),
        Err(_) => default_alert_thresholds(),
    }
}

/// Whether Antigravity should also display the shared Claude/GPT quota pool
/// alongside Gemini's Session and Weekly meters. Defaults to false.
pub fn antigravity_show_third_party() -> bool {
    read_json(&config_file())
        .ok()
        .and_then(|value| value.get("antigravity_show_third_party").and_then(Value::as_bool))
        .unwrap_or(false)
}

pub fn set_antigravity_show_third_party(enabled: bool) -> Result<(), String> {
    let path = config_file();
    let mut data = read_json(&path).unwrap_or_else(|_| {
        serde_json::json!({ "alert_thresholds": default_alert_thresholds() })
    });
    if !data.is_object() {
        data = serde_json::json!({ "alert_thresholds": default_alert_thresholds() });
    }
    if let Some(obj) = data.as_object_mut() {
        obj.insert("antigravity_show_third_party".into(), Value::Bool(enabled));
    }
    write_json(&path, &data)
}

/// Optional Google OAuth client_secret for direct token refresh without
/// spawning `agy`. Read from `ANTIGRAVITY_CLIENT_SECRET` or `config.json`.
pub fn antigravity_client_secret() -> Option<String> {
    if let Ok(value) = std::env::var("ANTIGRAVITY_CLIENT_SECRET") {
        let trimmed = value.trim();
        if !trimmed.is_empty() {
            return Some(trimmed.to_string());
        }
    }
    read_json(&config_file())
        .ok()
        .and_then(|value| {
            value
                .get("antigravity_client_secret")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_string)
        })
}

/// Optional override for the Antigravity OAuth client_id.
pub fn antigravity_client_id() -> Option<String> {
    if let Ok(value) = std::env::var("ANTIGRAVITY_CLIENT_ID") {
        let trimmed = value.trim();
        if !trimmed.is_empty() {
            return Some(trimmed.to_string());
        }
    }
    read_json(&config_file())
        .ok()
        .and_then(|value| {
            value
                .get("antigravity_client_id")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_string)
        })
}

pub fn read_json(path: &Path) -> Result<Value, String> {
    let text = fs::read_to_string(path).map_err(|err| format!("{}: {err}", path.display()))?;
    serde_json::from_str(&text).map_err(|err| err.to_string())
}

pub fn write_json(path: &Path, value: &Value) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = fs::set_permissions(parent, fs::Permissions::from_mode(0o700));
        }
    }
    let text = serde_json::to_string_pretty(value).map_err(|err| err.to_string())?;
    #[cfg(unix)]
    {
        // 0600 from creation — no window where the credentials are readable.
        use std::io::Write;
        use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
        let mut file = fs::OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .mode(0o600)
            .open(path)
            .map_err(|err| format!("{}: {err}", path.display()))?;
        file.write_all((text + "\n").as_bytes()).map_err(|err| err.to_string())?;
        // `mode` only applies on create; tighten files the Python CLI made too.
        let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o600));
        Ok(())
    }
    #[cfg(not(unix))]
    {
        fs::write(path, text + "\n").map_err(|err| err.to_string())
    }
}
