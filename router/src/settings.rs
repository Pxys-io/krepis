//! agentgateway's settings, from the model list, the callers and the providers. They hold the keys, so they are one file
//! that is whole or isn't there.

use crate::{
    config::{Address, Config, Credential, Kind, Plan},
    fault::{Fault, Result, Told},
    scan::LARGEST_REQUEST,
};
use serde::Deserialize;
use serde_json::{Map, Number, Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, BTreeSet},
    path::Path,
};

/// A caller whose Authorization holds a plan's sign-in presents its key here. Anyone else presents it in Authorization.
pub const KEY_HEADER: &str = "x-litellm-api-key";
/// The scan puts how the plans stand into each request, and the model list gives it back.
pub const USAGE_HEADER: &str = "krepis-plan-usage";
/// Only between agentgateway and the helper: the caller's name, and whether it brought a plan's sign-in beside its key.
pub const CALLER_HEADER: &str = "krepis-caller";
pub const PLAN_HEADER: &str = "krepis-plan";

/// What a keyword's name ends with when a plan serves it.
const PLAN_MODEL: &str = "-plan";

/// The part of the model list that the gateway needs.
#[derive(Deserialize)]
pub struct List {
    models: Vec<Row>,
    keywords: BTreeMap<String, Keyword>,
    model_groups: BTreeMap<String, Vec<String>>,
}

#[derive(Deserialize)]
struct Row {
    id: String,
    name: String,
    model: String,
    status: Status,
    upstream_host: Option<String>,
    #[serde(default)]
    chaos_probe: bool,
    #[serde(default)]
    params: Map<String, Value>,
    thinking: Option<Thinking>,
    #[serde(flatten)]
    price: Price,
    long_prompt: Option<LongPrompt>,
}

#[derive(Clone, Copy, Deserialize, PartialEq)]
#[serde(rename_all = "lowercase")]
enum Status {
    Active,
    Deprecated,
    Unavailable,
    Pending,
}

/// The list says `unknown` until someone has confirmed the levels.
#[derive(Deserialize)]
#[serde(untagged)]
enum Thinking {
    Unknown(Unknown),
    Levels { levels: Vec<String> },
}

#[derive(Deserialize)]
#[serde(rename_all = "lowercase")]
enum Unknown {
    Unknown,
}

#[derive(Deserialize)]
struct Price {
    #[serde(rename = "cost_per_1m_input")]
    input: Number,
    #[serde(rename = "cost_per_1m_output")]
    output: Number,
    #[serde(rename = "cost_per_1m_cache_read")]
    cache_read: Option<Number>,
    #[serde(rename = "cost_per_1m_cache_write")]
    cache_write: Option<Number>,
}

#[derive(Deserialize)]
struct LongPrompt {
    above_tokens: u64,
    #[serde(flatten)]
    price: Price,
}

#[derive(Deserialize)]
struct Keyword {
    versions: Vec<Version>,
}

#[derive(Deserialize)]
struct Version {
    model: String,
    offered_as: String,
    until: Option<Value>,
}

impl List {
    /// Each `<<` is put in its place. The library does that too, but not for one inside another.
    pub fn read(text: &str) -> Result<Self> {
        let list: serde_yaml_ng::Value = serde_yaml_ng::from_str(text).told("the model list")?;
        let list = merged(serde_json::to_value(list).told("the model list")?)?;
        let list: Self =
            serde_json::from_value(list).told("the model list has a field that is missing or of another kind")?;
        list.check()?;
        Ok(list)
    }

