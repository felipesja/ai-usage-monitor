//! Collects the limits of a Claude account from a profile stored at
//! `~/.config/ai-usage-monitor/claude/<name>/.credentials.json`, refreshing the
//! OAuth token when needed. Port of `collect_claude`/`refresh_claude`.

use std::fs;
use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{json, Value};

use super::config::{read_json, write_json};
use super::{Meter, Provider};

const USAGE_URL: &str = "https://api.anthropic.com/api/oauth/usage";
const PROFILE_URL: &str = "https://api.anthropic.com/api/oauth/profile";
const TOKEN_URL: &str = "https://platform.claude.com/v1/oauth/token";
/// A login has a fixed lifetime: refreshing renews the access token, not the
/// session, so sooner or later only a new sign-in helps.
const LOGIN_EXPIRED: &str = "login expired: open Claude Code and sign in if asked";
const CLIENT_ID: &str = "9d1c250a-e61b-44d9-88ed-5944d1962f5e";

fn now_ms() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|delta| delta.as_millis() as f64)
        .unwrap_or(0.0)
}

pub fn collect(profile_dir: &Path) -> Provider {
    let name = profile_name(profile_dir);
    match run(profile_dir, &name) {
        Ok(provider) => provider,
        Err(err) => Provider::with_error("Claude", &name, err),
    }
}

fn profile_name(profile_dir: &Path) -> String {
    profile_dir
        .file_name()
        .and_then(|name| name.to_str())
        .unwrap_or("claude")
        .to_string()
}

fn run(profile_dir: &Path, name: &str) -> Result<Provider, String> {
    let path = profile_dir.join(".credentials.json");
    let mut data = read_json(&path)?;
    if let Err(err) = refresh(&path, &mut data) {
        data = borrow_cli_session(&data).ok_or(err)?;
    }

    let oauth = data
        .get("claudeAiOauth")
        .ok_or("the file does not contain a Claude OAuth session")?;
    let token = oauth
        .get("accessToken")
        .and_then(Value::as_str)
        .ok_or("credential has no accessToken")?
        .to_string();
    let plan = title_case(oauth.get("subscriptionType").and_then(Value::as_str).unwrap_or(""));

    let client = super::http_client()?;
    let usage = get_json(&client, USAGE_URL, &token)?;
    let email = get_json(&client, PROFILE_URL, &token)
        .ok()
        .and_then(|profile| {
            profile
                .get("account")
                .and_then(|account| account.get("email"))
                .and_then(Value::as_str)
                .map(str::to_string)
        })
        .unwrap_or_default();

    let mut provider = Provider::new("Claude", name, &plan, &email);
    for (key, label) in [
        ("five_hour", "Session"),
        ("seven_day", "Weekly"),
        ("seven_day_sonnet", "Weekly Sonnet"),
    ] {
        if let Some(block) = usage.get(key) {
            if !block.is_null() {
                let percent = block.get("utilization").and_then(Value::as_f64).unwrap_or(0.0);
                let reset_at = block.get("resets_at").and_then(Value::as_str).map(str::to_string);
                provider.meters.push(Meter::new(label, Some(percent), reset_at));
            }
        }
    }
    if let Some(detail) = usage.get("extra_usage").and_then(extra_usage_detail) {
        provider.details.push(detail);
    }
    Ok(provider)
}

/// One line describing the extra-usage credits, or `None` when there are none.
///
/// `utilization` only comes filled in when the account has a monthly cap — with
/// pay-as-you-go credits it is null, so the amount spent (`used_credits`, in
/// minor units) is the field that always carries meaning. Credits already spent
/// keep showing after the account turns extra usage off (or has it capped),
/// flagged with `off`. Mirrors `extra_usage_detail` in `usage_monitor.py`.
fn extra_usage_detail(extra: &Value) -> Option<String> {
    let used = extra.get("used_credits").and_then(Value::as_f64)?;
    let enabled = extra.get("is_enabled").and_then(Value::as_bool).unwrap_or(false);
    if !enabled && used <= 0.0 {
        return None;
    }
    let places = extra.get("decimal_places").and_then(Value::as_u64).unwrap_or(0) as usize;
    let currency = extra.get("currency").and_then(Value::as_str).unwrap_or("");
    let mut text = format!("Extra usage: {}", money(used, currency, places));
    if let Some(limit) = extra
        .get("monthly_limit")
        .and_then(Value::as_f64)
        .filter(|value| *value > 0.0)
    {
        let percent = extra
            .get("utilization")
            .and_then(Value::as_f64)
            .unwrap_or(used / limit * 100.0);
        text = format!("{text} / {} ({percent:.0}%)", money(limit, currency, places));
    }
    if !enabled {
        text.push_str(" · off");
    }
    Some(text)
}

