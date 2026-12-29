# krepis-router

The secret scan of our next model router, which runs beside [agentgateway](https://agentgateway.dev). For now it is a library: the program that answers agentgateway follows, and no server uses it yet.

| File | What it does |
|---|---|
| `src/scan.rs` | finds the secrets in a request |
| `src/rules.rs` | the rules for it: those of [Kingfisher](https://github.com/mongodb/kingfisher), of gitleaks and ours |
| `src/fault.rs` | what may be said about a failure: our own words and the kind of error, never its text |

A request in which no rule finds a secret goes on as it came. Any other is refused, and the scan names the rules. So is one whose body isn't JSON, one with too much to scan, or one whose scan takes longer than two minutes. A request is never changed: a secret has to be taken out where it came from.

A request is scanned as it came, with the names of its fields and all signs between them, only with the escapes in its texts undone. Each text is scanned again behind the name of its field, as `krepis.session_dlp` does. The texts that a model reads are scanned once more line after line, because the lines of one text can be a list.

It is there for a secret that slipped into the text of our own programs, and has to find at least what `krepis.session_dlp` finds. It is not there against a caller who hides one, for example in pieces that only make a secret when they are put together. Like `krepis.session_dlp` for LiteLLM, it leaves out ids in the form of a UUID and unbroken runs of 2,000 signs or more, such as images (`dlp_config/left-out.toml`, which both read), and does not look for a secret in numbers, or for one that is escaped or encoded in another way than its rule knows.

Before a push: `cargo fmt --check && cargo clippy --release --all-targets -- -D warnings && cargo test --release`.

`rules/gitleaks.toml` is gitleaks' own file (MIT). To update it, put the file of a newer release in its place.
