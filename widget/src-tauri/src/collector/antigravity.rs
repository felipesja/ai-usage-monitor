//! Google Antigravity limits. Reads the Antigravity CLI (`agy`) OAuth session
//! from the OS keyring (`gemini` / `antigravity`) and queries the Cloud Code
//! Assist API (`loadCodeAssist`, `retrieveUserQuotaSummary`, and
//! `fetchAvailableModels`). Port of `collect_antigravity`.

use std::io::Write;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::time::{SystemTime, UNIX_EPOCH};

use base64::Engine;
use serde_json::{json, Value};

use super::config::{
    antigravity_cache, antigravity_client_id, antigravity_client_secret, read_json, write_json,
};
use super::date::{epoch_to_iso, iso_to_epoch};
use super::{Meter, Provider};

const LOAD_CODE_ASSIST_URL: &str =
    "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist";
const QUOTA_SUMMARY_URL: &str =
    "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary";
const AVAILABLE_MODELS_URL: &str =
    "https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels";
const OAUTH_TOKEN_URL: &str = "https://oauth2.googleapis.com/token";
const DEFAULT_CLIENT_ID: &str =
    "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com";
const USER_AGENT: &str = "antigravity/cli/2.0.0";
const DEFAULT_PROJECT: &str = "aicode-consumers";
const REFRESH_BUFFER_SECS: i64 = 120;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

struct Session {
    access_token: String,
    refresh_token: Option<String>,
    expiry: Option<i64>,
    email: String,
}

pub fn collect() -> Provider {
    let Some(raw) = read_keyring() else {
        return Provider::with_error("Antigravity", "Google", "no local session found".into());
    };
    match run(&raw) {
        Ok(provider) => provider,
        Err(err) => Provider::with_error("Antigravity", "Google", err),
    }
}

fn run(initial_raw: &str) -> Result<Provider, String> {
    let mut session = merge_cached_session(parse_session(initial_raw)?);
    let client = super::http_client()?;

    if session_expiring(&session) {
        if let Ok(fresh) = refresh_session(&client, &session) {
            session = fresh;
        }
    }

    let lca_body = json!({ "metadata": { "ideType": "ANTIGRAVITY" } });

    let lca = match post_json(&client, LOAD_CODE_ASSIST_URL, &session.access_token, &lca_body) {
        Ok(value) => value,
        Err(err) if err.contains("401") => {
            session = refresh_session(&client, &session)?;
            post_json(&client, LOAD_CODE_ASSIST_URL, &session.access_token, &lca_body)?
        }
        Err(err) => return Err(err),
    };

    let project = lca
        .get("cloudaicompanionProject")
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
        .unwrap_or(DEFAULT_PROJECT);

    let plan = lca
        .get("paidTier")
        .and_then(|tier| tier.get("name"))
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
        .or_else(|| {
            lca.get("currentTier")
                .and_then(|tier| tier.get("name"))
                .and_then(Value::as_str)
                .filter(|value| !value.is_empty())
        })
        .unwrap_or("Antigravity");

    let email = if !session.email.is_empty() {
        session.email.clone()
    } else {
        email_from_lca(&lca).unwrap_or_default()
    };

    let show_third_party = super::config::antigravity_show_third_party();
    let project_body = json!({ "project": project });
    let summary = post_json(&client, QUOTA_SUMMARY_URL, &session.access_token, &project_body).ok();
    let mut provider = build_provider(&email, plan, summary.as_ref(), None, show_third_party);

    if provider.meters.is_empty() {
        let models = post_json(&client, AVAILABLE_MODELS_URL, &session.access_token, &project_body).ok();
        if summary.is_none() && models.is_none() {
            return Err("Antigravity quota endpoints returned no data".into());
        }
        provider = build_provider(&email, plan, summary.as_ref(), models.as_ref(), show_third_party);
    }

    Ok(provider)
}

