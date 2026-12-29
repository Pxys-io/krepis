//! Answers agentgateway, which asks about each request over HTTP (its `extAuthz`): 200 lets it go on, anything else is
//! the caller's answer.

use crate::{
    alert::Alerts,
    fault::{Fault, Result, Told, end, log},
    plan::{Begun, Plans},
    scan::{LARGEST_REQUEST, Scan},
    settings::{CALLER_HEADER, PLAN_HEADER, USAGE_HEADER},
};
use axum::{
    Router,
    body::{Body, to_bytes},
    extract::{Request, State},
    http::{HeaderMap, StatusCode, Uri, header::CONTENT_TYPE},
    response::{IntoResponse, Response},
};
use serde_json::json;
use std::{
    collections::BTreeSet,
    io::Read,
    sync::{Arc, Mutex, PoisonError},
    time::{Duration, Instant, SystemTime},
};
use tokio::{
    sync::watch,
    task::{block_in_place, spawn_blocking},
    time,
};
use tower::{ServiceExt, limit::GlobalConcurrencyLimitLayer};

/// agentgateway asks once it has the whole request, so this only ends when agentgateway itself is stuck.
const READING: Duration = Duration::from_secs(10);
/// Codex compresses what it sends on a ChatGPT plan. No JSON begins like this.
const ZSTD: [u8; 4] = [0x28, 0xb5, 0x2f, 0xfd];

pub struct Helper {
    pub scan: Arc<Scan>,
    pub plans: watch::Receiver<Plans>,
    pub begun: Mutex<Begun>,
    pub alerts: Arc<Alerts>,
}

/// Two requests at a time are read and scanned. Nothing is read of the others until then.
pub fn app(helper: Helper) -> Router {
    let two = GlobalConcurrencyLimitLayer::new(2);
    Router::new().fallback(judge).layer(two).with_state(Arc::new(helper))
}

async fn judge(State(helper): State<Arc<Helper>>, request: Request) -> Response {
    let (start, now) = (Instant::now(), SystemTime::now());
    let (parts, body) = request.into_parts();
    if let Some(why) = closed(&helper, &parts.uri, &parts.headers, now) {
        log("plan_closed", json!({"refused": why}));
        return refuse(StatusCode::TOO_MANY_REQUESTS, "usage_limit_reached", &why);
    }
    // agentgateway names each caller. Only the program's own check has no name, and nobody has to act on that one.
    let caller = text(&parts.headers, CALLER_HEADER).map(str::to_owned);
    let body = time::timeout(READING, to_bytes(body, LARGEST_REQUEST)).await;
    let bytes = body
        .as_ref()
        .map_or(0, |body| body.as_ref().map_or(0, |body| body.len()));
    let found = match body {
        // In place: the scan can't be stopped, so its turn ends with it, also when the caller is gone.
        Ok(Ok(body)) => block_in_place(|| rules(&helper.scan, &body)),
        _ => Err(Fault::new("a request that can't be read")),
    };
    let refused = match &found {
        Ok(rules) if rules.is_empty() => None,
        Ok(rules) => Some(format!(
            "a secret, found by {}",
            Vec::from_iter(rules.clone()).join(", ")
        )),
        Err(why) => Some(why.to_string()),
    };
    let ms = start.elapsed().as_secs_f64() * 1000.0;
    log(
        "scan",
        json!({"caller": caller, "bytes": bytes, "ms": ms, "refused": refused}),
    );
    let Some(why) = refused else {
        // How the plans stand goes into the request. Whatever the caller sent under this name is gone.
        return [(USAGE_HEADER, helper.plans.borrow().standings(now).to_string())].into_response();
    };
    if let (Ok(rules), Some(caller)) = (found, caller) {
        let alerts = Arc::clone(&helper.alerts);
        spawn_blocking(move || alerts.refused(&caller, &rules));
    }
    refuse(
        StatusCode::BAD_REQUEST,
        "invalid_request_error",
        &format!("secret scan: {why}"),
    )
}

