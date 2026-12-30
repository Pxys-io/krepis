//! Whether a plan has room for a request. A small file says for each plan how things stand. It is read for each request. A task may
//! begin while its plan is open. Once let in it goes on while the plan is closed, until the plan is full.
//!
//! Which tasks were let in is only in memory. So a restart while a plan is closed ends its tasks, and their callers go on elsewhere.

use axum::{
    extract::{Request, State},
    http::{HeaderMap, StatusCode},
    middleware::Next,
    response::{IntoResponse, Response},
};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    fs::read,
    path::PathBuf,
    sync::{Arc, Mutex},
    time::{SystemTime, UNIX_EPOCH},
};

/// In seconds. A task that has asked for nothing in so long is over.
const OVER: u64 = 60 * 60;
/// By which Claude Code and Codex name a session. All parts of one task have the same.
const SESSION: [&str; 2] = ["x-claude-code-session-id", "session-id"];

/// Each time is in seconds since 1970.
#[derive(Deserialize)]
struct Standing {
    opens_at: u64,
    /// From then on this says nothing any more.
    until: u64,
    full: bool,
}

#[derive(Debug, PartialEq)]
enum No {
    /// It opens again then.
    Closed(u64),
    Unknown,
}

pub struct Limits {
    plans: PathBuf,
    /// Each task that was let in: its plan, caller and session, and when it last asked.
    tasks: Mutex<BTreeMap<[String; 3], u64>>,
}

impl Limits {
    pub fn new(plans: PathBuf) -> Self {
        Self {
            plans,
            tasks: Mutex::default(),
        }
    }

    fn refuses(&self, plan: &str, caller: &str, headers: &HeaderMap, now: u64) -> Option<No> {
        let standing = self.standing(plan).filter(|standing| now < standing.until);
        let session = SESSION.iter().find_map(|name| headers.get(*name)?.to_str().ok());
        let task = session.map(|session| [plan, caller, session].map(String::from));
        let mut tasks = self.tasks.lock().unwrap_or_else(|broken| broken.into_inner());
        tasks.retain(|_, asked| now < *asked + OVER);
        match standing {
            Some(Standing {
                full: true, opens_at, ..
            }) => {
                tasks.retain(|[of, ..], _| of != plan);
                return Some(No::Closed(opens_at));
            }
            _ if task.as_ref().is_some_and(|task| tasks.contains_key(task)) => {}
            Some(Standing { opens_at, .. }) if now < opens_at => return Some(No::Closed(opens_at)),
            Some(_) => {}
            None => return Some(No::Unknown),
        }
        tasks.extend(task.map(|task| (task, now)));
        None
    }

    fn standing(&self, plan: &str) -> Option<Standing> {
        let mut plans: BTreeMap<String, Standing> = serde_json::from_slice(&read(&self.plans).ok()?).ok()?;
        plans.remove(plan)
    }
}

/// Asked after the scan, so that only a request that leaves lets its task in. agentgateway sets both names; without a plan the call is
/// paid by key.
pub async fn check(State(limits): State<Arc<Limits>>, request: Request, next: Next) -> Response {
    let headers = request.headers().clone();
    let scanned = next.run(request).await;
    let says = |name| {
        headers
            .get(name)
            .and_then(|value| value.to_str().ok())
            .unwrap_or_default()
    };
    let (plan, caller) = (says("krepis-plan"), says("krepis-caller"));
    if plan.is_empty() || !scanned.status().is_success() {
        return scanned;
    }
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |now| now.as_secs());
    let Some(no) = limits.refuses(plan, caller, &headers, now) else {
        return scanned;
    };
    println!(
        "{}",
        json!({"step": "limited", "caller": caller, "plan": plan, "why": format!("{no:?}")})
    );
    // The words and fields by which Claude Code, Codex and krepis know a plan at its limit.
    let answer = |kind, why, at: Option<u64>| {
        let error = json!({"type": kind, "message": why, "resets_at": at.map_or(Value::Null, Value::from)});
        (
            [("content-type", "application/json")],
            json!({"type": "error", "error": error}).to_string(),
        )
    };
    match no {
        No::Closed(at) => {
            let limit = [
                ("anthropic-ratelimit-unified-status", "rejected".to_string()),
                ("anthropic-ratelimit-unified-reset", at.to_string()),
                ("x-should-retry", "false".to_string()),
            ];
            let answer = answer("usage_limit_reached", "Claude AI usage limit reached", Some(at));
            (StatusCode::TOO_MANY_REQUESTS, limit, answer).into_response()
        }
        No::Unknown => {
            let answer = answer("api_error", "the use of the plan can't be told", None);
            (StatusCode::SERVICE_UNAVAILABLE, [("x-should-retry", "true")], answer).into_response()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::http::HeaderName;

    #[test]
    fn a_task_begins_on_a_closed_plan_or_one_that_was_let_in_stops() {
        let file = std::env::temp_dir().join(format!("limit-{}.json", std::process::id()));
        let limits = Limits::new(file.clone());
        let says = |text: &str| std::fs::write(&file, format!(r#"{{"plan": {text}}}"#)).unwrap();
        let ask = |now, header: &'static str, session: &str| {
            let headers = HeaderMap::from_iter([(HeaderName::from_static(header), session.parse().unwrap())]);
            limits.refuses("plan", "caller", &headers, now)
        };
        let (claude, codex, closed) = (SESSION[0], SESSION[1], Some(No::Closed(5000)));
        says(r#"{"opens_at": 0, "until": 9000, "full": false}"#);
        for (header, session) in [(claude, "a"), (codex, "b"), ("no-session", "c")] {
            assert_eq!(ask(1000, header, session), None);
        }
        says(r#"{"opens_at": 5000, "until": 9000, "full": false}"#);
        assert_eq!(ask(4000, claude, "a"), None);
        for (header, session) in [(claude, "new"), ("no-session", "c")] {
            assert_eq!(ask(4000, header, session), closed);
        }
        assert_eq!(limits.refuses("plan", "another", &HeaderMap::new(), 4000), closed);
        assert_eq!(
            limits.refuses("not there", "caller", &HeaderMap::new(), 4000),
            Some(No::Unknown)
        );
        // `b` has asked for nothing in an hour, `a` has.
        assert_eq!(ask(4700, claude, "a"), None);
        assert_eq!(ask(4700, codex, "b"), closed);
        // The time that the answer named has come, though the file is the same.
        assert_eq!(ask(5000, codex, "b"), None);
        // Nobody has written the file since what it says ended.
        assert_eq!(ask(9000, codex, "new"), Some(No::Unknown));
        says(r#"{"opens_at": 9500, "until": 9000, "full": true}"#);
        assert_eq!(ask(5001, codex, "b"), Some(No::Closed(9500)));
        // A full plan ends its tasks for good, also when nobody can tell any more how it stands.
        says("null");
        assert_eq!(ask(5002, codex, "b"), Some(No::Unknown));
        std::fs::remove_file(file).unwrap();
    }
}