fn build_provider(
    email: &str,
    plan: &str,
    summary: Option<&Value>,
    models: Option<&Value>,
    show_third_party: bool,
) -> Provider {
    let mut provider = Provider::new("Antigravity", "Google", plan, email);
    let mut third_party_meters = Vec::new();

    if let Some(summary) = summary {
        let groups = summary
            .get("groups")
            .or_else(|| summary.get("response").and_then(|r| r.get("groups")))
            .and_then(Value::as_array);

        if let Some(groups) = groups {
            for group in groups {
                let group_name = group
                    .get("displayName")
                    .and_then(Value::as_str)
                    .unwrap_or("");
                let group_lower = group_name.to_ascii_lowercase();
                let mut buckets: Vec<&Value> = group
                    .get("buckets")
                    .and_then(Value::as_array)
                    .map(|items| items.iter().collect())
                    .unwrap_or_default();

                // Show Session (5h) before Weekly, matching Claude and Codex.
                buckets.sort_by_key(|bucket| window_sort_key(bucket));

                for bucket in buckets {
                    let bucket_id = bucket
                        .get("bucketId")
                        .or_else(|| bucket.get("id"))
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_ascii_lowercase();

                    let is_gemini = group_lower.contains("gemini") || bucket_id.starts_with("gemini");
                    let is_third_party = group_lower.contains("claude")
                        || group_lower.contains("gpt")
                        || bucket_id.starts_with("3p");

                    if !is_gemini && !(show_third_party && is_third_party) {
                        continue;
                    }

                    let Some(window_label) = window_label(bucket) else {
                        continue;
                    };
                    let remaining = bucket
                        .get("remainingFraction")
                        .and_then(Value::as_f64)
                        .unwrap_or(0.0);
                    let used_pct = fraction_to_used_percent(remaining);
                    let reset_at = if used_pct > 0.0 {
                        bucket
                            .get("resetTime")
                            .and_then(Value::as_str)
                            .filter(|s| !s.is_empty())
                            .map(str::to_string)
                    } else {
                        None
                    };
                    if is_gemini {
                        provider.meters.push(Meter::new(window_label, Some(used_pct), reset_at));
                    } else {
                        let label = if window_label == "Session" {
                            "Claude/GPT 5h"
                        } else {
                            "Claude/GPT Weekly"
                        };
                        third_party_meters.push(Meter::new(label, Some(used_pct), reset_at));
                    }
                }
            }
        }
    }

    // Fallback to `fetchAvailableModels` only when the summary omitted Gemini.
    if provider.meters.is_empty() {
        if let Some(models) = models {
            provider.meters.extend(gemini_meters_from_models(models));
        }
    }

    provider.meters.extend(third_party_meters);
    provider
}

fn gemini_meters_from_models(models_payload: &Value) -> Vec<Meter> {
    let Some(models) = models_payload.get("models").and_then(Value::as_object) else {
        return Vec::new();
    };

    let mut min_session: Option<(f64, Option<String>)> = None;
    let mut min_weekly: Option<(f64, Option<String>)> = None;

    for (model_id, entry) in models {
        let id = model_id.to_ascii_lowercase();
        if !id.starts_with("gemini") {
            continue;
        }

        if let Some(info) = entry.get("quotaInfo").filter(|v| v.is_object()) {
            let remaining = info
                .get("remainingFraction")
                .and_then(Value::as_f64)
                .unwrap_or(0.0);
            let reset = info
                .get("resetTime")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .map(str::to_string);
            if min_session.as_ref().is_none_or(|(best, _)| remaining < *best) {
                min_session = Some((remaining, reset));
            }
        }

        if let Some(info) = entry.get("weeklyQuotaInfo").filter(|v| v.is_object()) {
            let remaining = info
                .get("remainingFraction")
                .and_then(Value::as_f64)
                .unwrap_or(0.0);
            let reset = info
                .get("resetTime")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .map(str::to_string);
            if min_weekly.as_ref().is_none_or(|(best, _)| remaining < *best) {
                min_weekly = Some((remaining, reset));
            }
        }
    }

    let mut out = Vec::new();
    if let Some((remaining, reset)) = min_session {
        let used_pct = fraction_to_used_percent(remaining);
        let reset_at = if used_pct > 0.0 { reset } else { None };
        out.push(Meter::new("Session", Some(used_pct), reset_at));
    }
    if let Some((remaining, reset)) = min_weekly {
        let used_pct = fraction_to_used_percent(remaining);
        let reset_at = if used_pct > 0.0 { reset } else { None };
        out.push(Meter::new("Weekly", Some(used_pct), reset_at));
    }
    out
}

