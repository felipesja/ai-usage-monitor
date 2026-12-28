//! Cursor Business limits. Two methods in `cursor.json`: `admin_key` (team
//! admin API) or `cli_session` (the local `cursor-agent` login, read against
//! the internal dashboard endpoints, which may break if Cursor changes them).
//! Port of `collect_cursor`.

use std::path::Path;

use base64::Engine;
use serde_json::{json, Value};

use super::config::{cursor_config, read_json};
use super::date::next_month_iso;
use super::{Meter, Provider};

pub fn collect() -> Provider {
    let path = cursor_config();
    if !path.exists() {
        return Provider::with_error(
            "Cursor",
            "Business",
            "set it up with: ai-usage cursor-cli or cursor-admin".into(),
        );
    }
    match read_json(&path).and_then(|config| run(&config)) {
        Ok(provider) => provider,
        Err(err) => Provider::with_error("Cursor", "Business", err),
    }
}

fn run(config: &Value) -> Result<Provider, String> {
    match config.get("method").and_then(Value::as_str) {
        Some("admin_key") => by_admin_key(config),
        // Includes configs left by the retired `dashboard_cookie` method.
        _ => by_session(&cli_sessions()),
    }
}

/// A `cursor-agent` login. Its token lasts ~60 days and the CLI renews it; the
/// dashboard accepts it as a session cookie.
pub struct CliSession {
    token: String,
    user: String,
    issued: i64,
}

impl CliSession {
    fn parse(auth: &Value, now: i64) -> Option<Self> {
        let token = auth.get("accessToken")?.as_str()?;
        let claims = jwt_claims(token)?;
        if claims.get("exp").and_then(claim_epoch).is_some_and(|exp| exp <= now) {
            return None;
        }
        Some(Self {
            token: token.to_string(),
            user: claim_user(&claims)?,
            issued: claims.get("time").and_then(claim_epoch).unwrap_or(0),
        })
    }

    fn cookie(&self) -> String {
        format!("{}%3A%3A{}", self.user, self.token)
    }
}

fn jwt_claims(token: &str) -> Option<Value> {
    let payload = token.split('.').nth(1)?.trim_end_matches('=');
    let bytes = base64::engine::general_purpose::URL_SAFE_NO_PAD.decode(payload).ok()?;
    serde_json::from_slice(&bytes).ok()
}

/// Epoch claims come as a number (`exp`) or as a string (`time`).
fn claim_epoch(value: &Value) -> Option<i64> {
    value.as_i64().or_else(|| value.as_str()?.parse().ok())
}

/// `sub` is `<identity provider>|<user id>`.
fn claim_user(claims: &Value) -> Option<String> {
    let user = claims.get("sub")?.as_str()?.rsplit('|').next()?;
    (!user.is_empty()).then(|| user.to_string())
}

/// Unexpired `cursor-agent` logins on this machine, newest first. Read-only:
/// the CLI owns the refresh.
pub fn cli_sessions() -> Vec<CliSession> {
    let mut found: Vec<Value> = Vec::new();
    for home in super::machine_homes() {
        found.extend(read_json(&home.join(".config/cursor/auth.json")).ok());
        let roaming = home.join("AppData/Roaming/Cursor");
        found.extend(read_json(&roaming.join("auth.json")).ok());
        found.extend(read_protected(&roaming.join("auth.dpapi")));
    }
    let now = now_epoch();
    let mut sessions: Vec<CliSession> =
        found.iter().filter_map(|auth| CliSession::parse(auth, now)).collect();
    sessions.sort_by_key(|session| std::cmp::Reverse(session.issued));
    sessions
}

/// On Windows the CLI wraps its auth JSON as `{"version":1,"dpapi":"<base64>"}`,
/// which only the same Windows user can open.
#[cfg(windows)]
fn read_protected(path: &Path) -> Option<Value> {
    use std::ffi::c_void;
    use std::ptr;

    #[repr(C)]
    struct DataBlob {
        len: u32,
        data: *mut u8,
    }
    #[link(name = "crypt32")]
    extern "system" {
        fn CryptUnprotectData(
            input: *const DataBlob,
            description: *mut *mut u16,
            entropy: *const DataBlob,
            reserved: *mut c_void,
            prompt: *mut c_void,
            flags: u32,
            output: *mut DataBlob,
        ) -> i32;
    }
    #[link(name = "kernel32")]
    extern "system" {
        fn LocalFree(memory: *mut c_void) -> *mut c_void;
    }
    const CRYPTPROTECT_UI_FORBIDDEN: u32 = 1;

    let wrapper = read_json(path).ok()?;
    let mut sealed = base64::engine::general_purpose::STANDARD
        .decode(wrapper.get("dpapi")?.as_str()?)
        .ok()?;
    let input = DataBlob { len: sealed.len() as u32, data: sealed.as_mut_ptr() };
    let mut output = DataBlob { len: 0, data: ptr::null_mut() };
    // SAFETY: `input` points into `sealed`, which outlives the call; on success
    // the API hands back a LocalAlloc buffer of `output.len` bytes, copied here
    // and freed once.
    unsafe {
        let ok = CryptUnprotectData(
            &input,
            ptr::null_mut(),
            ptr::null(),
            ptr::null_mut(),
            ptr::null_mut(),
            CRYPTPROTECT_UI_FORBIDDEN,
            &mut output,
        );
        if ok == 0 || output.data.is_null() {
            return None;
        }
        let plain = std::slice::from_raw_parts(output.data, output.len as usize).to_vec();
        LocalFree(output.data.cast());
        serde_json::from_slice(&plain).ok()
    }
}

