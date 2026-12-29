# krepis-router

The secret scan of our next model router, which runs beside [agentgateway](https://agentgateway.dev). For now it is a library: the program that answers agentgateway follows, and no server uses it yet.

| File | What it does |
|---|---|
| `src/scan.rs` | finds the secrets in a request |
| `src/rules.rs` | the rules for it: those of [Kingfisher](https://github.com/mongodb/kingfisher), of gitleaks and ours |
| `src/fault.rs` | what may be said about a failure: our own words and the kind of error, never its text |

A request in which no rule finds a secret goes on as it came. Any other is refused, and the scan names the rules. So is one whose body isn't JSON or is nested more than 127 deep, one with half an emoji (a lone surrogate) in a text, one with too much to scan, or one whose scan isn't over by the time that the caller sets. A request is never changed: a secret has to be taken out where it came from.

The rules see the text that `krepis.session_dlp` builds for them, sign for sign (but for an id next to a sign beyond ASCII, which stays): each text of the request on a line behind the name of its field. A test compares the two. They see every name in a scan of its own.

It is there for a secret that slipped into the text of our own programs, and is measured by `krepis.session_dlp`: of 8,650 texts, that finds a secret in 6,559, and this scan finds one in the same 6,559 and in 53 more. The two use different programs for the rules, so another text can still differ. It is not there against a caller who hides one, for example in pieces that only make a secret when they are put together. Like `krepis.session_dlp` for LiteLLM, it leaves out ids in the form of a UUID (but not next to a sign beyond ASCII) and unbroken runs of 2,000 signs or more, such as images, and does not look for a secret in numbers, or for one that is escaped or encoded in another way than its rule knows. Kingfisher's rule for anything that looks random doesn't count when it only found the name of a model.

Before a push: `cargo fmt --check && cargo clippy --release --all-targets -- -D warnings && cargo test --release`.

`rules/gitleaks.toml` is gitleaks' own file (MIT). To update it, put the file of a newer release in its place.
