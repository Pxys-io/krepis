# krepis-router

What [agentgateway](https://agentgateway.dev) lacks for our next model router. It runs beside agentgateway, which does everything else.

| File | What it does |
|---|---|
| `src/serve.rs` | answers agentgateway over HTTP |
| `src/scan.rs` | asks `krepis.scan_server`, which runs the scan that today's router has too, `krepis.session_dlp` |
| `src/alert.rs` | tells whoever runs the router which program sent a secret, once for each program and rule, through `krepis.alerts` |
| `src/plan.rs` | says of each subscription whether new work may start on it, and refuses it while it may not, for every caller alike. It says so too in the header `krepis-plan-usage` of the model lists. The rule is in the config; `Usage` in `src/config.rs` explains it |
| `src/settings.rs`, `src/config.rs` | writes agentgateway's settings from the model list, the callers, the providers and the plans |
| `src/upkeep.rs` | reads the keys once from AWS's parameter store. Every minute it reads the model list again, and gets a new token in time where a provider takes a proof of the server's role instead of a key. It reads the plans' use every five minutes |
| `src/fault.rs` | what may be said about a failure: our own words and the kind of error, never its text |

A request in which no rule finds a secret goes on as it came. Any other is refused with 400, and the message names the rules. So is a compressed one that can't be read. One that wasn't scanned, because the scan failed, took over two minutes or could not read it, gets 503, as in today's router. The program never changes a request: a secret has to be taken out where it came from.

New work on a subscription that is at its line is refused with 429, `x-should-retry: false` and "usage limit reached", which Claude Code and Codex take as the end and don't try again. So is any while the use isn't known. Work that began before goes on: the program names its session in a header, and a session that was let in stays so for `session_hours`. A caller that gives new work an old session's id gets around this; the router trusts its own programs not to. A restart of the router forgets the sessions.

Start `python -m krepis.scan_server 8984`, then `krepis-router config.toml`; `src/config.rs` explains each line. It needs the AWS command. Then start agentgateway with `settings.json` from the config's `directory`. That file has the keys, so only its owner may read it. No key is in the log. Without AWS at its start the program ends, and what an earlier run wrote stays. A changed key needs a new start.

Whoever runs it starts it again when it ends, and watches two things: that the address of the scan answers, because agentgateway refuses every request without it, and that the file `kept` in the directory is younger than ten minutes. It is as old as the last minute in which nothing failed, and the log names what did. A model list that breaks one of the rules of `krepis.model_registry` on which the gateway depends counts as a failure: the settings of before stay.

agentgateway takes in a whole request, asks with its body, and waits: 200 lets the request go on, any other answer goes to the caller. It refuses a request of more than 32 MB itself, with 413, and every request with 503 while the program doesn't answer.

The program asks its own address about a made-up secret, and about words without one, before it says `ready`, and again a minute after each answer. When either gets the wrong answer, or none within five minutes, it logs `failed` and ends. So a check that something answers at the address is enough to alert on, for the scan as well, and something has to start the program again.

It reads plain JSON and zstd, which Codex sends on a ChatGPT plan. Requests of 64 MB together are read and scanned at a time. Up to 64 connections may be open, and of a request that waits for room no more than 64 KB is taken in; the rest stays in agentgateway. A connection has ten seconds to say what it wants, and a body ten seconds to come once it is its turn.

Every krepis release has the program as a wheel, and `gateway-host.lock` to install it from, together with krepis itself for the scan's server. Before a push: `cargo fmt --check && cargo clippy --release --all-targets -- -D warnings && cargo test --release`.
