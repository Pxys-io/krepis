//! Answers agentgateway, which asks about each request over HTTP (its `extAuthz`): 200 lets it go on, anything else is
//! the caller's answer.

use crate::{
    fault::{end, log},
    scan::{Answer, LARGEST_REQUEST, ask},
};
use axum::{
    Router,
    body::to_bytes,
    extract::{Request, State},
    http::{
        HeaderMap, StatusCode,
        header::{CONTENT_LENGTH, CONTENT_TYPE},
    },
    response::{IntoResponse, Response},
};
use hyper::server::conn::http1;
use hyper_util::{
    rt::{TokioIo, TokioTimer},
    service::TowerToHyperService,
};
use serde_json::json;
use std::{io::Read, net::SocketAddr, sync::Arc, time::Duration};
use tokio::{
    net::TcpListener,
    sync::Semaphore,
    task::block_in_place,
    time::{self, Instant},
};

/// agentgateway asks once it has the whole request, so this only ends when agentgateway itself is stuck.
const READING: Duration = Duration::from_secs(10);
/// From the moment a request is here to its answer, also while it waits for its turn. agentgateway waits five minutes.
const LONGEST_TIME: Duration = Duration::from_secs(120);
/// Codex compresses what it sends on a ChatGPT plan. No JSON begins like this.
const ZSTD: [u8; 4] = [0x28, 0xb5, 0x2f, 0xfd];

/// Requests of this many MB together are read and scanned at a time; the others wait.
const ROOM: usize = 64;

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
    scan: SocketAddr,
    room: Semaphore,
}

pub fn app(scan: SocketAddr) -> Router {
    let room = Semaphore::new(ROOM);
    Router::new()
        .fallback(judge)
        .with_state(Arc::new(Helper { scan, room }))
}

/// What a request takes of the room: its length, or as much as the longest one if it doesn't tell.
fn megabytes(headers: &HeaderMap) -> u32 {
    let length = headers
        .get(CONTENT_LENGTH)
        .and_then(|length| length.to_str().ok()?.parse().ok());
    (length.unwrap_or(LARGEST_REQUEST).min(LARGEST_REQUEST - 1) >> 20) as u32 + 1
}

async fn judge(State(helper): State<Arc<Helper>>, request: Request) -> Response {
    let start = Instant::now();
    // Kept until the scan is over, also when the caller is gone.
    let _room = helper.room.acquire_many(megabytes(request.headers())).await;
    let body = time::timeout(READING, to_bytes(request.into_body(), LARGEST_REQUEST)).await;
    let bytes = body
        .as_ref()
        .map_or(0, |body| body.as_ref().map_or(0, |body| body.len()));
    let refused = match body {
        Ok(Ok(body)) => refusal(helper.scan, &body, start + LONGEST_TIME).await,
        _ => Some(bad("a request that can't be read")),
    };
    let ms = start.elapsed().as_secs_f64() * 1000.0;
    log(
        "scan",
        json!({"bytes": bytes, "ms": ms, "refused": refused.as_ref().map(|refused| &refused.1)}),
    );
    refused.map_or_else(|| StatusCode::OK.into_response(), |(status, why)| refuse(status, &why))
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
            .send(json!({"model": "none", "input": words}).to_string());
        let answer = asked.ok()?;
        Some((answer.status(), answer.into_body().read_to_string().ok()?))
    };
    // In parts, so that the repository's own secret scan sees no key here.
    let secret = concat!("sk-ant-", "api03-", "plantedplantedplanted");
    // A request that can't be scanned is refused as well, but not for a secret.
    answer(&format!("key {secret}")).is_some_and(|(_, text)| text.contains(FOUND))
        && answer("no key").is_some_and(|(status, _)| status == StatusCode::OK)
}

/// Why a request may not go on, with the answer's status: 400 if it can never go on, 503 if it wasn't scanned, as in
/// today's router.
type Refusal = (StatusCode, String);

fn bad(why: &str) -> Refusal {
    (StatusCode::BAD_REQUEST, why.into())
}

async fn refusal(scan: SocketAddr, body: &[u8], deadline: Instant) -> Option<Refusal> {
    if body.is_empty() {
        return None; // Such as the question which models there are.
    }
    let mut plain = Vec::new();
    let text = if body.starts_with(&ZSTD) {
        let read = block_in_place(|| {
            let from = zstd::Decoder::new(body)?;
            from.take(LARGEST_REQUEST as u64 + 1).read_to_end(&mut plain)
        });
        match read {
            Err(_) => return Some(bad("a compressed request that can't be read")),
            Ok(length) if length > LARGEST_REQUEST => return Some(bad("a request that is too long to scan")),
            Ok(_) => &plain,
        }
    } else {
        body
    };
    match ask(scan, text, deadline).await {
        Ok(Answer::Rules(rules)) if rules.is_empty() => None,
        Ok(Answer::Rules(rules)) => Some(bad(&format!("{FOUND} {}", Vec::from_iter(rules).join(", ")))),
        Ok(Answer::Error(why)) => Some((StatusCode::SERVICE_UNAVAILABLE, why)),
        Err(fault) => Some((StatusCode::SERVICE_UNAVAILABLE, fault.to_string())),
    }
}

