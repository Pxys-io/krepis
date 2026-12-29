# krepis-router

Stands between [agentgateway](https://agentgateway.dev), our next model router, and our secret scan. agentgateway does everything else and asks this program about each request before a provider gets it.

| File | What it does |
|---|---|
| `src/serve.rs` | answers agentgateway over HTTP |
| `src/scan.rs` | asks `krepis.scan_server`, which runs the scan that today's router has too, `krepis.session_dlp` |
| `src/fault.rs` | what may be said about a failure: our own words and the kind of error, never its text |

A request in which no rule finds a secret goes on as it came. Any other is refused with 400, and the message names the rules. So is a compressed one that can't be read. One that wasn't scanned, because the scan failed, took over two minutes or could not read it, gets 503, as in today's router. The program never changes a request: a secret has to be taken out where it came from.

Start `python -m krepis.scan_server 8984`, then `krepis-router 127.0.0.1:8982 127.0.0.1:8984`. agentgateway's settings name it like this:

```yaml
llm:
  policies:
    extAuthz:
      host: 127.0.0.1:8982
      protocol: {http: {}}
      includeRequestBody: {maxRequestBytes: 33554432}
      policies: {http: {requestTimeout: 5m}}
      failureMode: {denyWithStatus: 503}
```

agentgateway takes in a whole request, asks with its body, and waits: 200 lets the request go on, any other answer goes to the caller. It refuses a request of more than 32 MB itself, with 413, and every request with 503 while the program doesn't answer.

The program asks its own address about a made-up secret, and about words without one, before it says `ready`, and again a minute after each answer. When either gets the wrong answer, or none within five minutes, it logs `failed` and ends. So a check that something answers at the address is enough to alert on, for the scan as well, and something has to start the program again.

It reads plain JSON and zstd, which Codex sends on a ChatGPT plan. Requests of 64 MB together are read and scanned at a time. Up to 64 connections may be open, and of a request that waits for room no more than 64 KB is taken in; the rest stays in agentgateway. A connection has ten seconds to say what it wants, and a body ten seconds to come once it is its turn.

Before a push: `cargo fmt --check && cargo clippy --release --all-targets -- -D warnings && cargo test --release`.
