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
    body::to_bytes,
    extract::{Request, State},
    http::{HeaderMap, StatusCode, Uri, header::CONTENT_TYPE},
    response::{IntoResponse, Response},
};
use hyper::server::conn::http1;
use hyper_util::{
    rt::{TokioIo, TokioTimer},
    service::TowerToHyperService,
};
use serde_json::json;
use std::{
    collections::BTreeSet,
    io::Read,
    net::SocketAddr,
    sync::{Arc, Mutex, PoisonError},
    time::{Duration, Instant, SystemTime},
};
use tokio::{
    net::TcpListener,
    sync::{Semaphore, watch},
    task::{block_in_place, spawn_blocking},
    time,
};

/// agentgateway asks once it has the whole request, so this only ends when agentgateway itself is stuck.
const READING: Duration = Duration::from_secs(10);
/// From the moment a request is here to its answer, also while it waits for its turn. agentgateway waits five minutes.
const LONGEST_TIME: Duration = Duration::from_secs(120);
/// Codex compresses what it sends on a ChatGPT plan. No JSON begins like this.
const ZSTD: [u8; 4] = [0x28, 0xb5, 0x2f, 0xfd];

/// How a refusal for a secret begins.
const FOUND: &str = "a secret, found by";

/// Answers whoever connects. At most 64 connections are open, one for each request, and of a request that waits for its turn
/// no more than 64 KB is read. agentgateway holds the rest.
pub async fn serve(listener: TcpListener, app: Router) {
    let room = Arc::new(Semaphore::new(64));
    let mut http = http1::Builder::new();
    http.timer(TokioTimer::new())
        .header_read_timeout(READING)
        .max_buf_size(64 << 10)
        .keep_alive(false);
    while let Ok(place) = Arc::clone(&room).acquire_owned().await {
        let Ok((stream, _)) = listener.accept().await else {
            // Such as no more files to open. If that lasts, the check ends the program.
            time::sleep(Duration::from_millis(100)).await;
            continue;
        };
        let answers = http.serve_connection(TokioIo::new(stream), TowerToHyperService::new(app.clone()));
        tokio::spawn(async move {
            let _ = answers.await; // The caller hung up, or sent nothing.
            drop(place);
        });
    }
}

struct Helper {
    scan: Arc<Scan>,
    turns: Semaphore,
    plans: watch::Receiver<Plans>,
    begun: Mutex<Begun>,
    alerts: Arc<Alerts>,
}

/// Two requests at a time are read and scanned.
pub fn app(scan: Arc<Scan>, plans: watch::Receiver<Plans>, alerts: Arc<Alerts>) -> Router {
    let helper = Helper {
        scan,
        turns: Semaphore::new(2),
        plans,
        begun: Mutex::default(),
        alerts,
    };
    Router::new().fallback(judge).with_state(Arc::new(helper))
}

async fn judge(State(helper): State<Arc<Helper>>, request: Request) -> Response {
    let (start, now) = (Instant::now(), SystemTime::now());
    let (parts, body) = request.into_parts();
    let begins = match on_plan(&helper, &parts.uri, &parts.headers, now) {
        Ok(session) => session,
        Err(why) => {
            log("plan_closed", json!({"refused": why}));
            return refuse(StatusCode::TOO_MANY_REQUESTS, "usage_limit_reached", &why);
        }
    };
    // agentgateway names each caller. Only the program's own check has no name, and nobody has to act on that one.
    let caller = text(&parts.headers, CALLER_HEADER).map(str::to_owned);
    // Kept until the scan is over, also when the caller is gone.
    let turn = time::timeout(LONGEST_TIME, helper.turns.acquire()).await;
    let body = match &turn {
        Ok(_) => time::timeout(READING, to_bytes(body, LARGEST_REQUEST)).await.ok(),
        Err(_) => None,
    };
    let body = body.and_then(|body| body.ok());
    let bytes = body.as_ref().map_or(0, |body| body.len());
    let found = match body {
        Some(body) => block_in_place(|| rules(&helper.scan, &body, start + LONGEST_TIME)),
        None if turn.is_err() => Err(Fault::new("a request that waited too long for its turn")),
        None => Err(Fault::new("a request that can't be read")),
    };
    let refused = match &found {
        Ok(rules) if rules.is_empty() => None,
        Ok(rules) => {
            let rules = Vec::from_iter(rules.clone()).join(", ");
            Some((StatusCode::BAD_REQUEST, format!("{FOUND} {rules}")))
        }
        // Not scanned, so nothing is said about the request. Today's router answers the same.
        Err(why) => Some((StatusCode::SERVICE_UNAVAILABLE, why.to_string())),
    };
    let ms = start.elapsed().as_secs_f64() * 1000.0;
    log(
        "scan",
        json!({"caller": caller, "bytes": bytes, "ms": ms, "refused": refused.as_ref().map(|(_, why)| why)}),
    );
    let Some((status, why)) = refused else {
        if let Some(session) = begins {
            helper
                .begun
                .lock()
                .unwrap_or_else(PoisonError::into_inner)
                .add(session, now);
        }
        // How the plans stand goes into the request. Whatever the caller sent under this name is gone.
        return [(USAGE_HEADER, helper.plans.borrow().standings(now).to_string())].into_response();
    };
    if let (Ok(rules), Some(caller)) = (found, caller) {
        let alerts = Arc::clone(&helper.alerts);
        spawn_blocking(move || alerts.refused(&caller, &rules));
    }
    let kind = if status.is_client_error() {
        "invalid_request_error"
    } else {
        "api_error"
    };
    refuse(status, kind, &format!("secret scan: {why}"))
}

