//! The part of our router that agentgateway doesn't have: it writes agentgateway's settings, and scans each request
//! for secrets.

use kingfisher_rules::{RuleCacheConfig, RulesDatabase};
use krepis_router::{
    alert::Alerts,
    config,
    fault::{Fault, Result, Told, end, log},
    plan::Plans,
    rules,
    scan::Scan,
    serve::{self, Helper},
    upkeep::Upkeep,
};
use std::{
    path::PathBuf,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};
use tokio::{net::TcpListener, sync::watch, time};

#[tokio::main]
async fn main() -> Result<()> {
    // The words of a panic can quote a request, so only its place is told.
    std::panic::set_hook(Box::new(|panic| {
        end(&panic.location().map(ToString::to_string).unwrap_or_default());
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
    let (plans, mut read) = watch::channel(Plans::default());
    let app = serve::app(Helper {
        scan: Arc::new(Scan::new(rules)),
        plans: read.clone(),
        begun: Mutex::default(),
        alerts: Arc::new(Alerts::new(std::mem::take(&mut config.alert))),
    });
    serve::check(&app).await;
    // Only now, so that an open port means that it scans.
    let listener = TcpListener::bind(config.scan).await.told("the address")?;
    // After the address, so that a second program on it ends before it writes anything. It closes the plans until their use
    // is read, and nothing is answered before.
    Upkeep::start(config, plans)?;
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
    tokio::select! {
        ended = axum::serve(listener, app) => ended.told("the server"),
        // Only a panic ends it. The program ends too, so that whatever started it sees that and starts it again.
        () = async { while read.changed().await.is_ok() {} } => Err(Fault::new("the upkeep ended")),
    }
}