    /// What `krepis.model_registry` asks of a list, as far as the gateway depends on it.
    fn check(&self) -> Result<()> {
        let mut rows = BTreeMap::new();
        for (number, row) in self.models.iter().enumerate() {
            if rows.insert(&row.id, row).is_some() {
                return Err(Fault::new(format!("model {}: another has its id", number + 1)));
            }
        }
        if rows.is_empty() || self.model_groups.is_empty() {
            return Err(Fault::new("the model list has no models or no groups"));
        }
        for (number, (name, members)) in self.model_groups.iter().enumerate() {
            let once: BTreeSet<_> = members.iter().collect();
            let known = members.iter().all(|m| rows.contains_key(m));
            let in_service = members
                .iter()
                .any(|m| rows.get(m).is_some_and(|row| row.status == Status::Active));
            if once.len() != members.len() || !known || !in_service || rows.contains_key(name) {
                let what = "it has a model twice, an unknown one, none in service, or a model's name";
                return Err(Fault::new(format!("model group {}: {what}", number + 1)));
            }
        }
        for (number, (name, keyword)) in self.keywords.iter().enumerate() {
            let runs = keyword.versions.first().filter(|first| {
                let row = rows
                    .get(name)
                    .filter(|row| [Status::Active, Status::Unavailable].contains(&row.status));
                row.is_some_and(|row| row.model == first.model)
            });
            let current = keyword
                .versions
                .iter()
                .filter(|version| version.until.is_none())
                .count();
            if current != 1 || runs.is_none_or(|first| first.until.is_some()) {
                let what = "its first version has to be the only one that runs, and the one of the model of its name";
                return Err(Fault::new(format!("keyword {}: {what}", number + 1)));
            }
        }
        Ok(())
    }

    /// The version of a keyword that runs now.
    fn version(&self, keyword: &str) -> Option<&Version> {
        self.keywords.get(keyword)?.versions.first()
    }

    /// What a program reads of a model in the router's list. A name that stays while the version changes is one that a person
    /// may choose, so only that has a description, which is the version.
    fn offer(&self, id: &str, name: &str, mode: &str) -> Value {
        let mut out = json!({"id": id, "object": "model", "display_name": name, "mode": mode});
        if let Some(version) = self.version(id.strip_suffix(PLAN_MODEL).unwrap_or(id)) {
            out["description"] = version.offered_as.rsplit('/').next().into();
        }
        out
    }
}

/// The list says of some models which API they need.
fn maker_name(model: &str) -> &str {
    model.strip_prefix("responses/").unwrap_or(model)
}

fn merged(value: Value) -> Result<Value> {
    Ok(match value {
        Value::Array(items) => Value::Array(items.into_iter().map(merged).collect::<Result<_>>()?),
        Value::Object(fields) => {
            let fields = fields.into_iter().map(|(key, value)| Ok((key, merged(value)?)));
            let mut fields: Map<_, _> = fields.collect::<Result<_>>()?;
            let from = match fields.shift_remove("<<") {
                Some(Value::Array(from)) => from,
                Some(one) => vec![one],
                None => Vec::new(),
            };
            for from in from {
                for (key, value) in from
                    .as_object()
                    .told("the model list has a << of something without fields")?
                {
                    fields.entry(key).or_insert_with(|| value.clone()); // the first that names a field wins
                }
            }
            Value::Object(fields)
        }
        other => other,
    })
}

/// The file with the token of a provider that takes a sign-in instead of a key. It is renewed while the gateway runs.
pub fn token_file(directory: &Path, host: &str) -> String {
    directory.join(format!("{host}.token")).to_string_lossy().into_owned()
}

