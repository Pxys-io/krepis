#!/bin/sh
# package.sh VERSION FOLDER [LOCK]: gateway-host.lock, which adds the program's wheel in FOLDER to LOCK, the release's
# jobs-host.lock. Then it installs that the way a server does. A pull request has no such lock yet and installs the wheel alone.
set -eu
version=$1
out=$(cd "$2" && pwd)
lock=${3:-/dev/null}
wheel=$(basename "$out"/krepis_router-*.whl)
locked() {
    cat "$lock"
    echo "krepis-router @ $1/$wheel --hash=sha256:$(sha256sum "$out/$wheel" | cut -d ' ' -f 1)"
}
locked "https://github.com/nousergon/krepis/releases/download/v$version" > "$out/gateway-host.lock"
locked "file://$out" > "$out/here.lock"
python -m venv "$out/venv"
for wait in 45 45 45 45 45 45 stop; do
    if "$out/venv/bin/pip" install --quiet --no-deps --require-hashes -r "$out/here.lock"; then break; fi
    sleep "$wait"  # PyPI's servers show a new version at different times
done
if [ "$lock" != /dev/null ]; then "$out/venv/bin/python" -c 'import krepis.scan_server'; fi
# Without a caller, a provider or a model to serve it asks for no key, so it runs here. It ends because no scan answers.
cat > "$out/models.yaml" <<EOF
models: [{id: a, name: A, model: a, status: active, chaos_probe: true, cost_per_1m_input: 1, cost_per_1m_output: 1}]
keywords: {}
model_groups: {low: [a]}
EOF
cat > "$out/check.toml" <<EOF
scan = "127.0.0.1:0"
scan_server = "127.0.0.1:1"
models = "models.yaml"
directory = "."
agentgateway = {}
callers = {}
providers = {}
EOF
timeout 60 "$out/venv/bin/krepis-router" "$out/check.toml" > "$out/check.log" || true
grep -F '"at":"the scan of a made-up secret"' "$out/check.log"