fn fraction_to_used_percent(remaining_fraction: f64) -> f64 {
    let used = (1.0 - remaining_fraction).clamp(0.0, 1.0) * 100.0;
    (used * 10.0).round() / 10.0
}

fn window_sort_key(bucket: &Value) -> u8 {
    let window = bucket
        .get("window")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_ascii_lowercase();
    let id = bucket
        .get("bucketId")
        .or_else(|| bucket.get("id"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_ascii_lowercase();
    if window.contains("5h") || window.contains("session") || id.contains("5h") {
        0
    } else if window.contains("week") || window.contains("7d") || id.contains("week") {
        1
    } else {
        2
    }
}

fn window_label(bucket: &Value) -> Option<&'static str> {
    match window_sort_key(bucket) {
        0 => Some("Session"),
        1 => Some("Weekly"),
        _ => None,
    }
}

fn email_from_lca(lca: &Value) -> Option<String> {
    let uri = lca
        .get("manageSubscriptionUri")
        .or_else(|| {
            lca.get("currentTier")
                .and_then(|tier| tier.get("upgradeSubscriptionUri"))
        })
        .and_then(Value::as_str)?;
    let query = uri.split_once('?')?.1;
    for pair in query.split('&') {
        let Some((key, value)) = pair.split_once('=') else {
            continue;
        };
        if key.eq_ignore_ascii_case("email") && !value.is_empty() {
            return Some(percent_decode(value));
        }
    }
    None
}

fn percent_decode(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            if let Ok(hex) = std::str::from_utf8(&bytes[i + 1..i + 3]) {
                if let Ok(val) = u8::from_str_radix(hex, 16) {
                    out.push(val);
                    i += 3;
                    continue;
                }
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn parse_session(raw: &str) -> Result<Session, String> {
    let decoded = decode_keyring_payload(raw)?;
    let data: Value = serde_json::from_str(&decoded)
        .map_err(|_| "Antigravity keyring entry is not valid JSON".to_string())?;

    let token_obj = data.get("token").filter(|v| v.is_object()).unwrap_or(&data);
    let access_token = token_obj
        .get("access_token")
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
        .ok_or_else(|| "Antigravity session has no access token".to_string())?
        .to_string();

    let refresh_token = token_obj
        .get("refresh_token")
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
        .map(str::to_string);

    let expiry = token_obj
        .get("expiry")
        .and_then(Value::as_str)
        .and_then(iso_to_epoch);

    let email = data
        .get("id_token_email")
        .or_else(|| data.get("email"))
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_string();

    Ok(Session {
        access_token,
        refresh_token,
        expiry,
        email,
    })
}

fn merge_cached_session(keyring: Session) -> Session {
    let Ok(cached) = read_json(&antigravity_cache()) else {
        return keyring;
    };
    merge_session_with_cache(keyring, &cached)
}

fn merge_session_with_cache(keyring: Session, cached: &Value) -> Session {
    let cached_email = cached.get("email").and_then(Value::as_str).unwrap_or("");
    if !keyring.email.is_empty()
        && !cached_email.is_empty()
        && !keyring.email.eq_ignore_ascii_case(cached_email)
    {
        return keyring;
    }
    let Some(cached_token) = cached
        .get("access_token")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
    else {
        return keyring;
    };
    let Some(cached_expiry) = cached
        .get("expiry")
        .and_then(Value::as_str)
        .and_then(iso_to_epoch)
    else {
        return keyring;
    };
    if keyring.expiry.is_some_and(|exp| exp >= cached_expiry) {
        return keyring;
    }
    Session {
        access_token: cached_token.to_string(),
        refresh_token: keyring.refresh_token,
        expiry: Some(cached_expiry),
        email: if keyring.email.is_empty() {
            cached_email.to_string()
        } else {
            keyring.email
        },
    }
}

fn decode_keyring_payload(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim();
    if let Some(encoded) = trimmed.strip_prefix("go-keyring-base64:") {
        let bytes = base64::engine::general_purpose::STANDARD
            .decode(encoded.trim())
            .map_err(|_| "Antigravity keyring base64 decode failed".to_string())?;
        return String::from_utf8(bytes)
            .map_err(|_| "Antigravity keyring entry is not valid UTF-8".to_string());
    }
    Ok(trimmed.to_string())
}

fn session_expiring(session: &Session) -> bool {
    let Some(expiry) = session.expiry else {
        return false;
    };
    expiry <= now_epoch() + REFRESH_BUFFER_SECS
}

fn refresh_session(
    client: &reqwest::blocking::Client,
    current: &Session,
) -> Result<Session, String> {
    if let Some(secret) = antigravity_client_secret() {
        if let Some(refresh_token) = current.refresh_token.as_deref() {
            if let Ok(fresh) = refresh_via_oauth(client, current, refresh_token, &secret) {
                return Ok(fresh);
            }
        }
    }
    refresh_via_cli(current)
}

/// Direct OAuth refresh against Google's token endpoint when the user
/// configured `antigravity_client_secret` (no `agy` subprocess needed).
fn refresh_via_oauth(
    client: &reqwest::blocking::Client,
    current: &Session,
    refresh_token: &str,
    client_secret: &str,
) -> Result<Session, String> {
    let client_id = antigravity_client_id().unwrap_or_else(|| DEFAULT_CLIENT_ID.to_string());
    let response = client
        .post(OAUTH_TOKEN_URL)
        .form(&[
            ("grant_type", "refresh_token"),
            ("refresh_token", refresh_token),
            ("client_id", client_id.as_str()),
            ("client_secret", client_secret),
        ])
        .send()
        .map_err(|err| format!("Antigravity OAuth refresh failed: {err}"))?;
    if !response.status().is_success() {
        return Err(format!(
            "HTTP {} refreshing Antigravity token",
            response.status().as_u16()
        ));
    }
    let body: Value = response
        .json()
        .map_err(|err| format!("Antigravity OAuth refresh returned invalid JSON: {err}"))?;
    let access_token = body
        .get("access_token")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| "Antigravity OAuth refresh returned no access_token".to_string())?
        .to_string();
    let expires_in = body.get("expires_in").and_then(Value::as_i64).unwrap_or(3600);
    let expiry = now_epoch() + expires_in;

    let _ = write_json(
        &antigravity_cache(),
        &json!({
            "access_token": access_token,
            "expiry": epoch_to_iso(expiry as f64),
            "email": current.email,
        }),
    );

    Ok(Session {
        access_token,
        refresh_token: current.refresh_token.clone(),
        expiry: Some(expiry),
        email: current.email.clone(),
    })
}

/// Zero-config fallback: let `agy` refresh its own OAuth token in the OS
/// keyring (`agy models`, then `agy acp --stdio` initialize if the keyring was
/// not updated).
fn refresh_via_cli(current: &Session) -> Result<Session, String> {
    let binary = find_agy().ok_or_else(|| {
        "Antigravity session expired; run `agy` to sign in again".to_string()
    })?;

    let _ = run_agy_models(&binary);
    if let Some(fresh) = read_keyring().and_then(|raw| parse_session(&raw).ok()) {
        if fresh.access_token != current.access_token || !session_expiring(&fresh) {
            return Ok(fresh);
        }
    }

    let _ = run_agy_acp_init(&binary);
    let raw = read_keyring()
        .ok_or_else(|| "Antigravity session missing after refresh".to_string())?;
    let fresh = parse_session(&raw)?;
    if fresh.access_token == current.access_token && session_expiring(&fresh) {
        return Err("Antigravity session expired; run `agy` to sign in again".into());
    }
    Ok(fresh)
}

fn run_agy_models(binary: &PathBuf) -> Result<(), String> {
    let mut cmd = Command::new(binary);
    cmd.arg("models")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    let status = cmd.status().map_err(|err| err.to_string())?;
    if status.success() {
        Ok(())
    } else {
        Err("agy models failed".into())
    }
}

fn run_agy_acp_init(binary: &PathBuf) -> Result<(), String> {
    let mut cmd = Command::new(binary);
    cmd.args(["acp", "--stdio"])
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    let mut child = cmd.spawn().map_err(|err| err.to_string())?;
    if let Some(mut stdin) = child.stdin.take() {
        let _ = stdin.write_all(
            br#"{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":1}}"#,
        );
        let _ = stdin.write_all(b"\n");
    }
    let status = child.wait().map_err(|err| err.to_string())?;
    if status.success() {
        Ok(())
    } else {
        Err("agy acp init failed".into())
    }
}

fn find_agy() -> Option<PathBuf> {
    #[cfg(windows)]
    let names = ["agy.exe", "agy.cmd"];
    #[cfg(not(windows))]
    let names = ["agy"];

    if let Some(path_var) = std::env::var_os("PATH") {
        for dir in std::env::split_paths(&path_var) {
            for name in names {
                let candidate = dir.join(name);
                if candidate.is_file() {
                    return Some(candidate);
                }
            }
        }
    }

    let user = super::config::home();
    #[cfg(windows)]
    {
        let mut candidates = Vec::new();
        if let Some(local_app_data) = std::env::var_os("LOCALAPPDATA") {
            candidates.push(PathBuf::from(local_app_data).join("agy").join("bin").join("agy.exe"));
        }
        candidates.push(user.join("AppData").join("Local").join("agy").join("bin").join("agy.exe"));
        candidates.push(user.join(".local").join("bin").join("agy.exe"));
        candidates.push(
            user.join("AppData")
                .join("Local")
                .join("Programs")
                .join("antigravity")
                .join("agy.exe"),
        );
        candidates.into_iter().find(|path| path.is_file())
    }
    #[cfg(not(windows))]
    {
        let candidates = [
            user.join(".agy").join("bin").join("agy"),
            user.join(".local").join("bin").join("agy"),
            user.join("bin").join("agy"),
            PathBuf::from("/opt/homebrew/bin/agy"),
            PathBuf::from("/usr/local/bin/agy"),
        ];
        candidates.into_iter().find(|path| path.is_file())
    }
}

fn post_json(
    client: &reqwest::blocking::Client,
    url: &str,
    token: &str,
    body: &Value,
) -> Result<Value, String> {
    let response = client
        .post(url)
        .header("Authorization", format!("Bearer {token}"))
        .header("User-Agent", USER_AGENT)
        .json(body)
        .send()
        .map_err(|err| format!("Antigravity request failed: {err}"))?;
    let status = response.status();
    if !status.is_success() {
        return Err(format!("HTTP {} from Antigravity", status.as_u16()));
    }
    response
        .json::<Value>()
        .map_err(|err| format!("Antigravity response was not JSON: {err}"))
}

fn now_epoch() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|elapsed| elapsed.as_secs() as i64)
        .unwrap_or(0)
}

