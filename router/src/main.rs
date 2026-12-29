//! agentgateway asks this program about each request before it leaves: 200 lets it go on, anything else is the caller's
//! answer. It refuses a request that holds a secret. If it doesn't answer, agentgateway refuses the request itself.

use anyhow::{Context, Result, ensure};
use axum::{
    Router,
    body::Bytes,
    extract::{DefaultBodyLimit, State},
    http::{HeaderMap, StatusCode, header::CONTENT_TYPE},
    response::{IntoResponse, Response},
};
use kingfisher_rules::{Confidence, Rules, RulesDatabase};
use kingfisher_scanner::{ScanControl, Scanner, get_builtin_rules};
use listenfd::ListenFd;
use serde_json::{Value, json};
use std::{
    collections::BTreeSet,
    path::Path,
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::{net::UnixListener, sync::Semaphore, task::spawn_blocking};
use tower::ServiceBuilder;
use tower_http::decompression::RequestDecompressionLayer;

const LARGEST_REQUEST: usize = 32 << 20;
/// agentgateway waits a little longer than this for an answer.
const LONGEST_SCAN: Duration = Duration::from_secs(20);
/// A scan takes a whole processor.
static SCANS: Semaphore = Semaphore::const_new(2);

/// Every text on a line of its own, behind the name of its field: that can tell that it is a secret.
fn lines(name: &str, value: &Value, out: &mut String) {
    match value {
        Value::String(text) => out.extend(["\n", name, " = ", text]),
        Value::Array(list) => list.iter().for_each(|value| lines(name, value, out)),
        Value::Object(fields) => {
            // What only the model's maker can read, such as earlier thoughts: random text now and then looks like a key.
            let sealed = match fields.get("type").and_then(Value::as_str) {
                Some("thinking") => "signature",
                Some("redacted_thinking") => "data",
                _ => "encrypted_content",
            };
            let open = fields.iter().filter(|(name, _)| *name != sealed);
            open.for_each(|(name, value)| lines(name, value, out));
        }
        _ => {}
    }
}

fn found(scanner: &Scanner, body: &[u8]) -> Result<BTreeSet<String>> {
    let mut text = String::new();
    lines("request", &serde_json::from_slice(body)?, &mut text);
    let found = scanner.scan_bytes_with_control(
        text.as_bytes(),
        &ScanControl::default().with_deadline(Instant::now() + LONGEST_SCAN),
    )?;
    let visible = found.into_iter().filter(|found| found.rule().visible());
    Ok(visible.map(|found| found.rule_id).collect())
}

async fn scan(scanner: Arc<Scanner>, body: Bytes) -> Result<BTreeSet<String>> {
    let turn = SCANS.acquire().await?;
    spawn_blocking(move || {
        let _turn = turn; // until the scan is over, also when nobody waits for it any more
        found(&scanner, &body)
    })
    .await?
}

async fn judge(State(scanner): State<Arc<Scanner>>, headers: HeaderMap, body: Bytes) -> Response {
    if body.is_empty() {
        return StatusCode::OK.into_response(); // such as the question which models there are
    }
    let size = body.len();
    let (status, kind, why) = match scan(scanner, body).await {
        Ok(rules) if rules.is_empty() => return StatusCode::OK.into_response(),
        Ok(rules) => (
            StatusCode::BAD_REQUEST,
            "invalid_request_error",
            Vec::from_iter(rules).join(", "),
        ),
        // Not why: an error can quote the request.
        _ => (
            StatusCode::SERVICE_UNAVAILABLE,
            "api_error",
            "the request can't be scanned".into(),
        ),
    };
    let caller = headers.get("krepis-caller").and_then(|name| name.to_str().ok());
    println!(
        "{}",
        json!({"step": "refused", "status": status.as_u16(), "caller": caller, "bytes": size, "why": why})
    );
    let answer = json!({"type": "error", "error": {"type": kind, "message": format!("secret scan: {why}")}});
    let retry = if status.is_client_error() { "false" } else { "true" };
    (
        status,
        [(CONTENT_TYPE.as_str(), "application/json"), ("x-should-retry", retry)],
        answer.to_string(),
    )
        .into_response()
}

fn scanner(ours: &Path) -> Result<Scanner> {
    let mut rules = get_builtin_rules(Some(Confidence::Medium))?;
    rules.update(Rules::from_toml_file(ours, Confidence::Medium)?);
    Ok(Scanner::new(Arc::new(RulesDatabase::from_rule_collection(rules)?)))
}

fn app(scanner: Scanner) -> Router {
    Router::new().fallback(judge).with_state(Arc::new(scanner)).layer(
        ServiceBuilder::new()
            .layer(DefaultBodyLimit::max(LARGEST_REQUEST))
            .layer(RequestDecompressionLayer::new()), // Codex compresses what it sends on a plan
    )
}

#[tokio::main]
async fn main() -> Result<()> {
    std::panic::set_hook(Box::new(|_| eprintln!("a panic"))); // its words can quote a request
    let ours = std::env::args_os().nth(1).context("name the file with our own rules")?;
    let scanner = scanner(Path::new(&ours))?;
    // In parts, so that the repository's own secret scan sees no key here.
    let secret = json!({"input": concat!("sk-ant-", "api03-", "plantedplantedplanted")}).to_string();
    ensure!(
        !found(&scanner, secret.as_bytes())?.is_empty(),
        "the scan doesn't find a made-up secret"
    );
    let app = app(scanner);
    let socket = ListenFd::from_env()
        .take_unix_listener(0)?
        .context("start it with a systemd socket")?;
    socket.set_nonblocking(true)?;
    println!("{}", json!({"step": "ready"}));
    axum::serve(UnixListener::from_std(socket)?, app).await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::{body::Body, http::Request};
    use tower::ServiceExt;

    async fn status(app: &Router, body: impl Into<Body>, encoding: Option<&str>) -> u16 {
        let request = Request::post("/v1/messages").header("content-type", "application/json");
        let request = encoding
            .into_iter()
            .fold(request, |request, name| request.header("content-encoding", name));
        app.clone()
            .oneshot(request.body(body.into()).unwrap())
            .await
            .unwrap()
            .status()
            .as_u16()
    }

    fn message(text: &str) -> Vec<u8> {
        json!({"model": "any", "messages": [{"role": "user", "content": [{"type": "text", "text": text}]}]})
            .to_string()
            .into()
    }

    // One test, since reading the rules takes most of a minute.
    #[tokio::test]
    async fn a_request_with_a_secret_leaves_or_a_clean_one_is_refused() {
        let app = app(scanner(Path::new("rules.toml")).unwrap());
        // Made up, and in parts for the repository's own scan: a rule of Kingfisher's, two of ours and the broad one.
        let github = concat!("ghp", "_wWPw5k4aXcaT4fNP0UcnZwJUVFk6LO0pINUx");
        let telegram = concat!("8123456789", ":AAHk3jLq9vXw2RzTn5YbUc7DfGe1MiOp4Ks");
        let stored = concat!(
            r#"{"Name": "/a/b", "Type": "SecureString", "Val"#,
            r#"ue": "blue-horse-9"}"#
        );
        let broad = concat!("export SOME_SERVICE_TO", "KEN=x7Kq2mZp9RtV4wYb8NcL");
        for secret in [github, telegram, stored, broad] {
            assert_eq!(
                status(&app, message(&format!("I ran it:\n{secret}\nand it failed")), None).await,
                400,
                "{secret}"
            );
        }
        // Each session that thinks sends its thoughts back, and Codex names its session under a word such as key.
        let thoughts = json!({"input": [{"type": "reasoning", "encrypted_content": github}],
            "messages": [{"content": [{"type": "thinking", "thinking": "", "signature": github}]}]});
        assert_eq!(status(&app, thoughts.to_string(), None).await, 200);
        let session = concat!("019b6c1e-7d4a-", "7f31-9c52-3a8e6d0b1f47");
        let codex = json!({"prompt_cache_key": session, "input": "sort the list"});
        assert_eq!(status(&app, codex.to_string(), None).await, 200);
        let packed = zstd::encode_all(&message(github)[..], 0).unwrap();
        assert_eq!(status(&app, packed, Some("zstd")).await, 400);
        assert_eq!(status(&app, "not JSON", None).await, 503);
        assert_eq!(status(&app, "", None).await, 200);
    }
}
