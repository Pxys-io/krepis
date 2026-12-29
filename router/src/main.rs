//! Between agentgateway and our secret scan: agentgateway asks it about each request before a provider gets it.

use krepis_router::{
    fault::{Fault, Result, Told, end, log},
    scan::Scan,
    serve,
};
use std::{
    net::SocketAddr,
    thread,
    time::{Duration, Instant},
};
use tokio::net::TcpListener;

#[tokio::main]
async fn main() -> Result<()> {
    // The words of a panic can quote a request, so only its place is told.
    std::panic::set_hook(Box::new(|panic| {
        end(&panic.location().map(ToString::to_string).unwrap_or_default());
    }));
    let [address, scan] = [1, 2].map(|at| {
        let address = std::env::args_os()
            .nth(at)
            .and_then(|address| address.into_string().ok());
        address
            .told("usage: krepis-router <its own address:port> <the scan's address:port>")?
            .parse::<SocketAddr>()
            .told("an address")
    });
    let (address, start) = (address?, Instant::now());
    let app = serve::app(Scan::new(scan?));
    let listener = TcpListener::bind(address).await.told("the address")?;
    let address = listener.local_addr().told("the address")?;
    thread::spawn(move || {
        serve::check(address);
        log("ready", serde_json::json!({"seconds": start.elapsed().as_secs_f64()}));
        loop {
            thread::sleep(Duration::from_secs(60));
            serve::check(address);
        }
    });
    serve::serve(listener, app).await;
    Err(Fault::new("the server ended"))
}
