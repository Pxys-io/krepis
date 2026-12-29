//! What an operator says about one router. No secret is in it, only where each is kept. A path in it that isn't absolute
//! starts at its own folder.

use serde::Deserialize;
use std::{collections::BTreeMap, net::SocketAddr, path::PathBuf};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    /// Where agentgateway asks for the scan of a request.
    pub scan: SocketAddr,
    /// The model list.
    pub models: PathBuf,
    /// For settings.json, which holds the keys. Nobody but agentgateway may read it.
    pub directory: PathBuf,
    /// Settings of agentgateway that are passed on as they are.
    pub agentgateway: toml::Table,
    /// The parameter with the token of each program that may use the router. It is presented as `sk-` and the token. Every one
    /// may use every model and every plan; which it does is for its own settings to say.
    pub callers: BTreeMap<String, String>,
    /// By the host that the model list gives each model.
    pub providers: BTreeMap<String, Provider>,
    #[serde(default)]
    pub plans: BTreeMap<String, Plan>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Provider {
    pub address: String,
    pub kind: Kind,
    /// The parameter with its key.
    pub key: String,
}

#[derive(Clone, Copy, Deserialize, PartialEq)]
#[serde(rename_all = "lowercase")]
pub enum Kind {
    Anthropic,
    Openai,
    Deepinfra,
}

/// A subscription: its maker's own program brings the sign-in, and the router passes it on and keeps none of it.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Plan {
    pub address: String,
    pub kind: Kind,
    /// The keywords of the model list that the plan has.
    pub keywords: Vec<String>,
    /// How that program's user-agent begins.
    pub program: String,
    /// How the sign-in begins, which tells it from a key.
    pub sign_in: String,
}
