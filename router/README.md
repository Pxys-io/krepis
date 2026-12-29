# krepis-router

What [agentgateway](https://agentgateway.dev) lacks for our next model router. It runs beside agentgateway, which does everything else.

| File | What it does |
|---|---|
| `src/scan.rs` | finds the secrets in a request |
| `src/rules.rs` | the rules for it: those of [Kingfisher](https://github.com/mongodb/kingfisher), of gitleaks and ours |
| `src/serve.rs` | answers agentgateway over HTTP |
| `src/alert.rs` | tells whoever runs the router which program sent a secret, once in seven days for each program and rule, through `krepis.alerts`. What has to be told waits in a file until that worked |
| `src/plan.rs` | says of each subscription whether new work may start on it, and refuses it while it may not, for every caller alike. It says so too in the header `krepis-plan-usage` of the model lists. The rule is in the config; `Usage` in `src/config.rs` explains it |
| `src/settings.rs`, `src/config.rs` | writes agentgateway's settings from the model list, the callers, the providers and the plans |
| `src/upkeep.rs` | reads the keys once from AWS's parameter store. Every minute it reads the model list again, and gets a new token in time where a provider takes a proof of the server's role instead of a key. It reads the plans' use every five minutes, notes when the free part of one was used up, and sends the alerts that wait |
| `src/fault.rs` | what may be said about a failure: our own words and the kind of error, never its text |

A request in which no rule finds a secret goes on as it came. Any other is refused with 400, and the message names the rules. One that wasn't scanned gets 503, as in today's router: one whose body isn't JSON or is nested more than 127 deep, one with half an emoji (a lone surrogate) in a text, one with too much to scan, or one whose scan isn't over two minutes after it arrived, its wait for a turn included. The program never changes a request: a secret has to be taken out where it came from.

The rules see each text of the request on a line behind the name of its field, and every name in a scan of its own. A request without a body, such as for the model list, goes on.

It is there for a secret that slipped into the text of our own programs, and is measured by `krepis.session_dlp`: of 8,650 texts, that finds a secret in 6,559, and this scan finds one in the same 6,559 and in 53 more. The two are different programs, so on another text they can differ. It is not there against a caller who hides one, for example in pieces that only make a secret when they are put together. Like `krepis.session_dlp` for LiteLLM, it leaves out unbroken runs of 2,000 signs or more, such as images, and does not look for a secret in numbers, or for one that is escaped or encoded in another way than its rule knows. Of Kingfisher's rules it uses those that Kingfisher uses by default. gitleaks' rule for anything that looks random doesn't count an id in the form of a UUID (`rules/extra.toml`); the rules for makers whose keys look like that do.

New work on a subscription that is at its line is refused with 429, `x-should-retry: false` and "usage limit reached", which Claude Code and Codex take as the end and don't try again. So is any while the use isn't known. Work that began before goes on: the program names its session in a header, and a session that was let in stays so for `session_hours`. A caller that gives new work an old session's id gets around this; the router trusts its own programs not to. A restart of the router forgets the sessions. It keeps the moment at which a plan's free part was seen to end, for as long as the config's `directory` is there. If that is lost, the part ends when the use is read next, which only makes the line stricter.

Start it with `krepis-router config.toml`; `src/config.rs` explains each line. It needs the AWS command and a writable `TMPDIR`, where it writes the translated rules while it starts. Then start agentgateway with `settings.json` from the config's `directory`. That file has the keys, so only its owner may read it. No key is in the log. Without AWS at its start the program ends, and what an earlier run wrote stays. A changed key needs a new start.

Whoever runs it starts it again when it ends, and watches two things: that the address of the scan answers, because agentgateway refuses every request without it, and that the file `kept` in the directory is younger than ten minutes. It is as old as the last minute in which nothing failed, and the log names what did. A model list that breaks one of the rules of `krepis.model_registry` on which the gateway depends counts as a failure: the settings of before stay.

agentgateway takes in a whole request, asks with its body, and waits: 200 lets the request go on, any other answer goes to the caller. It refuses a request of more than 32 MB itself, with 413, and every request with 503 while the program doesn't answer.

The program asks its own address about a made-up secret, and about words without one, before it says `ready`, and again a minute after each answer. When either gets the wrong answer, waits two minutes for its turn, or gets no answer at all within five, it logs `failed` and ends, as it does when the scanner itself fails.

It reads plain JSON and zstd, which Codex sends on a ChatGPT plan. Two requests at a time are read and scanned. Up to 62 more connections may wait here, with no more than 64 KB taken in of each; the rest stays in agentgateway. A connection has ten seconds to say what it wants, and a body ten seconds to come once it is its turn. With sixteen requests of 20 MB at once it took 0.4 GB, and agentgateway 0.7 GB. `KF_RULE_CACHE_DIR` keeps the compiled rules (about 6 MB), so that a start takes two seconds and not sixteen.

Every krepis release has the program as a wheel, and `gateway-host.lock` to install it from. Before a push: `cargo fmt --check && cargo clippy --release --all-targets -- -D warnings && cargo test --release`.

`rules/gitleaks.toml` is gitleaks' own file (MIT). To update it, put the file of a newer release in its place.
