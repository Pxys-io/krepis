//! Asks `krepis.scan_server`, which runs the one secret scan that we have, `krepis.session_dlp`.

use crate::fault::{Fault, Result, Told};
use serde::Deserialize;
use std::{collections::BTreeSet, net::SocketAddr};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpStream,
    time::{Instant, timeout_at},
};

/// Anthropic takes no more than 32 MB.
pub const LARGEST_REQUEST: usize = 32 << 20;

#[derive(Debug, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Answer {
    /// The rules that found a secret. None: the request may go on.
    Rules(BTreeSet<String>),
    /// Why the request wasn't scanned.
    Error(String),
}

/// A connection for each request: it goes in until our side is closed, and the answer comes until the other one is.
/// A `Fault` is one of the scan itself: it says nothing about the request.
pub async fn ask(address: SocketAddr, body: &[u8], deadline: Instant) -> Result<Answer> {
    let asked = async {
        let mut stream = TcpStream::connect(address).await?;
        stream.write_all(body).await?;
        stream.shutdown().await?;
        let mut answer = Vec::new();
        stream.read_to_end(&mut answer).await?;
        Ok::<_, std::io::Error>(answer)
    };
    let answer = timeout_at(deadline, asked).await;
    let answer = answer.map_err(|_| Fault::new("the scan takes too long"))?;
    serde_json::from_slice(&answer.told("the scan's address")?).told("the scan's answer")
}