/// Why new work on a plan is refused, or the session that this request begins. The question which models there are begins none.
fn on_plan(
    helper: &Helper,
    uri: &Uri,
    headers: &HeaderMap,
    now: SystemTime,
) -> std::result::Result<Option<(String, String)>, String> {
    if text(headers, PLAN_HEADER) != Some("yes") || uri.path().ends_with("/models") {
        return Ok(None);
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

/// Ends the program unless its own address finds a made-up secret and lets words without one go on, so that the address stops
/// answering. It asks as agentgateway does and waits here, in a thread that no scan and no server can hold up.
pub fn check(address: SocketAddr) {
    if !works(address, Duration::from_secs(300)) {
        end("the scan of a made-up secret");
    }
}

fn works(address: SocketAddr, within: Duration) -> bool {
    let config = ureq::Agent::config_builder()
        .timeout_global(Some(within))
        .http_status_as_error(false)
        .proxy(None);
    let agent = config.build().new_agent();
    let answer = |words: &str| {
        let asked = agent
            .post(format!("http://{address}/"))
            .send(json!({"input": words}).to_string());
        let answer = asked.ok()?;
        Some((answer.status(), answer.into_body().read_to_string().ok()?))
    };
    // In parts, so that the repository's own secret scan sees no key here.
    let secret = concat!("sk-ant-", "api03-", "plantedplantedplanted");
    // A request that can't be scanned is refused as well, but not for a secret.
    answer(&format!("key {secret}")).is_some_and(|(_, text)| text.contains(FOUND))
        && answer("no key").is_some_and(|(status, _)| status == StatusCode::OK)
}

/// The rules that find a secret in the request, which is JSON or JSON in zstd.
fn rules(scan: &Scan, body: &[u8], deadline: Instant) -> Result<BTreeSet<String>> {
    if body.is_empty() {
        return Ok(BTreeSet::new()); // Such as the question which models there are.
    }
    if !body.starts_with(&ZSTD) {
        return scan.rules(body, deadline);
    }
    let mut plain = Vec::new();
    zstd::Decoder::new(body)
        .and_then(|from| from.take(LARGEST_REQUEST as u64 + 1).read_to_end(&mut plain))
        .told("the compressed body")?;
    if plain.len() > LARGEST_REQUEST {
        return Err(Fault::new("a request that is too long to scan"));
    }
    scan.rules(&plain, deadline)
}

/// The programs try again after some answers. That only helps when the scan failed.
fn refuse(status: StatusCode, kind: &str, why: &str) -> Response {
    let error = json!({"type": "error", "error": {"type": kind, "message": why}});
    let retry = if status.is_client_error() { "false" } else { "true" };
    let headers = [(CONTENT_TYPE.as_str(), "application/json"), ("x-should-retry", retry)];
    (status, headers, error.to_string()).into_response()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::scan::tests::{SCAN, key, soon};
    use axum::body::Body;
    use std::convert::Infallible;
    use tower::ServiceExt;

    fn scanning() -> Router {
        let plans = watch::Sender::default().subscribe();
        app(Arc::clone(&SCAN), plans, Arc::new(Alerts::new(Vec::new())))
    }

    fn asked(text: &str) -> Vec<u8> {
        zstd::encode_all(json!({"input": text}).to_string().as_bytes(), 0).unwrap()
    }

    #[test]
    fn a_secret_refuses_a_request_also_when_it_is_compressed() {
        for body in [asked("words"), Vec::new()] {
            assert!(rules(&SCAN, &body, soon()).unwrap().is_empty());
        }
        let too_long = zstd::encode_all(&*vec![b' '; LARGEST_REQUEST + 1], 0).unwrap();
        assert!(!rules(&SCAN, &asked(&key()), soon()).unwrap().is_empty());
        for body in [[ZSTD.as_slice(), b"broken"].concat(), too_long] {
            assert!(rules(&SCAN, &body, soon()).is_err());
        }
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn requests_that_never_come_or_are_too_long_do_not_stop_the_others() {
        let app = scanning();
        let ask = |body: Body| tokio::spawn(app.clone().oneshot(Request::new(body)));
        let stuck = || Body::from_stream(tokio_stream::pending::<std::result::Result<Vec<u8>, Infallible>>());
        let first = [ask(stuck()), ask(stuck()), ask(vec![b' '; LARGEST_REQUEST + 1].into())];
        time::sleep(Duration::from_millis(100)).await;
        let last = time::timeout(READING * 2, ask(asked("words").into())).await;
        assert_eq!(last.unwrap().unwrap().unwrap().status(), StatusCode::OK);
        for refused in first {
            assert_eq!(
                refused.await.unwrap().unwrap().status(),
                StatusCode::SERVICE_UNAVAILABLE
            );
        }
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn the_check_fails_when_the_scan_refuses_all_finds_nothing_or_hangs() {
        let served = async |app: Router| {
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let address = listener.local_addr().unwrap();
            tokio::spawn(serve(listener, app));
            block_in_place(|| works(address, Duration::from_secs(5)))
        };
        assert!(served(scanning()).await);
        for answer in ["a request that takes too long to scan", FOUND] {
            assert!(!served(Router::new().fallback(async || refuse(StatusCode::BAD_REQUEST, "", answer))).await);
        }
        assert!(!served(Router::new().fallback(async || "")).await);
        let hangs = Router::new().fallback(async || block_in_place(|| std::thread::sleep(Duration::from_secs(7))));
        assert!(!served(hangs).await);
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn connections_that_send_nothing_do_not_keep_the_others_out() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        tokio::spawn(serve(listener, scanning()));
        let silent: Vec<_> = (0..70)
            .map(|_| std::net::TcpStream::connect(address).unwrap())
            .collect();
        assert!(!block_in_place(|| works(address, Duration::from_secs(1))));
        assert!(block_in_place(|| works(address, READING * 3)));
        drop(silent);
    }
}
