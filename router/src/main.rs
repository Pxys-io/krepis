//! The secret scan of our router: agentgateway asks it about each request before a provider gets it.

use kingfisher_rules::{RuleCacheConfig, RulesDatabase};
use krepis_router::{
    fault::{Fault, Result, Told, end, log},
    rules, scan, serve,
};
use std::{
    net::SocketAddr,
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::{net::TcpListener, time};

#[tokio::main]
async fn main() -> Result<()> {
    let address = std::env::args().nth(1).told("usage: krepis-router <address:port>")?;
    let address: SocketAddr = address.parse().told("the address")?;
    // The words of a panic can quote a request, so only its place is told.
    std::panic::set_hook(Box::new(|panic| {
        end(&panic.location().map(ToString::to_string).unwrap_or_default());
    }));
    let start = Instant::now();
    // The compiled rules are kept in KF_RULE_CACHE_DIR, because compiling them takes about 15 seconds.
    let rules = RulesDatabase::from_rule_collection_with_cache(rules::all()?, &RuleCacheConfig::from_dir_or_env(None))
        .map_err(|_| Fault::new("the rules don't compile"))?;
    let count = rules.num_rules();
    let app = serve::app(Arc::new(scan::Scan::new(rules)));
    serve::check(&app).await;
    // Only now, so that an open port means that it scans.
    let listener = TcpListener::bind(address).await.told("the address")?;
    log(
        "ready",
        serde_json::json!({"rules": count, "seconds": start.elapsed().as_secs_f64()}),
    );
    let checked = app.clone();
    tokio::spawn(async move {
        loop {
            time::sleep(Duration::from_secs(60)).await;
            serve::check(&checked).await;
        }
    });
    axum::serve(listener, app).await.told("the server")
}