#[cfg(not(windows))]
fn read_protected(_path: &Path) -> Option<Value> {
    None
}

/// `None` when Cursor rejects the session, so the caller can try the next one.
fn fetch_summary(client: &reqwest::blocking::Client, cookie: &str) -> Result<Option<Value>, String> {
    let response = client
        .get("https://cursor.com/api/usage-summary")
        .header("Cookie", cookie)
        .header("User-Agent", "ai-usage-monitor")
        .send()
        .map_err(|err| err.to_string())?;
    if response.status() == reqwest::StatusCode::UNAUTHORIZED {
        return Ok(None);
    }
    response
        .error_for_status()
        .map_err(|err| err.to_string())?
        .json()
        .map(Some)
        .map_err(|err| err.to_string())
}

fn by_session(sessions: &[CliSession]) -> Result<Provider, String> {
    let client = super::http_client()?;
    let mut accepted = None;
    for session in sessions {
        let cookie = format!("WorkosCursorSessionToken={}", session.cookie());
        if let Some(data) = fetch_summary(&client, &cookie)? {
            accepted = Some((cookie, data));
            break;
        }
    }
    let (cookie, data) = accepted.ok_or("no valid Cursor CLI session; run: cursor-agent login")?;

    let email = client
        .get("https://cursor.com/api/auth/me")
        .header("Cookie", &cookie)
        .header("User-Agent", "ai-usage-monitor")
        .send()
        .ok()
        .and_then(|response| response.json::<Value>().ok())
        .and_then(|me| me.get("email").and_then(Value::as_str).map(str::to_string))
        .unwrap_or_default();

    let membership = title_case(data.get("membershipType").and_then(Value::as_str).unwrap_or("Team"));
    let mut provider = Provider::new("Cursor", "Business", &membership, &email);

    // Team/enterprise seats report a plain `overall` (used/limit in cents)
    // instead of the consumer `plan` block.
    let plan = data
        .get("individualUsage")
        .and_then(|usage| usage.get("plan").or_else(|| usage.get("overall")))
        .cloned()
        .unwrap_or(Value::Null);
    let (used, total, included) = plan_usage(&plan);
    let percent = if total > 0.0 { Some(used * 100.0 / total) } else { None };

    let billing_end = data.get("billingCycleEnd").and_then(Value::as_str).map(str::to_string);
    let usage_meter = Meter::new("Usage", percent, billing_end.clone());
    provider.meters.push(usage_meter);

    if used - included > 0.0 {
        provider.details.push(format!("Extra usage: {}", display_money(used - included)));
    }

    if let Some(auto) = plan.get("autoPercentUsed").and_then(Value::as_f64) {
        if auto != 0.0 {
            provider.meters.push(Meter::new("Auto usage", Some(auto), billing_end));
        }
    }
    let demand = data
        .get("individualUsage")
        .and_then(|usage| usage.get("onDemand"))
        .cloned()
        .unwrap_or(Value::Null);
    if demand.get("enabled").and_then(Value::as_bool).unwrap_or(false) {
        let used = demand.get("used").and_then(Value::as_f64).unwrap_or(0.0) / 100.0;
        provider.details.push(format!("On demand: ${used:.2}"));
    }
    Ok(provider)
}

fn by_admin_key(config: &Value) -> Result<Provider, String> {
    let key = config
        .get("admin_key")
        .and_then(Value::as_str)
        .ok_or("cursor.json has no admin_key")?;
    let email = config.get("email").and_then(Value::as_str).unwrap_or("");
    let auth = base64::engine::general_purpose::STANDARD.encode(format!("{key}:"));

    let data: Value = super::http_client()?
        .post("https://api.cursor.com/teams/spend")
        .header("Authorization", format!("Basic {auth}"))
        .header("Accept", "application/json")
        .json(&json!({"searchTerm": email, "page": 1, "pageSize": 10}))
        .send()
        .map_err(|err| err.to_string())?
        .error_for_status()
        .map_err(|err| err.to_string())?
        .json()
        .map_err(|err| err.to_string())?;

    let members = data
        .get("teamMemberSpend")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let member = members
        .iter()
        .find(|item| {
            item.get("email")
                .and_then(Value::as_str)
                .is_some_and(|value| value.eq_ignore_ascii_case(email))
        })
        .or_else(|| members.first())
        .ok_or("user not found in the team response")?;

    let reset = data
        .get("subscriptionCycleStart")
        .and_then(Value::as_f64)
        .map(next_month_iso);
    let mut provider = Provider::new("Cursor", "Business", "Team", email);
    for (key_name, label) in [("totalPercentUsed", "Total usage"), ("autoPercentUsed", "Auto")] {
        if let Some(percent) = member.get(key_name).and_then(Value::as_f64) {
            provider.meters.push(Meter::new(label, Some(percent), reset.clone()));
        }
    }
    let spent = member.get("spendCents").and_then(Value::as_f64).unwrap_or(0.0) / 100.0;
    let limit = member
        .get("monthlyLimitDollars")
        .or_else(|| member.get("hardLimitOverrideDollars"))
        .and_then(Value::as_f64);
    provider.details.push(match limit {
        Some(value) => format!("Spend: ${spent:.2} / ${value:.2}"),
        None => format!("Spend: ${spent:.2}"),
    });
    Ok(provider)
}

