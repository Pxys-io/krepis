//! The part of our router that agentgateway doesn't have: it writes agentgateway's settings, and scans each request
//! for secrets.

mod config;
mod fault;
mod rules;
mod scan;
mod serve;
mod settings;
mod upkeep;

use envoy_types::pb::envoy::service::ext_proc::v3::external_processor_server::ExternalProcessorServer;
use fault::{Fault, Result, Told};
use kingfisher_rules::{RuleCacheConfig, RulesDatabase};
use std::{path::PathBuf, sync::Arc, time::Instant};
use tonic::transport::server::TcpIncoming;

#[tokio::main]
async fn main() -> Result<()> {
    // The words of a panic can quote a request, so only its place is told.
    std::panic::set_hook(Box::new(|panic| {
        serve::end(&panic.location().map(ToString::to_string).unwrap_or_default());
    }));
    let file = PathBuf::from(std::env::args().nth(1).told("usage: krepis-router <config.toml>")?);
    let config = std::fs::read_to_string(&file).told("the config")?;
    let mut config: config::Config = toml::from_str(&config).told("the config")?;
    if let Some(folder) = file.parent().filter(|folder| !folder.as_os_str().is_empty()) {
        std::env::set_current_dir(folder).told("the config's folder")?;
    }
    // agentgateway starts in another folder, and its settings name files in this one.
    config.directory = std::fs::canonicalize(&config.directory).told("the directory for the settings")?;
    let start = Instant::now();
    // The compiled rules are kept in KF_RULE_CACHE_DIR, because compiling them takes about 15 seconds.
    let rules = RulesDatabase::from_rule_collection_with_cache(rules::all()?, &RuleCacheConfig::from_dir_or_env(None))
        .map_err(|_| Fault::new("the rules don't compile"))?;
    let count = rules.num_rules();
    let service = serve::Service::start(Arc::new(scan::Scan::new(rules))).await;
    // Only now, so that an open port means that it scans.
    let incoming = TcpIncoming::bind(config.scan)
        .told("the address")?
        .with_nodelay(Some(true));
    // After the address, so that a second program on it ends before it writes anything.
    let upkeep_ended = upkeep::Upkeep::start(config)?;
    serve::log(
        "ready",
        serde_json::json!({"rules": count, "seconds": start.elapsed().as_secs_f64()}),
    );
    let served = tonic::transport::Server::builder()
        .add_service(ExternalProcessorServer::new(service).max_decoding_message_size(serve::LARGEST_MESSAGE))
        .serve_with_incoming(incoming);
    tokio::select! {
        ended = served => ended.told("the server"),
        // Only a panic ends it. The program ends too, so that whatever started it sees that and starts it again.
        _ = upkeep_ended => Err(Fault::new("the upkeep ended")),
    }
}
