//! The part of our router that agentgateway doesn't have: it writes agentgateway's settings, and has each request
//! scanned for secrets.

use krepis_router::{
    alert::Alerts,
    config,
    fault::{Fault, Result, Told, end, log},
    plan::Plans,
    serve,
    upkeep::Upkeep,
};
use std::{
    path::PathBuf,
    sync::Arc,
    thread,
    time::{Duration, Instant},
};
use tokio::{net::TcpListener, sync::watch};

#[tokio::main]
async fn main() -> Result<()> {
    // The words of a panic can quote a request, so only its place is told.
    std::panic::set_hook(Box::new(|panic| {
        end(&panic.location().map(ToString::to_string).unwrap_or_default());
    }));
    let file = PathBuf::from(std::env::args_os().nth(1).told("usage: krepis-router <config.toml>")?);
    let config = std::fs::read_to_string(&file).told("the config")?;
    let mut config: config::Config = toml::from_str(&config).told("the config")?;
    if let Some(folder) = file.parent().filter(|folder| !folder.as_os_str().is_empty()) {
        std::env::set_current_dir(folder).told("the config's folder")?;
    }
    // agentgateway starts in another folder, and its settings name files in this one.
    config.directory = std::fs::canonicalize(&config.directory).told("the directory for the settings")?;
    let start = Instant::now();
    let (plans, mut read) = watch::channel(Plans::default());
    let alerts = Arc::new(Alerts::new(std::mem::take(&mut config.alert)));
    let app = serve::app(config.scan_server, read.clone(), alerts);
    let listener = TcpListener::bind(config.scan).await.told("the address")?;
    let address = listener.local_addr().told("the address")?;
    // After the address, so that a second program on it ends before it writes anything. It closes the plans until their use
    // is read, and nothing is answered before.
    Upkeep::start(config, plans)?;
    thread::spawn(move || {
        serve::check(address);
        log("ready", serde_json::json!({"seconds": start.elapsed().as_secs_f64()}));
        loop {
            thread::sleep(Duration::from_secs(60));
            serve::check(address);
        }
    });
    let ended = tokio::select! {
        () = serve::serve(listener, app) => "the server ended",
        // Only a panic ends it. The program ends too, so that whatever started it sees that and starts it again.
        () = async { while read.changed().await.is_ok() {} } => "the upkeep ended",
    };
    Err(Fault::new(ended))
}