// ---- OS Keyring access (`service = "gemini"`, `user = "antigravity"`) ------

#[cfg(windows)]
fn read_keyring() -> Option<String> {
    use std::ffi::c_void;
    use std::ptr;

    #[repr(C)]
    struct FileTime {
        low: u32,
        high: u32,
    }

    #[repr(C)]
    struct CredentialW {
        flags: u32,
        kind: u32,
        target_name: *mut u16,
        comment: *mut u16,
        last_written: FileTime,
        blob_size: u32,
        blob: *mut u8,
        persist: u32,
        attribute_count: u32,
        attributes: *mut c_void,
        target_alias: *mut u16,
        user_name: *mut u16,
    }

    #[link(name = "advapi32")]
    extern "system" {
        fn CredReadW(
            target_name: *const u16,
            kind: u32,
            flags: u32,
            credential: *mut *mut CredentialW,
        ) -> i32;
        fn CredFree(buffer: *mut c_void);
    }

    const CRED_TYPE_GENERIC: u32 = 1;
    let target: Vec<u16> = "gemini:antigravity\0".encode_utf16().collect();
    let mut cred_ptr: *mut CredentialW = ptr::null_mut();
    let ok = unsafe { CredReadW(target.as_ptr(), CRED_TYPE_GENERIC, 0, &mut cred_ptr) };
    if ok == 0 || cred_ptr.is_null() {
        return None;
    }

    let bytes = unsafe {
        let cred = &*cred_ptr;
        let slice = if cred.blob.is_null() || cred.blob_size == 0 {
            &[]
        } else {
            std::slice::from_raw_parts(cred.blob, cred.blob_size as usize)
        };
        let owned = slice.to_vec();
        CredFree(cred_ptr as *mut c_void);
        owned
    };

    if bytes.is_empty() {
        return None;
    }
    if let Ok(text) = String::from_utf8(bytes.clone()) {
        return Some(text);
    }
    // Fallback for UTF-16LE encoded blobs.
    if bytes.len() % 2 == 0 {
        let units: Vec<u16> = bytes
            .chunks_exact(2)
            .map(|pair| u16::from_le_bytes([pair[0], pair[1]]))
            .collect();
        return String::from_utf16(&units).ok();
    }
    None
}