/// Why new work on a plan is refused. The question which models there are begins none.
fn closed(helper: &Helper, uri: &Uri, headers: &HeaderMap, now: SystemTime) -> Option<String> {
    if text(headers, PLAN_HEADER) != Some("yes") || uri.path().ends_with("/models") {
        return None;
    }
    let mut begun = helper.begun.lock().unwrap_or_else(PoisonError::into_inner);
    helper
        .plans
        .borrow()
        .refusal(&mut begun, |name| text(headers, name), now)
}

fn text<'a>(headers: &'a HeaderMap, name: &str) -> Option<&'a str> {
    headers.get(name)?.to_str().ok()
}

/// Ends the program unless a made-up secret is found, so that its address stops answering. It waits for its turn and is
/// read as any other request is.
pub async fn check(app: &Router) {
    // In parts, so that the repository's own secret scan sees no key here.
    let secret = concat!("sk-ant-", "api03-", "plantedplantedplanted");
    let body = json!({"input": format!("key {secret}")}).to_string();
    let answer = time::timeout(
        Duration::from_secs(300),
        app.clone().oneshot(Request::new(Body::from(body))),
    );
    if !matches!(answer.await, Ok(Ok(answer)) if answer.status() == StatusCode::BAD_REQUEST) {
        end("the scan of a made-up secret");
    }
}

/// The rules that find a secret in the request, which is JSON or JSON in zstd.
fn rules(scan: &Scan, body: &[u8]) -> Result<BTreeSet<String>> {
    if body.is_empty() {
        return Ok(BTreeSet::new()); // Such as the question which models there are.
    }
    if !body.starts_with(&ZSTD) {
        return scan.rules(body);
    }
    let mut plain = Vec::new();
    zstd::Decoder::new(body)
        .and_then(|from| from.take(LARGEST_REQUEST as u64 + 1).read_to_end(&mut plain))
        .told("the compressed body")?;
    if plain.len() > LARGEST_REQUEST {
        return Err(Fault::new("a request that is too long to scan"));
    }
    scan.rules(&plain)
}

/// The programs try again after some answers. None of these would be another one then.
fn refuse(status: StatusCode, kind: &str, why: &str) -> Response {
    let error = json!({"type": "error", "error": {"type": kind, "message": why}});
    let headers = [(CONTENT_TYPE.as_str(), "application/json"), ("x-should-retry", "false")];
    (status, headers, error.to_string()).into_response()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::scan::tests::{SCAN, key};
    use std::convert::Infallible;

    fn asked(text: &str) -> Vec<u8> {
        zstd::encode_all(json!({"input": text}).to_string().as_bytes(), 0).unwrap()
    }

    #[test]
    fn a_secret_refuses_a_request_also_when_it_is_compressed() {
        for body in [asked("words"), Vec::new()] {
            assert!(rules(&SCAN, &body).unwrap().is_empty());
        }
        let too_long = zstd::encode_all(&*vec![b' '; LARGEST_REQUEST + 1], 0).unwrap();
        assert!(!rules(&SCAN, &asked(&key())).unwrap().is_empty());
        for body in [[ZSTD.as_slice(), b"broken"].concat(), too_long] {
            assert!(rules(&SCAN, &body).is_err());
        }
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn requests_that_never_come_or_are_too_long_do_not_stop_the_others() {
        let app = app(Helper {
            scan: Arc::clone(&SCAN),
            plans: watch::Sender::default().subscribe(),
            begun: Mutex::default(),
            alerts: Arc::new(Alerts::new(Vec::new())),
        });
        let ask = |body: Body| tokio::spawn(app.clone().oneshot(Request::new(body)));
        let stuck = || Body::from_stream(tokio_stream::pending::<std::result::Result<Vec<u8>, Infallible>>());
        let first = [ask(stuck()), ask(stuck()), ask(vec![b' '; LARGEST_REQUEST + 1].into())];
        time::sleep(Duration::from_millis(100)).await;
        let last = time::timeout(READING * 2, ask(asked("words").into())).await;
        assert_eq!(last.unwrap().unwrap().unwrap().status(), StatusCode::OK);
        for refused in first {
            assert_eq!(refused.await.unwrap().unwrap().status(), StatusCode::BAD_REQUEST);
        }
    }
}