/// Cursor's `plan.used`/`limit` saturate at the included allowance, so an
/// account with bonus credits sits at a permanent 100%. `breakdown` carries the
/// real balance (included + bonus) and `totalPercentUsed` the real share of it.
/// Returns (used_cents, total_cents, included_cents); falls back to the plain
/// used/limit pair when the payload has no breakdown.
fn plan_usage(plan: &Value) -> (f64, f64, f64) {
    let breakdown = plan.get("breakdown");
    let included = breakdown
        .and_then(|value| value.get("included"))
        .and_then(Value::as_f64)
        .or_else(|| plan.get("limit").and_then(Value::as_f64))
        .unwrap_or(0.0);
    let total = breakdown
        .and_then(|value| value.get("total"))
        .and_then(Value::as_f64)
        .unwrap_or(included);
    let percent = plan.get("totalPercentUsed").and_then(Value::as_f64);
    let used = match percent {
        Some(percent) if total > 0.0 => percent / 100.0 * total,
        _ => plan.get("used").and_then(Value::as_f64).unwrap_or(0.0),
    };
    (used.min(total), total, included)
}

/// Cursor's included-usage values are USD cents.
fn display_money(cents: f64) -> String {
    let formatted = if cents.fract() == 0.0 && cents % 100.0 == 0.0 {
        format!("${:.0}", cents / 100.0)
    } else {
        format!("${:.2}", cents / 100.0)
    };
    formatted
}

fn now_epoch() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|value| value.as_secs() as i64)
        .unwrap_or(0)
}

#[cfg(test)]
mod tests {
    use super::{display_money, plan_usage, CliSession};
    use base64::Engine;
    use serde_json::json;

    fn token(user: &str, exp: i64) -> String {
        let claims = json!({ "sub": format!("auth0|{user}"), "exp": exp, "time": "100" });
        let body = base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(claims.to_string());
        format!("header.{body}.signature")
    }

    fn session(user: &str, exp: i64) -> Option<CliSession> {
        CliSession::parse(&json!({ "accessToken": token(user, exp) }), 1_000)
    }

    #[test]
    fn ignores_expired_or_tokenless_cli_sessions() {
        assert!(session("user_a", 999).is_none());
        assert!(CliSession::parse(&json!({ "storedIn": "os-secret-store" }), 1_000).is_none());
        assert_eq!(session("user_a", 2_000).unwrap().issued, 100);
    }

    #[test]
    fn builds_the_session_cookie_from_the_user_id() {
        let expected = format!("user_a%3A%3A{}", token("user_a", 2_000));
        assert_eq!(session("user_a", 2_000).unwrap().cookie(), expected);
    }

    #[test]
    fn formats_included_usage_cents_as_dollars() {
        assert_eq!(display_money(35.0), "$0.35");
        assert_eq!(display_money(2_000.0), "$20");
    }

    #[test]
    fn scales_the_real_balance_by_the_total_percent_used() {
        let plan = json!({
            "used": 2000,
            "limit": 2000,
            "remaining": 0,
            "breakdown": { "included": 2000, "bonus": 5252, "total": 7252 },
            "autoPercentUsed": 0,
            "apiPercentUsed": 90.65,
            "totalPercentUsed": 90.65
        });
        let (used, total, included) = plan_usage(&plan);
        assert!((used - 6_573.938).abs() < 0.01, "used = {used}");
        assert!((total - 7_252.0).abs() < 0.01, "total = {total}");
        assert!((included - 2_000.0).abs() < 0.01, "included = {included}");
    }

    #[test]
    fn falls_back_to_used_and_limit_without_a_breakdown() {
        let plan = json!({ "used": 1234, "limit": 2000 });
        let (used, total, included) = plan_usage(&plan);
        assert!((used - 1_234.0).abs() < 0.01, "used = {used}");
        assert!((total - 2_000.0).abs() < 0.01, "total = {total}");
        assert!((included - 2_000.0).abs() < 0.01, "included = {included}");
    }
}

fn title_case(value: &str) -> String {
    let mut chars = value.chars();
    match chars.next() {
        Some(first) => first.to_uppercase().collect::<String>() + &chars.as_str().to_lowercase(),
        None => String::new(),
    }
}