#[cfg(target_os = "macos")]
fn read_keyring() -> Option<String> {
    let output = Command::new("security")
        .args(["find-generic-password", "-s", "gemini", "-a", "antigravity", "-w"])
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    let text = String::from_utf8(output.stdout).ok()?;
    let trimmed = text.trim();
    (!trimmed.is_empty()).then(|| trimmed.to_string())
}

#[cfg(all(unix, not(target_os = "macos")))]
fn read_keyring() -> Option<String> {
    let output = Command::new("secret-tool")
        .args(["lookup", "service", "gemini", "username", "antigravity"])
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    let text = String::from_utf8(output.stdout).ok()?;
    let trimmed = text.trim();
    (!trimmed.is_empty()).then(|| trimmed.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn parses_nested_token_and_email() {
        let raw = r#"{"token":{"access_token":"tok","refresh_token":"rtok","expiry":"2026-11-30T14:59:52-03:00"},"auth_method":"consumer","id_token_email":"user@example.com"}"#;
        let session = parse_session(raw).expect("valid session");
        assert_eq!(session.access_token, "tok");
        assert_eq!(session.refresh_token.as_deref(), Some("rtok"));
        assert_eq!(session.email, "user@example.com");
        assert!(session.expiry.is_some());
    }

    #[test]
    fn prefers_newer_cached_token_for_same_account() {
        let keyring = Session {
            access_token: "old".into(),
            refresh_token: Some("rtok".into()),
            expiry: Some(1_700_000_000),
            email: "user@example.com".into(),
        };
        let cache = json!({
            "access_token": "fresh",
            "expiry": "2026-12-01T00:00:00Z",
            "email": "user@example.com",
        });
        let merged = merge_session_with_cache(keyring, &cache);
        assert_eq!(merged.access_token, "fresh");
        assert_eq!(merged.refresh_token.as_deref(), Some("rtok"));

        let other_user = json!({
            "access_token": "wrong",
            "expiry": "2026-12-01T00:00:00Z",
            "email": "other@example.com",
        });
        let kept = merge_session_with_cache(
            Session {
                access_token: "old".into(),
                refresh_token: None,
                expiry: Some(1_700_000_000),
                email: "user@example.com".into(),
            },
            &other_user,
        );
        assert_eq!(kept.access_token, "old");
    }

    #[test]
    fn decodes_go_keyring_base64_payload() {
        let inner = r#"{"token":{"access_token":"abc"},"id_token_email":"a@b.com"}"#;
        let encoded = format!(
            "go-keyring-base64:{}",
            base64::engine::general_purpose::STANDARD.encode(inner)
        );
        let session = parse_session(&encoded).expect("decoded session");
        assert_eq!(session.access_token, "abc");
        assert_eq!(session.email, "a@b.com");
    }

    #[test]
    fn keeps_only_gemini_session_and_weekly_from_summary() {
        let summary = json!({
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        { "bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 0.85, "resetTime": "2026-12-07T16:55:20Z" },
                        { "bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.4, "resetTime": "2026-11-30T21:55:20Z" }
                    ]
                },
                {
                    "displayName": "Claude and GPT models",
                    "buckets": [
                        { "bucketId": "3p-weekly", "window": "weekly", "remainingFraction": 1.0 },
                        { "bucketId": "3p-5h", "window": "5h", "remainingFraction": 0.5, "resetTime": "2026-11-30T22:00:00Z" }
                    ]
                }
            ]
        });

        let provider = build_provider("user@example.com", "Google AI Pro", Some(&summary), None, false);
        assert_eq!(provider.name, "Antigravity");
        assert_eq!(provider.plan, "Google AI Pro");
        assert_eq!(provider.email, "user@example.com");
        assert_eq!(provider.meters.len(), 2);

        assert_eq!(provider.meters[0].label, "Session");
        assert_eq!(provider.meters[0].percent, Some(60.0));
        assert_eq!(provider.meters[0].reset_at.as_deref(), Some("2026-11-30T21:55:20Z"));

        assert_eq!(provider.meters[1].label, "Weekly");
        assert_eq!(provider.meters[1].percent, Some(15.0));
        assert_eq!(provider.meters[1].reset_at.as_deref(), Some("2026-12-07T16:55:20Z"));

        let with_3p = build_provider("user@example.com", "Google AI Pro", Some(&summary), None, true);
        assert_eq!(with_3p.meters.len(), 4);
        assert_eq!(with_3p.meters[2].label, "Claude/GPT 5h");
        assert_eq!(with_3p.meters[2].percent, Some(50.0));
        assert_eq!(with_3p.meters[3].label, "Claude/GPT Weekly");
        assert_eq!(with_3p.meters[3].percent, Some(0.0));
        assert_eq!(with_3p.meters[3].reset_at, None);
    }

    #[test]
    fn falls_back_to_models_when_summary_omits_gemini() {
        let summary = json!({
            "groups": [{
                "displayName": "Claude and GPT models",
                "buckets": [
                    { "bucketId": "3p-5h", "window": "5h", "remainingFraction": 1.0 }
                ]
            }]
        });
        let models = json!({
            "models": {
                "gemini-4-hydrogen-sonar": {
                    "quotaInfo": { "remainingFraction": 0.75, "resetTime": "2026-11-30T21:55:20Z" }
                }
            }
        });

        let provider = build_provider("user@example.com", "Google AI Pro", Some(&summary), Some(&models), false);
        assert_eq!(provider.meters.len(), 1);
        assert_eq!(provider.meters[0].label, "Session");
        assert_eq!(provider.meters[0].percent, Some(25.0));
    }

    #[test]
    fn missing_remaining_fraction_counts_as_depleted() {
        let models = json!({
            "models": {
                "gemini-3-flash": {
                    "quotaInfo": { "resetTime": "2026-11-30T21:55:20Z" }
                }
            }
        });
        let provider = build_provider("u@e.com", "Antigravity", None, Some(&models), false);
        assert_eq!(provider.meters.len(), 1);
        assert_eq!(provider.meters[0].label, "Session");
        assert_eq!(provider.meters[0].percent, Some(100.0));
        assert_eq!(provider.meters[0].reset_at.as_deref(), Some("2026-11-30T21:55:20Z"));
    }
}