/// Minor units (`used_credits`, `monthly_limit`) as a readable amount.
fn money(minor: f64, currency: &str, places: usize) -> String {
    let symbol = match currency.to_uppercase().as_str() {
        "USD" => "$".to_string(),
        "BRL" => "R$".to_string(),
        "EUR" => "€".to_string(),
        "GBP" => "£".to_string(),
        "" => String::new(),
        other => format!("{other} "),
    };
    let value = minor / 10f64.powi(places as i32);
    format!("{symbol}{value:.places$}")
}

fn oauth_str<'a>(data: &'a Value, key: &str) -> Option<&'a str> {
    data.get("claudeAiOauth")?.get(key)?.as_str().filter(|value| !value.is_empty())
}

/// Whether two credentials belong to the same account, compared offline.
/// Credentials without an `accountUuid` never match.
pub(crate) fn same_account(a: &Value, b: &Value) -> bool {
    let uuid = oauth_str(a, "accountUuid");
    uuid.is_some() && uuid == oauth_str(b, "accountUuid")
}

/// The CLI's own session for the same account, for when the stored login can no
/// longer be refreshed. Read-only: its access token is used as is and never
/// refreshed or stored, since rotating the token could sign the CLI out.
fn borrow_cli_session(stored: &Value) -> Option<Value> {
    let mut sessions = Vec::new();
    for home in super::machine_homes() {
        let Ok(entries) = fs::read_dir(&home) else { continue };
        for entry in entries.flatten() {
            if entry.file_name().to_string_lossy().starts_with(".claude") {
                sessions.extend(read_json(&entry.path().join(".credentials.json")));
            }
        }
    }
    pick_session(stored, sessions, now_ms())
}

/// The longest-lived unexpired session of the stored account. Quotas are per
/// organization, so a session in a different one does not qualify.
fn pick_session(stored: &Value, sessions: Vec<Value>, now: f64) -> Option<Value> {
    let expires_at = |data: &Value| data["claudeAiOauth"]["expiresAt"].as_f64().unwrap_or(0.0);
    let org = oauth_str(stored, "organizationUuid");
    sessions
        .into_iter()
        .filter(|data| same_account(stored, data) && oauth_str(data, "organizationUuid") == org)
        .filter(|data| oauth_str(data, "accessToken").is_some() && expires_at(data) > now)
        .max_by(|a, b| expires_at(a).total_cmp(&expires_at(b)))
}

/// Refresh-if-needed plus account identity (email, plan) for the credential at
/// `path`, without collecting usage. Used by the accounts UI registration.
pub(crate) fn identify(path: &Path) -> Result<(String, String), String> {
    let mut data = read_json(path)?;
    refresh(path, &mut data)?;
    let oauth = data
        .get("claudeAiOauth")
        .ok_or("the file does not contain a Claude OAuth session")?;
    let token = oauth
        .get("accessToken")
        .and_then(Value::as_str)
        .ok_or("credential has no accessToken")?
        .to_string();
    let plan = title_case(oauth.get("subscriptionType").and_then(Value::as_str).unwrap_or(""));
    let client = super::http_client()?;
    let email = get_json(&client, PROFILE_URL, &token)?
        .get("account")
        .and_then(|account| account.get("email"))
        .and_then(Value::as_str)
        .map(str::to_string)
        .ok_or("the profile response has no email")?;
    Ok((email, plan))
}

