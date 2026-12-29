# krepis-router

What [agentgateway](https://agentgateway.dev) lacks for our next model router. It runs beside agentgateway, which does everything else.

| File | What it does |
|---|---|
| `src/scan.rs` | finds the secrets in a request |
| `src/rules.rs` | the rules for it: those of [Kingfisher](https://github.com/mongodb/kingfisher), of gitleaks and ours |
| `src/serve.rs` | answers agentgateway over HTTP |
| `src/settings.rs`, `src/config.rs` | writes agentgateway's settings from the model list, the callers, the providers and the plans |
| `src/upkeep.rs` | reads the keys once from AWS's parameter store. Every minute it reads the model list again, and gets a new token in time where a provider takes a proof of the server's role instead of a key |
| `src/fault.rs` | what may be said about a failure: our own words and the kind of error, never its text |

A request in which no rule finds a secret goes on as it came. Any other is refused with 400, and the message names the rules. So is one whose body isn't JSON, one with too much to scan, or one whose scan takes longer than two minutes. The program never changes a request: a secret has to be taken out where it came from.

A request is scanned as it came, with the names of its fields and all signs between them, only with the escapes in its texts undone. Each text is scanned again behind the name of its field, as `krepis.session_dlp` does. The texts that a model reads are scanned once more line after line, because the lines of one text can be a list. A request without a body, such as for the model list, goes on.

It is there for a secret that slipped into the text of our own programs, and has to find at least what `krepis.session_dlp` finds. It is not there against a caller who hides one, for example in pieces that only make a secret when they are put together. Like `krepis.session_dlp` for LiteLLM, it leaves out ids in the form of a UUID and unbroken runs of 2,000 signs or more, such as images (`dlp_config/left-out.toml`, which both read), and does not look for a secret in numbers, or for one that is escaped or encoded in another way than its rule knows.

Start it with `krepis-router config.toml`; `src/config.rs` explains each line. It needs the AWS command and a writable `TMPDIR`. Then start agentgateway with `settings.json` from the config's `directory`. That file has the keys, so only its owner may read it. No key is in the log. Without AWS at its start the program ends, and what an earlier run wrote stays. A changed key needs a new start.

Whoever runs it starts it again when it ends, and watches two things: that the address of the scan answers, because agentgateway refuses every request without it, and that the file `kept` in the directory is younger than ten minutes. It is as old as the last minute in which nothing failed, and the log names what did.

agentgateway takes in a whole request, asks with its body, and waits: 200 lets the request go on, any other answer goes to the caller. It refuses a request of more than 32 MB itself, with 413, and every request with 503 while the program doesn't answer.

The program opens its address once it has found a made-up secret, and looks for that again every minute, as any other request does. When that isn't found within five minutes, or after another failure that isn't a request's, it logs `failed` and ends.

It reads plain JSON and zstd, which Codex sends on a ChatGPT plan. Two requests at a time are read and scanned; of the others it has read nothing, and agentgateway holds them. A body has ten seconds to come. Sixteen requests of 20 MB at once took 0.7 GB. `KF_RULE_CACHE_DIR` keeps the compiled rules (about 6 MB), so that a start takes two seconds and not sixteen.

Before a push: `cargo fmt --check && cargo clippy --release --all-targets -- -D warnings && cargo test --release`.

`rules/gitleaks.toml` is gitleaks' own file (MIT). To update it, put the file of a newer release in its place.