fn refuse(status: StatusCode, why: &str) -> Response {
    let kind = if status.is_client_error() {
        "invalid_request_error"
    } else {
        "api_error"
    };
    let error = json!({"error": {"type": kind, "message": format!("secret scan: {why}")}});
    (status, [(CONTENT_TYPE, "application/json")], error.to_string()).into_response()
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::body::Body;
    use std::convert::Infallible;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tower::ServiceExt;

    async fn served(app: Router) -> SocketAddr {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        tokio::spawn(serve(listener, app));
        address
    }

    /// Reads to the end of a request, as `krepis.scan_server` does, and answers with what `answer` makes of it.
    async fn scan(answer: fn(&str) -> &'static str) -> SocketAddr {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        tokio::spawn(async move {
            while let Ok((mut stream, _)) = listener.accept().await {
                tokio::spawn(async move {
                    let mut request = String::new();
                    stream.read_to_string(&mut request).await.unwrap();
                    stream.write_all(answer(&request).as_bytes()).await.unwrap();
                });
            }
        });
        address
    }

    async fn works_well() -> SocketAddr {
        scan(|request| match request {
            text if text.contains("planted") => r#"{"rules": ["a-rule", "b-rule"]}"#,
            text if text.contains("odd") => r#"{"error": "not JSON"}"#,
            _ => r#"{"rules": []}"#,
        })
        .await
    }

    fn asked(text: &str) -> Vec<u8> {
        zstd::encode_all(json!({"input": text}).to_string().as_bytes(), 0).unwrap()
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn only_a_request_that_the_scan_passes_goes_on() {
        let scan = works_well().await;
        let refused = async |body: &[u8]| refusal(scan, body, Instant::now() + LONGEST_TIME).await;
        for body in [asked("words"), Vec::new(), br#"{"input": "words"}"#.to_vec()] {
            assert_eq!(refused(&body).await, None);
        }
        let found = bad("a secret, found by a-rule, b-rule");
        for body in [asked("planted"), br#"{"input": "planted"}"#.to_vec()] {
            assert_eq!(refused(&body).await, Some(found.clone()));
        }
        let unscanned = (StatusCode::SERVICE_UNAVAILABLE, "not JSON".into());
        assert_eq!(refused(&asked("odd")).await, Some(unscanned));
        let too_long = zstd::encode_all(&*vec![b' '; LARGEST_REQUEST + 1], 0).unwrap();
        for body in [[ZSTD.as_slice(), b"broken"].concat(), too_long] {
            assert_eq!(refused(&body).await.unwrap().0, StatusCode::BAD_REQUEST);
        }
        assert_eq!(refused(&vec![b' '; LARGEST_REQUEST]).await, None);
    }

    #[test]
    fn a_request_takes_room_by_its_length() {
        for (length, room) in [
            ("1", 1),
            ("3000000", 3),
            ("33554432", 32),
            ("99999999999", 32),
            ("x", 32),
        ] {
            assert_eq!(
                megabytes(&HeaderMap::from_iter([(CONTENT_LENGTH, length.parse().unwrap())])),
                room
            );
        }
        assert_eq!(megabytes(&HeaderMap::new()), 32);
    }

    /// Shipru stops working on an issue after a 400, and waits after a 503.
    #[tokio::test(flavor = "multi_thread")]
    async fn a_scan_that_does_not_work_refuses_all_and_blames_no_request() {
        let gone = TcpListener::bind("127.0.0.1:0").await.unwrap().local_addr().unwrap();
        let hangs = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let mut scans = vec![gone, hangs.local_addr().unwrap()];
        for answer in [
            |_: &str| "",
            |_: &str| "{}",
            |_: &str| r#"{"rules": []"#,
            |_: &str| r#"{"rules": null}"#,
            |_: &str| r#"{"rules": [], "error": "x"}"#,
            |_: &str| "[]",
        ] {
            scans.push(scan(answer).await);
        }
        for scan in scans {
            let refused = refusal(scan, b"{}", Instant::now() + Duration::from_secs(1)).await;
            assert_eq!(refused.unwrap().0, StatusCode::SERVICE_UNAVAILABLE);
        }
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn requests_that_never_come_or_are_too_long_do_not_stop_the_others() {
        let app = app(works_well().await);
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

    #[tokio::test(flavor = "multi_thread")]
    async fn the_check_fails_when_the_scan_refuses_all_finds_nothing_or_hangs() {
        let good = async |app: Router| {
            let address = served(app).await;
            block_in_place(|| works(address, Duration::from_secs(5)))
        };
        assert!(good(app(works_well().await)).await);
        for answer in ["a request that takes too long to scan", FOUND] {
            assert!(!good(Router::new().fallback(async || refuse(StatusCode::BAD_REQUEST, answer))).await);
        }
        assert!(!good(Router::new().fallback(async || "")).await);
        let hangs = Router::new().fallback(async || block_in_place(|| std::thread::sleep(Duration::from_secs(7))));
        assert!(!good(hangs).await);
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn connections_that_send_nothing_do_not_keep_the_others_out() {
        let address = served(app(works_well().await)).await;
        let silent: Vec<_> = (0..70)
            .map(|_| std::net::TcpStream::connect(address).unwrap())
            .collect();
        assert!(!block_in_place(|| works(address, Duration::from_secs(1))));
        assert!(block_in_place(|| works(address, READING * 3)));
        drop(silent);
    }
}
