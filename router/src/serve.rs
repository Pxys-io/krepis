//! Answers agentgateway, over Envoy's external processing protocol.

use crate::{
    fault::{Fault, Result, Told},
    scan::Scan,
};
use envoy_types::pb::envoy::{
    service::ext_proc::v3::{
        BodyResponse, HeadersResponse, HttpHeaders, ImmediateResponse, ProcessingRequest, ProcessingResponse,
        external_processor_server::ExternalProcessor, processing_request::Request as Asked,
        processing_response::Response as Answer,
    },
    r#type::v3::HttpStatus,
};
use serde_json::{Value, json};
use std::{
    collections::BTreeSet,
    io::Read,
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::{sync::Semaphore, task::spawn_blocking, time};
use tokio_stream::{StreamExt, wrappers::ReceiverStream};
use tonic::{Request, Response, Status, Streaming};

const LARGEST_REQUEST: usize = 32 << 20;
/// A request and what agentgateway puts around it.
pub const LARGEST_MESSAGE: usize = LARGEST_REQUEST + (1 << 20);
/// So much of all requests is held at once, in kB. The others wait before their body is read.
const ROOM: usize = 64 << 10;
/// Codex compresses what it sends on a ChatGPT plan. No JSON begins like this.
const ZSTD: [u8; 4] = [0x28, 0xb5, 0x2f, 0xfd];

pub struct Service {
    scan: Arc<Scan>,
    /// So many are scanned at once.
    turns: Arc<Semaphore>,
    room: Arc<Semaphore>,
}

impl Service {
    /// Only once a first scan has worked. Later the program ends when one doesn't, so that its address stops answering.
    pub async fn start(scan: Arc<Scan>) -> Self {
        check(&scan).await;
        let checked = Arc::clone(&scan);
        tokio::spawn(async move {
            loop {
                time::sleep(Duration::from_secs(60)).await;
                check(&checked).await;
            }
        });
        Self::new(scan)
    }

    fn new(scan: Arc<Scan>) -> Self {
        let turns = Arc::new(Semaphore::new(2));
        let room = Arc::new(Semaphore::new(ROOM));
        Self { scan, turns, room }
    }
}

async fn check(scan: &Arc<Scan>) {
    let scan = Arc::clone(scan);
    let works = time::timeout(Duration::from_secs(300), spawn_blocking(move || finds_a_secret(&scan)));
    if !matches!(works.await, Ok(Ok(true))) {
        end("the scan of a made-up secret");
    }
}

fn finds_a_secret(scan: &Scan) -> bool {
    // In parts, so that the repository's own secret scan sees no key here.
    let secret = concat!("sk-ant-", "api03-", "plantedplantedplanted");
    let rules = scan.rules(json!({"input": format!("key {secret}")}).to_string().as_bytes());
    rules.is_ok_and(|rules| !rules.is_empty())
}

#[tonic::async_trait]
impl ExternalProcessor for Service {
    type ProcessStream = ReceiverStream<std::result::Result<ProcessingResponse, Status>>;

    async fn process(
        &self,
        request: Request<Streaming<ProcessingRequest>>,
    ) -> std::result::Result<Response<Self::ProcessStream>, Status> {
        let mut asked = request.into_inner();
        let (answers, stream) = tokio::sync::mpsc::channel(1);
        let (scan, turns, room) = (Arc::clone(&self.scan), Arc::clone(&self.turns), Arc::clone(&self.room));
        tokio::spawn(async move {
            let work = async {
                let mut held = None;
                while let Some(message) = asked.next().await {
                    let answer = match message.map(|message| message.request) {
                        // A request without a body, such as for the model list, ends here: there is nothing to scan.
                        Ok(Some(Asked::RequestHeaders(headers))) => match kilobytes(&headers) {
                            Some(size) => {
                                held = Arc::clone(&room).acquire_many_owned(size).await.ok();
                                Ok(Answer::RequestHeaders(HeadersResponse::default()))
                            }
                            None => Ok(unscanned("a request that is too long to scan")),
                        },
                        Ok(Some(Asked::RequestBody(body))) => {
                            let turn = Arc::clone(&turns).acquire_owned().await;
                            let (scan, held) = (Arc::clone(&scan), held.take());
                            // It can't be stopped once it runs, so it keeps its turn and its room until it ends.
                            let answer = spawn_blocking(move || {
                                let _until_it_ends = (turn, held);
                                answer(&scan, &body.body)
                            });
                            Ok(answer.await.unwrap_or_else(|_| end("a scan")))
                        }
                        Ok(_) => Err(Status::unimplemented("only requests")),
                        // Most of all one that is longer than `LARGEST_MESSAGE`.
                        Err(_) => Ok(unscanned("a request that can't be read")),
                    };
                    let last = !matches!(answer, Ok(Answer::RequestHeaders(_)));
                    let answer = answer.map(|answer| made(|r: &mut ProcessingResponse| r.response = Some(answer)));
                    if answers.send(answer).await.is_err() || last {
                        break;
                    }
                }
            };
            // Whoever hangs up while waiting gives its place and its room back.
            tokio::select! {
                () = work => {}
                () = answers.closed() => {}
            }
        });
        Ok(Response::new(ReceiverStream::new(stream)))
    }
}

/// What a request takes while it waits, None if that is too much. One that doesn't say how long it is can be the longest.
fn kilobytes(headers: &HttpHeaders) -> Option<u32> {
    if headers.end_of_stream {
        return Some(0);
    }
    let all = headers.headers.iter().flat_map(|headers| &headers.headers);
    let length = all
        .filter(|header| header.key.eq_ignore_ascii_case("content-length"))
        .find_map(|header| {
            let raw = std::str::from_utf8(&header.raw_value).ok()?;
            raw.parse().or_else(|_| header.value.parse()).ok()
        });
    let length = length.unwrap_or(LARGEST_REQUEST);
    (length <= LARGEST_REQUEST).then(|| u32::try_from(length.div_ceil(1024)).ok())?
}

/// The rules that find a secret in the request, which is JSON or JSON in zstd.
fn rules(scan: &Scan, body: &[u8]) -> Result<BTreeSet<String>> {
    if body.len() > LARGEST_REQUEST {
        return Err(Fault::new("a request that is too long to scan"));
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

fn answer(scan: &Scan, body: &[u8]) -> Answer {
    let start = Instant::now();
    let refused = match rules(scan, body) {
        Ok(rules) if rules.is_empty() => None,
        Ok(rules) => Some(format!("a secret, found by {}", Vec::from_iter(rules).join(", "))),
        Err(why) => Some(why.to_string()),
    };
    let ms = start.elapsed().as_secs_f64() * 1000.0;
    log("scan", json!({"bytes": body.len(), "ms": ms, "refused": refused}));
    refused.map_or_else(|| Answer::RequestBody(BodyResponse::default()), |why| refuse(&why))
}

/// Refuses a request whose body isn't here.
fn unscanned(why: &str) -> Answer {
    log("scan", json!({"refused": why}));
    refuse(why)
}

fn refuse(why: &str) -> Answer {
    let error = json!({"error": {"type": "invalid_request_error", "message": format!("secret scan: {why}")}});
    Answer::ImmediateResponse(made(|r: &mut ImmediateResponse| {
        r.status = Some(made(|status: &mut HttpStatus| status.code = 400));
        r.body = error.to_string().into();
    }))
}

/// A message with some of its fields set. Their types can't be written as a literal outside their crate.
fn made<T: Default>(set: impl FnOnce(&mut T)) -> T {
    let mut message = T::default();
    set(&mut message);
    message
}

/// One line of JSON. It never holds a part of a request.
pub fn log(step: &str, mut facts: Value) {
    facts["step"] = step.into();
    println!("{facts}");
}

/// Ends the program after a failure that isn't the request's, because it can happen each time. So the address stops
/// answering, which the health check sees, and systemd starts it anew.
pub fn end(at: &str) -> ! {
    log("failed", json!({"at": at}));
    std::process::exit(1)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::scan::tests::{SCAN, key};
    use envoy_types::pb::envoy::{
        config::core::v3::{HeaderMap, HeaderValue},
        service::ext_proc::v3::{
            HttpBody, external_processor_client::ExternalProcessorClient,
            external_processor_server::ExternalProcessorServer,
        },
    };
    use tonic::transport::{Server, server::TcpIncoming};

    #[test]
    fn a_secret_refuses_a_request_also_when_it_is_compressed() {
        let asked = |text: &str| zstd::encode_all(json!({"input": text}).to_string().as_bytes(), 0).unwrap();
        assert_eq!(
            answer(&SCAN, &asked("words")),
            Answer::RequestBody(BodyResponse::default())
        );
        let too_long = zstd::encode_all(&*vec![b' '; LARGEST_REQUEST + 1], 0).unwrap();
        for body in [asked(&key()), [ZSTD.as_slice(), b"broken"].concat(), too_long] {
            let Answer::ImmediateResponse(refusal) = answer(&SCAN, &body) else {
                panic!("not refused");
            };
            assert_eq!(refusal.status.unwrap().code, 400);
            assert!(!String::from_utf8_lossy(&refusal.body).contains("planted"));
        }
    }

    fn asks(what: Asked) -> ProcessingRequest {
        made(|asked: &mut ProcessingRequest| asked.request = Some(what))
    }

    fn headers(length: usize) -> ProcessingRequest {
        let length = made(|h: &mut HeaderValue| {
            (h.key, h.raw_value) = ("content-length".into(), length.to_string().into());
        });
        asks(Asked::RequestHeaders(made(|headers: &mut HttpHeaders| {
            headers.headers = Some(made(|map: &mut HeaderMap| map.headers = vec![length]));
        })))
    }

    #[tokio::test]
    async fn a_request_too_long_to_read_is_refused_and_one_takes_room_only_while_it_is_here() {
        let service = Service::new(Arc::clone(&SCAN));
        let room = Arc::clone(&service.room);
        let free = async |kilobytes: usize| {
            let there = async {
                while room.available_permits() != kilobytes {
                    time::sleep(Duration::from_millis(5)).await;
                }
            };
            time::timeout(Duration::from_secs(20), there).await.unwrap();
        };
        let port = TcpIncoming::bind("127.0.0.1:0".parse().unwrap()).unwrap();
        let address = format!("http://{}", port.local_addr().unwrap());
        let server = ExternalProcessorServer::new(service).max_decoding_message_size(LARGEST_MESSAGE);
        tokio::spawn(Server::builder().add_service(server).serve_with_incoming(port));
        let mut client = ExternalProcessorClient::connect(address)
            .await
            .unwrap()
            .max_encoding_message_size(usize::MAX);
        for (length, body, refused) in [
            (LARGEST_REQUEST + 1, None, true),
            (9000, Some(LARGEST_MESSAGE + 1), true),
            (9000, Some(LARGEST_REQUEST + 1), true),
            (9000, None, false),
        ] {
            let (ask, asked) = tokio::sync::mpsc::channel(2);
            ask.send(headers(length)).await.unwrap();
            let mut answers = client.process(ReceiverStream::new(asked)).await.unwrap().into_inner();
            let mut last = answers.next().await.unwrap().unwrap().response;
            if length == 9000 {
                free(ROOM - 9).await;
            }
            if let Some(size) = body {
                let body = made(|b: &mut HttpBody| b.body = vec![b' '; size]);
                ask.send(asks(Asked::RequestBody(body))).await.unwrap();
                last = answers.next().await.unwrap().unwrap().response;
            }
            assert_eq!(matches!(last, Some(Answer::ImmediateResponse(_))), refused);
            drop((ask, answers));
            free(ROOM).await;
        }
    }
}
