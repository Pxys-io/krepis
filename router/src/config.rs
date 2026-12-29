//! What an operator says about one router. No secret is in it, only where each is kept. A path in it that isn't absolute
//! starts at its own folder.

use serde::{Deserialize, Serialize};
use std::{collections::BTreeMap, net::SocketAddr, ops::Deref, path::PathBuf};
use ureq::http::Uri;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    /// Where agentgateway asks for the scan of a request.
    pub scan: SocketAddr,
    /// Where `krepis.scan_server` runs, which does that scan.
    pub scan_server: SocketAddr,
    /// The model list.
    pub models: PathBuf,
    /// For settings.json, which holds the keys, and the tokens that it names. Nobody but agentgateway may read it.
    pub directory: PathBuf,
    /// The command that publishes an alert when a request is refused for a secret. Without it only the log says so.
    #[serde(default)]
    pub alert: Vec<String>,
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

/// Where credentials are sent to: nowhere over an open line, except on this host itself.
#[derive(Clone, Deserialize, Serialize)]
#[serde(try_from = "String")]
pub struct Address(String);

impl TryFrom<String> for Address {
    type Error = &'static str;

    fn try_from(text: String) -> Result<Self, Self::Error> {
        let safe = text.parse::<Uri>().is_ok_and(|uri| match uri.scheme_str() {
            Some("https") => uri.host().is_some_and(|host| !host.is_empty()),
            Some("http") => uri.host() == Some("127.0.0.1"),
            _ => false,
        });
        if safe {
            Ok(Self(text))
        } else {
            Err("an address has to begin with https://")
        }
    }
}

impl Deref for Address {
    type Target = str;

    fn deref(&self) -> &str {
        &self.0
    }
}

#[derive(Deserialize)]
#[serde(try_from = "Given")]
pub struct Provider {
    pub address: Address,
    pub kind: Kind,
    pub credential: Credential,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Given {
    address: Address,
    kind: Kind,
    credential: Credential,
}

impl TryFrom<Given> for Provider {
    type Error = &'static str;

    fn try_from(given: Given) -> Result<Self, Self::Error> {
        let Given {
            address,
            kind,
            credential,
        } = given;
        if kind != Kind::Anthropic && matches!(credential, Credential::SignIn(_)) {
            return Err("only Anthropic takes a sign_in");
        }
        Ok(Self {
            address,
            kind,
            credential,
        })
    }
}

/// What the provider takes from us.
#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Credential {
    /// The parameter with its key.
    Key(String),
    SignIn(SignIn),
}

impl Credential {
    /// The parameter that the provider can't be used without.
    pub fn parameter(&self) -> &String {
        match self {
            Self::Key(name) => name,
            Self::SignIn(with) => &with.ids,
        }
    }
}

#[derive(Clone, Copy, Deserialize, PartialEq)]
#[serde(rename_all = "lowercase")]
pub enum Kind {
    Anthropic,
    Openai,
    Deepinfra,
}

/// Anthropic's sign-in with a proof that AWS gives of this host's role, instead of a key.
#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SignIn {
    pub address: Address,
    pub audience: String,
    /// The parameter with the ids that the exchange needs, as JSON.
    pub ids: String,
}

/// A subscription: its maker's own program brings the sign-in, and the router passes it on and keeps none of it.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Plan {
    pub address: Address,
    pub kind: Kind,
    /// The keywords of the model list that the plan has.
    pub keywords: Vec<String>,
    /// How that program's user-agent begins. It has another name when a program of ours starts it.
    pub programs: Vec<String>,
    /// How the sign-in begins, which tells it from a key.
    pub sign_in: String,
    /// When new work may start on it. Without this the plan has no line, and the router doesn't say how it stands.
    pub usage: Option<Usage>,
}

/// A plan's use for the week may grow evenly to `percent` at `hours` after the week began, from its beginning or, with a
/// `free` part, from the hour in which that was used up. New work starts below that line, and is refused on it.
#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Usage {
    /// The settings of the plan's meter, which name the record that it writes.
    pub meter: PathBuf,
    pub percent: f64,
    pub hours: f64,
    pub free: Option<Free>,
    /// The header in which the plan's program names its session. One that began in time goes on over the line, for so many
    /// hours.
    pub session: String,
    pub session_hours: f64,
}

/// The part of the week that may be used at any speed.
#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Free {
    pub percent: f64,
    /// The s3 address of the cost table, which has the use at each hour of the week.
    pub history: String,
    /// The plan's name in that table.
    pub model: String,
}

impl Usage {
    pub fn makes_sense(&self) -> bool {
        self.free
            .as_ref()
            .is_none_or(|free| 0.0 < free.percent && free.percent < self.percent)
            && 0.0 < self.percent
            && self.percent <= 100.0
            && 0.0 < self.hours
            && self.hours <= 168.0
            && 0.0 < self.session_hours
            && self.session_hours <= 168.0
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn no_credential_goes_over_an_open_line_and_each_provider_has_one() {
        let provider = |address: &str, kind: &str, credential: &str| {
            let text = format!("address = '{address}'\nkind = '{kind}'\ncredential = {{{credential}}}");
            toml::from_str::<Provider>(&text).is_ok()
        };
        let (key, sign_in) = (
            "key = 'a'",
            "sign_in = {address = 'https://a.example', audience = 'a', ids = 'a'}",
        );
        assert!(provider("https://a.example/v1", "openai", key) && provider("http://127.0.0.1:1", "openai", key));
        assert!(provider("https://a.example", "anthropic", sign_in));
        for address in [
            "http://a.example",
            "http://127.0.0.1@a.example",
            "a.example",
            "https://",
        ] {
            assert!(!provider(address, "openai", key), "{address}");
        }
        for (kind, credential) in [
            ("anthropic", ""),
            ("anthropic", &*format!("{key}, {sign_in}")),
            ("openai", sign_in),
        ] {
            assert!(!provider("https://a.example", kind, credential), "{credential}");
        }
        assert!(!provider(
            "https://a.example",
            "anthropic",
            &sign_in.replace("https", "http")
        ));
    }
}
