#!/bin/sh
# package.sh FOLDER [LOCK]: installs the program's wheel in FOLDER after LOCK, the release's jobs-host.lock, the way a server
# does, and starts it. A pull request has no such lock yet and installs the wheel alone.
set -eu
out=$(cd "$1" && pwd)
wheel=$(ls "$out"/krepis_router-*.whl)
{
    cat "${2:-/dev/null}"
    echo "krepis-router @ file://$wheel --hash=sha256:$(sha256sum "$wheel" | cut -d ' ' -f 1)"
} > "$out/here.lock"
python -m venv "$out/venv"
for wait in 45 45 45 45 45 45 stop; do
    if "$out/venv/bin/pip" install --quiet --no-deps --require-hashes -r "$out/here.lock"; then break; fi
    sleep "$wait"  # PyPI's servers show a new version at different times
done
# Without a caller, a provider or a model to serve it asks for no key, so it runs here. It is ready once it has
# found a made-up secret.
cat > "$out/models.yaml" <<EOF
models: [{id: a, name: A, model: a, status: active, chaos_probe: true, cost_per_1m_input: 1, cost_per_1m_output: 1}]
keywords: {}
model_groups: {low: [a]}
EOF
cat > "$out/check.toml" <<EOF
scan = "127.0.0.1:0"
models = "models.yaml"
directory = "."
agentgateway = {}
callers = {}
providers = {}
EOF
timeout 180 "$out/venv/bin/krepis-router" "$out/check.toml" > "$out/check.log" &
until grep -F '"step":"ready"' "$out/check.log"; do
    kill -0 $!  # it ended
    sleep 1
done
kill $!
