//! Answers agentgateway, which asks about each request over HTTP (its `extAuthz`): 200 lets it go on, anything else is
//! the caller's answer.

use crate::{
    fault::{Fault, Result, Told, end, log},
    scan::{LARGEST_REQUEST, Scan},
};
use axum::{
    Router,
    body::{Body, to_bytes},
    extract::{Request, State},
    http::{StatusCode, header::CONTENT_TYPE},
    response::{IntoResponse, Response},
};
use serde_json::json;
use std::{
    collections::BTreeSet,
    io::Read,
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::{task::block_in_place, time};
use tower::{ServiceExt, limit::GlobalConcurrencyLimitLayer};

/// agentgateway asks once it has the whole request, so this only ends when agentgateway itself is stuck.
const READING: Duration = Duration::from_secs(10);
/// Codex compresses what it sends on a ChatGPT plan. No JSON begins like this.
const ZSTD: [u8; 4] = [0x28, 0xb5, 0x2f, 0xfd];

/// How a refusal for a secret begins.
const FOUND: &str = "a secret, found by";

/// Two requests at a time are read and scanned. Nothing is read of the others until then.
pub fn app(scan: Arc<Scan>) -> Router {
    let two = GlobalConcurrencyLimitLayer::new(2);
    Router::new().fallback(judge).layer(two).with_state(scan)
}

async fn judge(State(scan): State<Arc<Scan>>, request: Request) -> Response {
    let start = Instant::now();
    let body = time::timeout(READING, to_bytes(request.into_body(), LARGEST_REQUEST)).await;
    let bytes = body
        .as_ref()
        .map_or(0, |body| body.as_ref().map_or(0, |body| body.len()));
    let refused = match body {
        // In place: the scan can't be stopped, so its turn ends with it, also when the caller is gone.
        Ok(Ok(body)) => block_in_place(|| refusal(&scan, &body)),
        _ => Some("a request that can't be read".into()),
    };
    let ms = start.elapsed().as_secs_f64() * 1000.0;
    log("scan", json!({"bytes": bytes, "ms": ms, "refused": refused}));
    refused.map_or_else(|| StatusCode::OK.into_response(), |why| refuse(&why))
}

/// Ends the program unless a made-up secret is found, so that its address stops answering. It waits for its turn and is
/// read as any other request is.
pub async fn check(app: &Router) {
    // In parts, so that the repository's own secret scan sees no key here.
    let secret = concat!("sk-ant-", "api03-", "plantedplantedplanted");
    let body = json!({"input": format!("key {secret}")}).to_string();
    let answer = async {
        let answer = app.clone().oneshot(Request::new(Body::from(body))).await.ok()?;
        to_bytes(answer.into_body(), LARGEST_REQUEST).await.ok()
    };
    let answer = time::timeout(Duration::from_secs(300), answer).await.ok().flatten();
    // A request that can't be scanned is refused as well, but not for a secret.
    if !answer.is_some_and(|text| String::from_utf8_lossy(&text).contains(FOUND)) {
        end("the scan of a made-up secret");
    }
}

/// The rules that find a secret in the request, which is JSON or JSON in zstd.
fn rules(scan: &Scan, body: &[u8]) -> Result<BTreeSet<String>> {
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

fn refusal(scan: &Scan, body: &[u8]) -> Option<String> {
    if body.is_empty() {
        return None; // Such as the question which models there are.
    }
    match rules(scan, body) {
        Ok(rules) if rules.is_empty() => None,
        Ok(rules) => Some(format!("{FOUND} {}", Vec::from_iter(rules).join(", "))),
        Err(why) => Some(why.to_string()),
    }
}

fn refuse(why: &str) -> Response {
    let error = json!({"error": {"type": "invalid_request_error", "message": format!("secret scan: {why}")}});
    let json = [(CONTENT_TYPE, "application/json")];
    (StatusCode::BAD_REQUEST, json, error.to_string()).into_response()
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
            assert_eq!(refusal(&SCAN, &body), None);
        }
        let too_long = zstd::encode_all(&*vec![b' '; LARGEST_REQUEST + 1], 0).unwrap();
        for body in [asked(&key()), [ZSTD.as_slice(), b"broken"].concat(), too_long] {
            assert!(!refusal(&SCAN, &body).unwrap().contains("planted"));
        }
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn requests_that_never_come_or_are_too_long_do_not_stop_the_others() {
        let app = app(Arc::clone(&SCAN));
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