/// Refreshes the access token if it expires in under 2 min; writes it back.
fn refresh(path: &Path, data: &mut Value) -> Result<(), String> {
    let (refresh_token, scopes) = {
        let oauth = data
            .get("claudeAiOauth")
            .ok_or("the file does not contain a Claude OAuth session")?;
        let expires_at = oauth.get("expiresAt").and_then(Value::as_f64).unwrap_or(0.0);
        if expires_at > now_ms() + 120_000.0 {
            return Ok(());
        }
        if oauth
            .get("refreshTokenExpiresAt")
            .and_then(Value::as_f64)
            .is_some_and(|expires| expires > 0.0 && expires <= now_ms())
        {
            return Err(LOGIN_EXPIRED.into());
        }
        let refresh_token = oauth
            .get("refreshToken")
            .and_then(Value::as_str)
            .ok_or("credential has no refreshToken")?
            .to_string();
        let scopes = oauth
            .get("scopes")
            .and_then(Value::as_array)
            .map(|items| {
                items
                    .iter()
                    .filter_map(Value::as_str)
                    .collect::<Vec<_>>()
                    .join(" ")
            })
            .unwrap_or_default();
        (refresh_token, scopes)
    };

    let client = super::http_client()?;
    let response = client
        .post(TOKEN_URL)
        .header("User-Agent", "claude-code/2")
        .header("Accept", "application/json")
        .json(&json!({
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": CLIENT_ID,
            "scope": scopes,
        }))
        .send()
        .map_err(|err| err.to_string())?;
    if matches!(response.status().as_u16(), 400 | 401) {
        return Err(LOGIN_EXPIRED.into());
    }
    let response: Value = response
        .error_for_status()
        .map_err(|err| err.to_string())?
        .json()
        .map_err(|err| err.to_string())?;

    let oauth = data
        .get_mut("claudeAiOauth")
        .and_then(Value::as_object_mut)
        .ok_or("invalid claudeAiOauth")?;
    if let Some(access) = response.get("access_token").and_then(Value::as_str) {
        oauth.insert("accessToken".into(), json!(access));
    }
    if let Some(refresh) = response.get("refresh_token").and_then(Value::as_str) {
        oauth.insert("refreshToken".into(), json!(refresh));
    }
    let expires_in = response.get("expires_in").and_then(Value::as_f64).unwrap_or(28_800.0);
    oauth.insert("expiresAt".into(), json!(now_ms() + expires_in * 1000.0));
    if let Some(refresh_expires) = response.get("refresh_token_expires_in").and_then(Value::as_f64) {
        oauth.insert("refreshTokenExpiresAt".into(), json!(now_ms() + refresh_expires * 1000.0));
    }
    if let Some(scope) = response.get("scope").and_then(Value::as_str) {
        oauth.insert("scopes".into(), json!(scope.split(' ').collect::<Vec<_>>()));
    }
    write_json(path, data)
}

fn get_json(client: &reqwest::blocking::Client, url: &str, token: &str) -> Result<Value, String> {
    client
        .get(url)
        .header("Authorization", format!("Bearer {token}"))
        .header("anthropic-beta", "oauth-2025-04-20")
        .header("User-Agent", "claude-code/2")
        .header("Accept", "application/json")
        .send()
        .map_err(|err| err.to_string())?
        .error_for_status()
        .map_err(|err| err.to_string())?
        .json()
        .map_err(|err| err.to_string())
}

/// Equivalent to Python's `str.title()` for short plan strings.
fn title_case(value: &str) -> String {
    value
        .split_whitespace()
        .map(|word| {
            let mut chars = word.chars();
            match chars.next() {
                Some(first) => first.to_uppercase().collect::<String>() + &chars.as_str().to_lowercase(),
                None => String::new(),
            }
        })
        .collect::<Vec<_>>()
        .join(" ")
}

#[cfg(test)]
mod tests {
    use super::*;

    fn session(account: &str, org: &str, token: &str, expires_at: f64) -> Value {
        json!({"claudeAiOauth": {
            "accountUuid": account,
            "organizationUuid": org,
            "accessToken": token,
            "expiresAt": expires_at,
        }})
    }

    #[test]
    fn borrows_the_longest_lived_session_of_the_same_account_and_org() {
        let stored = session("a", "o", "old", 1.0);
        let picked = pick_session(
            &stored,
            vec![
                session("a", "o", "short", 200.0),
                session("a", "o", "long", 300.0),
                session("b", "o", "other-account", 900.0),
                session("a", "p", "other-org", 900.0),
            ],
            100.0,
        );
        assert_eq!(picked.as_ref().and_then(|s| oauth_str(s, "accessToken")), Some("long"));
    }

    #[test]
    fn never_borrows_expired_or_unidentified_sessions() {
        let stored = session("a", "o", "old", 1.0);
        assert!(pick_session(&stored, vec![session("a", "o", "x", 50.0)], 100.0).is_none());
        let unknown = session("", "o", "old", 1.0);
        assert!(pick_session(&unknown, vec![session("", "o", "x", 200.0)], 100.0).is_none());
    }
}
