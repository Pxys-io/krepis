# krepis-scan

The secret scan of the model router. [agentgateway](https://agentgateway.dev) is the router: it knows the callers, the models and the keys. Before a request leaves, it asks this program (its `extAuthz` over HTTP), and this program asks [Kingfisher](https://github.com/mongodb/kingfisher), a library with its own rules. Neither offers the other half.

- A request with a secret is refused with 400 and the names of the rules, never changed. If the scan can't answer, the request isn't sent.
- `rules.toml` is what we add to Kingfisher's own rules at its default confidence, medium.
- A rule there with the full name of a built-in one takes its place.
- It writes one line per refusal: the caller, the size and the rules, never a word of the request.
- It listens on the socket that systemd hands it: `krepis-scan rules.toml`, with `Accept=no` in the socket's unit.

Each release of krepis carries it as `krepis-scan.tar.gz`, built by `build.sh`.
