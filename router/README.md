# krepis-router

The secret scan of our next model router. It runs beside [agentgateway](https://agentgateway.dev), which does everything else and asks this program about each request before a provider gets it.

| File | What it does |
|---|---|
| `src/scan.rs` | finds the secrets in a request |
| `src/rules.rs` | the rules for it: those of [Kingfisher](https://github.com/mongodb/kingfisher), of gitleaks and ours |
| `src/serve.rs` | answers agentgateway over Envoy's external processing protocol |
| `src/fault.rs` | what may be said about a failure: our own words and the kind of error, never its text |

A request in which no rule finds a secret goes on as it came. Any other is refused with 400, and the message names the rules. So is one whose body isn't JSON, one with too much to scan, or one whose scan takes longer than two minutes. The program never changes a request: a secret has to be taken out where it came from.

A request is scanned as it came, with the names of its fields and all signs between them, only with the escapes in its texts undone. Each text is scanned again behind the name of its field, as `krepis.session_dlp` does. The texts that a model reads are scanned once more line after line, because the lines of one text can be a list. A request without a body, such as for the model list, goes on.

It is there for a secret that slipped into the text of our own programs, and has to find at least what `krepis.session_dlp` finds. It is not there against a caller who hides one, for example in pieces that only make a secret when they are put together. Like `krepis.session_dlp` for LiteLLM, it leaves out ids in the form of a UUID and unbroken runs of 2,000 signs or more, such as images (`dlp_config/left-out.toml`, which both read), and does not look for a secret in numbers, or for one that is escaped or encoded in another way than its rule knows.

Start it with `krepis-router 127.0.0.1:8982`. In agentgateway's settings, `llm.policies.extProc` names that address, with `failureMode: failClosed`, `processingOptions: {requestBodyMode: buffered, responseBodyMode: none, responseHeaderMode: skip}`. It is ready when its address answers; without it agentgateway refuses every request. It scans a made-up secret before it answers, and every minute after that. When that isn't found within five minutes, or after another failure that isn't a request's, it logs `failed` and ends. So a check of the address is enough to alert on, and something has to start the program again.

It reads plain JSON and zstd, which Codex sends on a ChatGPT plan, up to 32 MB, and refuses a longer one with 400. It scans two requests at once and holds 64 MB of them; the others wait before agentgateway reads their body, and one whose caller hangs up goes. Sixteen requests of 20 MB at once, and five of the heaviest that we could think of, took less than 0.6 GB. `KF_RULE_CACHE_DIR` keeps the compiled rules (about 6 MB), so that a start takes two seconds and not sixteen. Each start also needs a writable `TMPDIR`: it writes the translated rules to temporary files, which hold no secret, and deletes them.

Every krepis release has the program as a wheel, and `gateway-host.lock` to install it from. Before a push: `cargo fmt --check && cargo clippy --release --all-targets -- -D warnings && cargo test --release`.

`rules/gitleaks.toml` is gitleaks' own file (MIT). To update it, put the file of a newer release in its place.