/// `secrets` by the name of their parameter. A caller without one is not let in, and a provider without one serves nothing.
pub fn render(config: &Config, list: &List, secrets: &BTreeMap<String, String>) -> Result<Value> {
    let (mut models, mut offered, versions) = plan_models(config, list)?;
    let mut prices = Map::new();
    let mut served = BTreeSet::new();
    for (number, row) in list.models.iter().enumerate() {
        let fault = |what: &str| Fault::new(format!("model {}: {what}", number + 1));
        if row.status != Status::Active || row.chaos_probe {
            continue;
        }
        let host = row.upstream_host.as_ref().ok_or_else(|| fault("no upstream_host"))?;
        let provider = config.providers.get(host).ok_or_else(|| fault("no provider"))?;
        let Some(secret) = secrets.get(provider.credential.parameter()) else {
            continue;
        };
        let auth = match &provider.credential {
            Credential::Key(_) => Auth::Key(secret),
            Credential::SignIn(_) => Auth::File(token_file(&config.directory, host)),
        };
        models.push(model_by_key(row, provider.kind, &provider.address, auth));
        // Some of OpenAI's models use tools only over its Responses API, so a program has to know.
        let mode = if maker_name(&row.model) == row.model {
            "chat"
        } else {
            "responses"
        };
        offered.push(list.offer(&row.id, &row.name, mode));
        served.insert(&row.id);
        let of_kind = prices
            .entry(catalog(provider.kind))
            .or_insert_with(|| json!({"models": {}}));
        of_kind["models"][maker_name(&row.model)] = price(row, provider.kind);
    }
    let mut groups = Vec::new();
    for (name, members) in &list.model_groups {
        let served = members.iter().filter(|m| served.contains(m)).enumerate();
        let targets: Vec<_> = served
            .map(|(order, m)| json!({"model": m, "priority": order}))
            .collect();
        if !targets.is_empty() {
            groups.push(json!({"name": name, "routing": {"failover": {"targets": targets}}}));
            offered.push(list.offer(name, name, "chat"));
        }
    }
    let mut out: Value = serde_json::to_value(&config.agentgateway).told("agentgateway")?;
    let object = out.as_object_mut().told("agentgateway")?;
    if object.contains_key("llm") || object.contains_key("routes") {
        return Err(Fault::new("agentgateway: llm and routes are written here"));
    }
    let general = object.entry("config").or_insert_with(|| json!({}));
    general["modelCatalog"] = json!([{"inline": {"providers": prices}}]);
    general["storage"] = json!({"mode": "readOnly"}); // else agentgateway writes to this file too
    general["standardAttributes"] = json!({"user": "apiKey.name"});
    // What a plan's program says of itself and its session.
    let sessions = config.plans.values().filter_map(|plan| plan.usage.as_ref());
    let told: Vec<_> = sessions
        .map(|usage| usage.session.as_str())
        .chain(["user-agent"])
        .collect();
    let policies = json!({
        "apiKey": {"mode": "strict", "keys": keys(config, secrets)?, "location": {"expression":
            format!(r#""{KEY_HEADER}" in request.headers ? request.headers["{KEY_HEADER}"] : request.headers["authorization"].substring(7)"#)}},
        // With no header named, the helper would get the caller's key. It asks only whether there are two credentials.
        "extAuthz": {"host": config.scan.to_string(), "protocol": {"http": {"includeResponseHeaders": [USAGE_HEADER],
                "addRequestHeaders": {CALLER_HEADER: "apiKey.name", PLAN_HEADER: format!(r#""{KEY_HEADER}" in request.headers && "authorization" in request.headers ? "yes" : "no""#)}}},
            "includeRequestHeaders": told,
            "includeRequestBody": {"maxRequestBytes": LARGEST_REQUEST}, "policies": {"http": {"requestTimeout": "5m"}},
            "failureMode": {"denyWithStatus": 503}},
    });
    let plans = config.plans.values().filter(|plan| plan.kind == Kind::Openai);
    let mut lists: Vec<_> = plans.map(|plan| codex_list(plan, &policies)).collect::<Result<_>>()?;
    lists.push(own_list("/v1/models", offered, &policies));
    lists.push(own_list("/v1/model/info", versions, &policies));
    object.insert("routes".into(), lists.into());
    let llm = json!({"models": models, "virtualModels": groups, "policies": policies});
    object.insert("llm".into(), llm);
    Ok(out)
}

/// The list that a program reads before it starts. agentgateway's own has only ids, and none of a plan's models.
fn own_list(path: &str, rows: Vec<Value>, policies: &Value) -> Value {
    json!({"gateways": ["default"], "matches": [{"path": {"exact": path}, "method": "GET"}],
        "policies": {"apiKey": policies["apiKey"], "extAuthz": policies["extAuthz"],
            "directResponse": {"status": 200, "body": json!({"object": "list", "data": rows}).to_string()},
            "transformations": {"response": {"set": {"content-type": r#""application/json""#,
                USAGE_HEADER: format!(r#"request.headers["{USAGE_HEADER}"]"#)}}}}})
}

/// The models of the plans, what the list says of each, and its version. `krepis-agent` asks for that apart and in LiteLLM's
/// words, so that it works with either router while programs move.
fn plan_models(config: &Config, list: &List) -> Result<(Vec<Value>, Vec<Value>, Vec<Value>)> {
    let (mut models, mut offered, mut versions) = (Vec::new(), Vec::new(), Vec::new());
    for (name, plan) in &config.plans {
        if !plan
            .sign_in
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"-_".contains(&b))
        {
            return Err(Fault::new(
                "a plan's sign_in has a sign that means more in a regular expression",
            ));
        }
        // Every key and every program begins like an empty text.
        if plan.sign_in.is_empty() || plan.programs.is_empty() || plan.programs.iter().any(String::is_empty) {
            return Err(Fault::new("a plan without a sign_in or with a program without a name"));
        }
        for keyword in &plan.keywords {
            let version = list
                .version(keyword)
                .told("a plan has a keyword that the model list doesn't")?;
            let row = list.models.iter().find(|row| row.id == *keyword);
            let title = row.map_or(keyword.as_str(), |row| row.name.split(" (").next().unwrap_or(&row.name));
            let id = format!("{keyword}{PLAN_MODEL}");
            offered.push(list.offer(&id, &format!("{title} (subscription)"), name));
            let model = format!("{}/{name}/{}", catalog(plan.kind), maker_name(&version.model));
            versions.push(json!({"model_name": id, "litellm_params": {"model": model}}));
        }
        // Each maker's program calls models of its own choice too, so a plan has all of them.
        models.push(plan_model(plan));
    }
    Ok((models, offered, versions))
}

/// Every caller, but only with the maker's own program, and only with a sign-in, which goes on unchanged.
fn plan_rules(plan: &Plan) -> Value {
    let rule = format!(
        r#"{}.exists(name, request.headers["user-agent"].startsWith(name)) && request.headers["authorization"].matches({})"#,
        json!(plan.programs),
        json!(format!("^Bearer {}[A-Za-z0-9._-]+$", plan.sign_in)),
    );
    json!({"rules": [{"require": rule}, no_other_key()]})
}

/// Codex asks its maker which models there are, and takes the first if it is told none. agentgateway's own part for models
/// takes no such question.
fn codex_list(plan: &Plan, policies: &Value) -> Result<Value> {
    let host = plan
        .address
        .strip_prefix("https://")
        .told("a plan's address isn't https")?;
    Ok(
        json!({"gateways": ["default"], "matches": [{"path": {"exact": "/backend-api/codex/models"}, "method": "GET"}],
        "policies": {"apiKey": policies["apiKey"], "extAuthz": policies["extAuthz"], "authorization": plan_rules(plan),
            "requestHeaderModifier": {"remove": [KEY_HEADER, USAGE_HEADER]}, "urlRewrite": {"authority": {"full": host}}},
        "backends": [{"host": format!("{host}:443"), "policies": {"backendTLS": {}}}]}),
    )
}

fn plan_model(plan: &Plan) -> Value {
    // A model can be there by plan and by key. Whoever sends two credentials means the plan, and is judged as such.
    let mut out = json!({"name": if plan.kind == Kind::Anthropic { "claude-*" } else { "*" },
        "matches": [{"headers": [{"name": "authorization", "value": {"regex": ".*"}}, {"name": KEY_HEADER, "value": {"regex": ".*"}}]}],
        "params": {"baseUrl": plan.address}, "authorization": plan_rules(plan),
        "auth": {"key": {"expression": r#"request.headers["authorization"].substring(7)"#, "location": {"header": {"name": "authorization", "prefix": "Bearer "}}}},
        "requestTransformation": {"remove": [KEY_HEADER, USAGE_HEADER]}});
    if plan.kind == Kind::Anthropic {
        out["provider"] = kind(plan.kind);
        out["passthrough"] = "detect".into();
        // Today's address of this route has a part of its own.
        out["requestTransformation"]["set"] =
            json!({":path": r#"request.path.replace("/v1/anthropic/", "/").replace("/anthropic/", "/")"#});
    } else {
        out["provider"] = json!({"custom": {"providerOverride": "openai", "formats": [{"type": "responses", "path": "/backend-api/codex/responses"}]}});
    }
    out
}

fn no_other_key() -> Value {
    json!({"deny": r#""x-api-key" in request.headers"#})
}

/// What a provider takes from us: its key, or the file with the token of a sign-in.
enum Auth<'a> {
    Key(&'a str),
    File(String),
}

fn model_by_key(row: &Row, kind_of: Kind, address: &Address, auth: Auth) -> Value {
    // With two credentials one is a plan's sign-in, whatever it looks like. That is never billed to a key of ours.
    let no_plan =
        json!({"deny": format!(r#""{KEY_HEADER}" in request.headers && "authorization" in request.headers"#)});
    let mut out = json!({"name": row.id, "provider": kind(kind_of), "authorization": {"rules": [no_plan, no_other_key()]},
        "requestTransformation": {"remove": [KEY_HEADER, USAGE_HEADER]},
        "params": {"model": maker_name(&row.model), "baseUrl": address}, "defaults": defaults(row, kind_of)});
    match auth {
        Auth::Key(key) => out["params"]["apiKey"] = key.into(),
        Auth::File(file) => {
            out["auth"] = json!({"key": {"value": {"file": file},
            "location": {"header": {"name": "authorization", "prefix": "Bearer "}}}});
            out["requestTransformation"]["set"] = json!({"anthropic-beta":
            r#""anthropic-beta" in request.headers ? request.headers["anthropic-beta"] + ",oauth-2025-04-20" : "oauth-2025-04-20""#});
        }
    }
    if kind_of == Kind::Anthropic {
        // Anthropic caches only what a request marks.
        out["promptCaching"] = json!({"cacheSystem": true, "cacheMessages": true});
    }
    if kind_of == Kind::Openai && row.params.get("store") == Some(&Value::Bool(false)) {
        // What isn't kept there has to come back with the next request. Its chat API refuses this field.
        out["transformation"] = json!({"include":
            r#"!request.path.endsWith("/responses") || "include" in llmRequest ? llmRequest.include : ["reasoning.encrypted_content"]"#});
    }
    out
}

/// What a request gets that doesn't say it itself.
fn defaults(row: &Row, kind: Kind) -> Value {
    let names: &[&str] = match kind {
        Kind::Openai => &["store"], // its Responses API has another name for max_tokens and refuses this one
        _ => &["max_tokens", "reasoning", "thinking"],
    };
    let set = names.iter().filter_map(|name| Some((*name, row.params.get(*name)?)));
    set.filter(|(_, value)| !value.is_null())
        .map(|(name, value)| (name.to_owned(), value.clone()))
        .collect()
}

/// Dollars for a million tokens, and how the model thinks.
fn price(row: &Row, kind: Kind) -> Value {
    let rates = |price: &Price| {
        let mut out = json!({"input": price.input.to_string(), "output": price.output.to_string()});
        for (name, rate) in [("cacheRead", &price.cache_read), ("cacheWrite", &price.cache_write)] {
            if let Some(rate) = rate {
                out[name] = rate.to_string().into();
            }
        }
        out
    };
    let mut out = json!({"rates": rates(&row.price)});
    if let Some(long) = &row.long_prompt {
        out["tiers"] = json!([{"contextOver": long.above_tokens, "rates": rates(&long.price)}]);
    }
    if kind == Kind::Anthropic && matches!(&row.thinking, Some(Thinking::Levels { levels }) if !levels.is_empty()) {
        // Without it a chat request with an effort becomes a fixed number of thinking tokens.
        out["tags"] = json!(["adaptive_thinking"]);
    }
    out
}

fn kind(kind: Kind) -> Value {
    match kind {
        Kind::Anthropic => "anthropic".into(),
        Kind::Openai => "openai".into(),
        Kind::Deepinfra => json!({"custom": {"providerOverride": "deepinfra", "formats": [{"type": "completions"}]}}),
    }
}

fn catalog(kind: Kind) -> &'static str {
    match kind {
        Kind::Anthropic => "anthropic",
        Kind::Openai => "openai",
        Kind::Deepinfra => "deepinfra",
    }
}

fn keys(config: &Config, secrets: &BTreeMap<String, String>) -> Result<Vec<Value>> {
    let mut out = Vec::new();
    for (name, parameter) in &config.callers {
        let Some(token) = secrets.get(parameter) else {
            continue;
        };
        if token.len() < 16 {
            return Err(Fault::new("a caller's token is too short"));
        }
        let hash = Sha256::digest(format!("sk-{token}"));
        let hash: String = hash.iter().map(|b| format!("{b:02x}")).collect();
        out.push(json!({"keyHash": format!("sha256:{hash}"), "metadata": {"name": name, "agentgateway.dev/id": name}}));
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    const LIST: &str = r#"
defaults: &defaults {status: active, params: {store: false}}
openai: &openai {<<: *defaults, upstream_host: api.openai.com, cost_per_1m_input: 1, cost_per_1m_output: 2}
models:
- {<<: *openai, id: gpt-old-name, name: Old, model: responses/gpt-sol-1}
- {<<: *openai, id: gpt-sol, name: GPT Sol (by key), model: responses/gpt-sol-1}
- {<<: *openai, id: claude, name: Claude, model: claude-1, upstream_host: claude.example, thinking: {levels: [low]}}
- {<<: *openai, id: gpt-gone, name: Gone, model: responses/gpt-gone, status: deprecated}
keywords:
  gpt-sol: {versions: [{model: responses/gpt-sol-1, offered_as: maker/gpt-sol.1}, {model: responses/gpt-sol-0, offered_as: maker/gpt-sol.0, until: 2028-01-01}]}
model_groups: {low: [gpt-gone, gpt-old-name]}
"#;
    const CONFIG: &str = r#"
scan = "127.0.0.1:1"
models = "list.yaml"
directory = "/keys"
[agentgateway]
[callers]
writer = "writer"
reader = "reader"
[providers."api.openai.com"]
address = "https://api.openai.com/v1"
kind = "openai"
credential = {key = "openai"}
[providers."claude.example"]
address = "https://claude.example"
kind = "anthropic"
credential = {sign_in = {address = "https://claude.example/token", audience = "a", ids = "claude"}}
[plans.a-plan]
address = "https://plan.example"
kind = "openai"
keywords = ["gpt-sol"]
programs = ["codex", "@example/codex-starter/"]
sign_in = "ey"
"#;

    fn rendered(list: &str, secrets: &[&str]) -> Result<Value> {
        let secrets = secrets
            .iter()
            .map(|name| ((*name).to_owned(), format!("{name}-0123456789")));
        render(&toml::from_str(CONFIG).unwrap(), &List::read(list)?, &secrets.collect())
    }

    fn all() -> Value {
        rendered(LIST, &["writer", "reader", "openai"]).unwrap()
    }

    fn named<'a>(settings: &'a Value, name: &str) -> Vec<&'a Value> {
        let models = settings["llm"]["models"].as_array().unwrap();
        models.iter().filter(|m| m["name"] == name).collect()
    }

    #[test]
    fn a_call_with_two_credentials_is_never_billed_to_a_key() {
        let settings = all();
        let plan = named(&settings, "*")[0];
        assert_eq!(plan["matches"][0]["headers"].as_array().unwrap().len(), 2);
        assert!(plan["params"]["apiKey"].is_null());
        let require = plan["authorization"]["rules"][0]["require"].as_str().unwrap();
        assert!(require.starts_with(
            r#"["codex","@example/codex-starter/"].exists(name, request.headers["user-agent"].startsWith(name))"#
        ));
        for model in [named(&settings, "gpt-sol")[0], named(&settings, "gpt-old-name")[0]] {
            assert_eq!(
                model["authorization"]["rules"][0]["deny"],
                r#""x-litellm-api-key" in request.headers && "authorization" in request.headers"#
            );
        }
    }

    #[test]
    fn the_question_for_codex_s_models_is_let_through_for_who_may_use_the_plan() {
        let settings = all();
        let (list, plan) = (&settings["routes"][0], named(&settings, "*")[0]);
        assert_eq!(list["policies"]["authorization"], plan["authorization"]);
        assert_eq!(list["policies"]["apiKey"], settings["llm"]["policies"]["apiKey"]);
        assert_eq!(
            list["policies"]["requestHeaderModifier"]["remove"],
            json!([KEY_HEADER, USAGE_HEADER])
        );
        assert_eq!(list["backends"][0]["host"], "plan.example:443");
    }

    #[test]
    fn a_program_learns_from_the_list_how_to_reach_each_model() {
        let settings = all();
        let answer = |route: usize, path: &str| -> Value {
            let route = &settings["routes"][route];
            assert_eq!(route["matches"][0]["path"]["exact"], path);
            assert_eq!(route["policies"]["apiKey"], settings["llm"]["policies"]["apiKey"]);
            let body = route["policies"]["directResponse"]["body"].as_str().unwrap();
            serde_json::from_str::<Value>(body).unwrap()["data"].take()
        };
        assert_eq!(
            answer(1, "/v1/models"),
            json!([
                {"id": "gpt-sol-plan", "object": "model", "display_name": "GPT Sol (subscription)", "description": "gpt-sol.1",
                    "mode": "a-plan"},
                {"id": "gpt-old-name", "object": "model", "display_name": "Old", "mode": "responses"},
                {"id": "gpt-sol", "object": "model", "display_name": "GPT Sol (by key)", "description": "gpt-sol.1",
                    "mode": "responses"},
                {"id": "low", "object": "model", "display_name": "low", "mode": "chat"},
            ])
        );
        assert_eq!(
            answer(2, "/v1/model/info"),
            json!([{"model_name": "gpt-sol-plan", "litellm_params": {"model": "openai/a-plan/gpt-sol-1"}}])
        );
    }

    #[test]
    fn a_caller_or_provider_without_its_secret_is_not_served() {
        let settings = rendered(LIST, &["writer"]).unwrap();
        assert_eq!(
            settings["llm"]["policies"]["apiKey"]["keys"].as_array().unwrap().len(),
            1
        );
        assert_eq!(settings["llm"]["models"].as_array().unwrap().len(), 1); // the plan's, which needs no key of ours
        assert_eq!(settings["llm"]["virtualModels"], json!([]));
    }

    #[test]
    fn a_streamed_answer_is_not_held_back() {
        // agentgateway reads a whole answer as soon as an expression names its body.
        assert!(!all().to_string().contains("response.body"));
    }

    #[test]
    fn a_model_whose_thinking_nobody_confirmed_is_not_said_to_think() {
        for (thinking, tags) in [
            ("{levels: [low]}", json!(["adaptive_thinking"])),
            ("unknown", Value::Null),
        ] {
            let list = LIST.replace("{levels: [low]}", thinking);
            let settings = rendered(&list, &["claude"]).unwrap();
            let prices = &settings["config"]["modelCatalog"][0]["inline"]["providers"];
            assert_eq!(prices["anthropic"]["models"]["claude-1"]["tags"], tags);
        }
    }

    #[test]
    fn a_retired_model_is_not_served() {
        let settings = all();
        assert!(named(&settings, "gpt-gone").is_empty());
        let targets = &settings["llm"]["virtualModels"][0]["routing"]["failover"]["targets"];
        assert_eq!(targets, &json!([{"model": "gpt-old-name", "priority": 0}]));
    }

    #[test]
    fn a_wrong_model_list_is_refused_and_not_quoted() {
        for (right, wrong) in [
            ("model_groups:", "groups:"),
            ("model_groups: {low: [gpt-gone, gpt-old-name]}", "model_groups: {}"),
            ("low: ", "gpt-sol: "),
            ("[gpt-gone, gpt-old-name]", "gpt-planted"),
            ("[gpt-gone, gpt-old-name]", "[gpt-planted, gpt-old-name]"),
            ("[gpt-gone, gpt-old-name]", "[gpt-old-name, gpt-old-name]"),
            ("[gpt-gone, gpt-old-name]", "[gpt-gone]"),
            ("api.openai.com, cost", "planted, cost"),
            ("id: gpt-old-name", "id: gpt-sol"),
            ("id: gpt-gone", "id: gpt-sol"),
            ("status: deprecated", "status: planted"),
            ("until: 2028-01-01", "until: null"),
            ("{model: responses/gpt-sol-1,", "{model: responses/gpt-planted,"),
            (
                "{model: responses/gpt-sol-1,",
                "{until: 2028-01-01, model: responses/gpt-sol-1,",
            ),
            ("  gpt-sol: {v", "  gpt-planted: {v"),
            ("thinking: {levels: [low]}", "thinking: planted"),
            ("model_groups:", "<<: planted\nmodel_groups:"),
        ] {
            let told = rendered(&LIST.replace(right, wrong), &["openai"])
                .err()
                .unwrap()
                .to_string();
            assert!(!told.contains("planted"), "{told}");
        }
    }

    #[test]
    fn a_plan_that_any_key_or_any_program_would_fit_is_refused() {
        for (right, wrong) in [
            (r#"sign_in = "ey""#, r#"sign_in = """#),
            (r#"programs = [""#, r#"programs = ["", ""#),
        ] {
            assert!(CONFIG.contains(right));
            let config = toml::from_str(&CONFIG.replace(right, wrong)).unwrap();
            assert!(render(&config, &List::read(LIST).unwrap(), &BTreeMap::new()).is_err());
        }
    }
}
