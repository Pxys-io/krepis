//! Asks `krepis.scan_server`, which runs the one secret scan that we have, `krepis.session_dlp`.

use crate::fault::{Fault, Result, Told};
use serde::Deserialize;
use std::{collections::BTreeSet, net::SocketAddr, time::Instant};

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

pub struct Scan {
    agent: ureq::Agent,
    url: String,
}

impl Scan {
    pub fn new(address: SocketAddr) -> Self {
        let config = ureq::Agent::config_builder().http_status_as_error(false).proxy(None);
        Self {
            agent: config.build().new_agent(),
            url: format!("http://{address}/"),
        }
    }

    /// A `Fault` is one of the scan itself: it says nothing about the request.
    pub fn ask(&self, body: &[u8], deadline: Instant) -> Result<Answer> {
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Err(Fault::new("no time left for the scan"));
        }
        let asked = self.agent.post(&self.url).config().timeout_global(Some(left)).build();
        let answer = asked.send(body).told("the scan's address")?;
        if answer.status() != 200 {
            return Err(Fault::new(format!("the scan answered {}", answer.status())));
        }
        let text = answer.into_body().read_to_string().told("the scan's answer")?;
        serde_json::from_str(&text).told("the scan's answer")
    }
}
