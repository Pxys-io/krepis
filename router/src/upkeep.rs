//! What the router needs from outside. The keys are read once, when it starts, and stand in agentgateway's settings. The
//! model list and the tokens are kept true while it runs.

use crate::{
    config::{Config, Credential, SignIn},
    fault::{Fault, Result, Told, log},
    settings,
};
use serde_json::{Map, Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    io::Write,
    os::unix::fs::MetadataExt,
    path::{Path, PathBuf},
    process::Command,
    thread,
    time::{Duration, Instant},
};
use tokio::sync::oneshot;

const EVERY: Duration = Duration::from_secs(60);
/// The proof that is traded once for a token. It may not outlive the credentials of this host's role, and a host gets new ones
/// five minutes before the old ones end.
const PROOF_SECONDS: &str = "300";

pub struct Upkeep {
    config: Config,
    aws: Aws,
    /// By the name of its parameter.
    secrets: BTreeMap<String, String>,
    /// By provider: the token, and when to get the next one.
    tokens: BTreeMap<String, (String, Instant)>,
}

impl Upkeep {
    /// Reads the keys, writes the settings, and starts the rounds. Without AWS or a right model list there is no router:
    /// whatever started the program tries again.
    /// What it returns is over when the rounds are.
    pub fn start(config: Config) -> Result<oneshot::Receiver<()>> {
        let mut upkeep = Self::new(config, Aws("aws".into()))?;
        let (alive, ended) = oneshot::channel();
        thread::spawn(move || {
            let _alive = alive;
            let mut before = None;
            loop {
                let failed: Vec<_> = upkeep.round().iter().map(Fault::to_string).collect();
                if before.as_ref() != Some(&failed) {
                    log("upkeep", json!({"failed": failed}));
                    before = Some(failed);
                }
                thread::sleep(EVERY);
            }
        });
        Ok(ended)
    }

    fn new(config: Config, aws: Aws) -> Result<Self> {
        let mut secrets = aws.parameters(&names(&config))?;
        let sign_ins = config.providers.values().map(|provider| &provider.credential);
        let ids: BTreeSet<_> = sign_ins
            .filter(|credential| matches!(credential, Credential::SignIn(_)))
            .map(Credential::parameter)
            .collect();
        // One that no header can carry is told as one that isn't there.
        secrets.retain(|name, value| ids.contains(name) || usable(value));
        for (host, provider) in &config.providers {
            if let Credential::SignIn(_) = provider.credential {
                // agentgateway doesn't start while a file that its settings name isn't there.
                let file = settings::token_file(&config.directory, host);
                let token = fs::read_to_string(&file).unwrap_or_else(|_| "none yet".into());
                write(Path::new(&file), &token)?;
            }
        }
        let upkeep = Self {
            config,
            aws,
            secrets,
            tokens: BTreeMap::new(),
        };
        upkeep.write_settings()?;
        Ok(upkeep)
    }

    /// agentgateway reads them again when they change. A model list that is wrong changes nothing.
    fn write_settings(&self) -> Result<()> {
        let list = fs::read_to_string(&self.config.models).told("the model list")?;
        let settings = settings::render(&self.config, &settings::List::read(&list)?, &self.secrets)?;
        write(&self.config.directory.join("settings.json"), &settings.to_string())
    }

    /// Everything in it that failed is tried again in the next one, and keeps nothing else from being done. The file
    /// `kept` is as old as the last round in which nothing failed.
    fn round(&mut self) -> Vec<Fault> {
        let mut failed = Vec::new();
        let missing = names(&self.config)
            .into_iter()
            .filter(|name| !self.secrets.contains_key(*name));
        failed.extend(missing.map(|name| Fault::new(format!("no usable parameter {name}"))));
        failed.extend(self.write_settings().err());
        self.sign_in(&mut failed);
        if failed.is_empty() {
            failed.extend(fs::write(self.config.directory.join("kept"), "").told("kept").err());
        }
        failed
    }

    /// A new token for each provider without a key, once half of the old one's time is over.
    fn sign_in(&mut self, failed: &mut Vec<Fault>) {
        for (host, provider) in &self.config.providers {
            let Credential::SignIn(with) = &provider.credential else {
                continue;
            };
            let Some(ids) = self.secrets.get(&with.ids) else {
                continue;
            };
            if self.tokens.get(host).is_none_or(|(_, renew)| Instant::now() >= *renew) {
                match signed_in(&self.aws, with, ids) {
                    Ok((token, seconds)) => {
                        let renew = Instant::now() + Duration::from_secs(seconds / 2);
                        self.tokens.insert(host.clone(), (token, renew));
                        log("signed_in", json!({"provider": host, "seconds": seconds}));
                    }
                    Err(fault) => failed.push(Fault::new(format!("sign-in at {host}: {fault}"))),
                }
            }
            // In each round, so that a full disk costs no second proof.
            if let Some((token, _)) = self.tokens.get(host) {
                let file = settings::token_file(&self.config.directory, host);
                failed.extend(write(Path::new(&file), token).err());
            }
        }
    }
}

/// The parameters with the secrets.
fn names(config: &Config) -> BTreeSet<&String> {
    let callers = config.callers.values();
    callers
        .chain(
            config
                .providers
                .values()
                .map(|provider| provider.credential.parameter()),
        )
        .collect()
}

/// Whether it can be a key or a token.
fn usable(secret: &str) -> bool {
    !secret.is_empty() && secret.bytes().all(|b| b.is_ascii_graphic())
}

/// Trades a proof of this host's role for a token. A proof can be traded only once, so each time has its own.
fn signed_in(aws: &Aws, with: &SignIn, ids: &str) -> Result<(String, u64)> {
    let mut ask: Map<String, Value> = serde_json::from_str(ids).told("its ids")?;
    let proof = aws.ask(&[
        "sts",
        "get-web-identity-token",
        "--audience",
        &with.audience,
        "--signing-algorithm",
        "RS256",
        "--duration-seconds",
        PROOF_SECONDS,
    ])?;
    let proof = proof["WebIdentityToken"].as_str().told("AWS gave no proof")?;
    ask.insert(
        "grant_type".into(),
        "urn:ietf:params:oauth:grant-type:jwt-bearer".into(),
    );
    ask.insert("assertion".into(), proof.into());
    let agent = ureq::Agent::new_with_config(
        ureq::Agent::config_builder()
            .timeout_global(Some(Duration::from_secs(30)))
            .build(),
    );
    let mut answer = agent.post(&*with.address).send_json(&ask).told("the exchange")?;
    let answer: Value = answer.body_mut().read_json().told("the answer")?;
    let token = answer["access_token"].as_str().filter(|token| usable(token));
    let seconds = answer["expires_in"].as_u64().filter(|seconds| *seconds >= 120);
    let (token, seconds) = token.zip(seconds).told("no usable token that lasts in the answer")?;
    Ok((token.into(), seconds))
}

/// The AWS command.
struct Aws(PathBuf);

impl Aws {
    /// Those that exist. An answer that leaves one out without saying that it doesn't exist is a failure.
    fn parameters(&self, names: &BTreeSet<&String>) -> Result<BTreeMap<String, String>> {
        let names: Vec<_> = names.iter().map(|name| name.as_str()).collect();
        let mut found = BTreeMap::new();
        for names in names.chunks(10) {
            let answer = self.ask(&[&["ssm", "get-parameters", "--with-decryption", "--names"], names].concat())?;
            let mut open: BTreeSet<_> = names.iter().copied().collect();
            for name in answer["InvalidParameters"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(Value::as_str)
            {
                open.remove(name);
            }
            for parameter in answer["Parameters"].as_array().into_iter().flatten() {
                let (name, value) = (parameter["Name"].as_str(), parameter["Value"].as_str());
                let (name, value) = name.zip(value).told("half a parameter in AWS's answer")?;
                open.remove(name);
                found.insert(name.into(), value.trim().into());
            }
            if !open.is_empty() {
                return Err(Fault::new(format!("AWS's answer leaves out {} parameters", open.len())));
            }
        }
        Ok(found)
    }

    /// What the AWS command answers. Of its error text only the error's code is told.
    fn ask(&self, arguments: &[&str]) -> Result<Value> {
        let done = Command::new(&self.0)
            .args([
                "--output",
                "json",
                "--cli-connect-timeout",
                "5",
                "--cli-read-timeout",
                "20",
            ])
            .args(arguments)
            .output()
            .told("the aws command")?;
        let what = format!("aws {} {}", arguments[0], arguments[1]);
        if !done.status.success() {
            let text = String::from_utf8_lossy(&done.stderr);
            let code = text
                .split_once("An error occurred (")
                .and_then(|(_, rest)| rest.split_once(')'));
            let code = code
                .map(|(code, _)| code)
                .filter(|code| code.bytes().all(|b| b.is_ascii_alphanumeric()));
            let exit = done.status.code().unwrap_or(-1);
            return Err(Fault::new(format!(
                "{what}: {}, exit {exit}",
                code.unwrap_or("no code")
            )));
        }
        serde_json::from_slice(&done.stdout).told(&what)
    }
}

/// Readers see the old file or the new one, and never a part. Only its owner may read it: one that is the same but was opened
/// to others is replaced too.
fn write(path: &Path, text: &str) -> Result<()> {
    let what = format!("writing {}", path.display());
    let mut file = tempfile::NamedTempFile::new_in(path.parent().told("no directory")?).told(&what)?;
    let new = file.as_file().metadata().told(&what)?;
    let as_new = fs::symlink_metadata(path).is_ok_and(|now| (now.uid(), now.mode()) == (new.uid(), new.mode()));
    if as_new && fs::read_to_string(path).is_ok_and(|now| now == text) {
        return Ok(());
    }
    file.write_all(text.as_bytes()).told(&what)?;
    file.persist(path).told(&what)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    const CONFIG: &str = r#"
scan = "127.0.0.1:1"
scan_server = "127.0.0.1:2"
models = "@/list.yaml"
directory = "@"
[agentgateway]
[callers]
stays = "stays"
leaves = "leaves"
[providers."sign-in.example"]
address = "https://sign-in.example"
kind = "anthropic"
credential = {sign_in = {address = "http://EXCHANGE", audience = "x", ids = "ids"}}
"#;
    const LIST: &str = "{models: [{id: a, name: A, model: a-1, status: active, upstream_host: sign-in.example, \
        cost_per_1m_input: 1, cost_per_1m_output: 1}], keywords: {}, model_groups: {low: [a]}}";

    /// Its aws command answers with the file `ssm` or `sts`, and fails without one.
    fn folder() -> tempfile::TempDir {
        let folder = tempfile::tempdir().unwrap();
        let aws = folder.path().join("aws");
        let program = "#!/bin/sh\nfor a; do case $a in ssm|sts) exec cat \"$(dirname \"$0\")/$a\";; esac; done\n";
        fs::write(folder.path().join("list.yaml"), LIST).unwrap();
        fs::write(&aws, program).unwrap();
        fs::set_permissions(&aws, fs::Permissions::from_mode(0o700)).unwrap();
        folder
    }

    fn has(folder: &Path, unknown: &[&str]) {
        let all =
            json!([{"Name": "stays", "Value": "stays-0123456789"}, {"Name": "ids", "Value": "{\"rule\": \"r\"}"}]);
        let answer = json!({"Parameters": all, "InvalidParameters": unknown});
        fs::write(folder.join("ssm"), answer.to_string()).unwrap();
    }

    fn start(folder: &Path, exchange: &str) -> Result<Upkeep> {
        let config = CONFIG
            .replace('@', folder.to_str().unwrap())
            .replace("EXCHANGE", exchange);
        Upkeep::new(toml::from_str(&config).unwrap(), Aws(folder.join("aws")))
    }

    fn failed(upkeep: &mut Upkeep) -> Vec<String> {
        upkeep.round().iter().map(Fault::to_string).collect()
    }

    #[test]
    fn what_aws_does_not_say_starts_no_router() {
        let folder = folder();
        let refused = || start(folder.path(), "127.0.0.1:1").err().unwrap().to_string();
        assert_eq!(refused(), "aws ssm get-parameters: no code, exit 1");
        has(folder.path(), &[]);
        assert_eq!(refused(), "AWS's answer leaves out 1 parameters");
        assert!(!folder.path().join("settings.json").exists());
    }

    #[test]
    fn a_blank_or_broken_secret_is_told_as_missing() {
        let folder = folder();
        for secret in ["", " \n", "two words", "l\u{e4}ngst"] {
            let all = json!([{"Name": "stays", "Value": secret}, {"Name": "ids", "Value": "{}"}]);
            let answer = json!({"Parameters": all, "InvalidParameters": ["leaves"]});
            fs::write(folder.path().join("ssm"), answer.to_string()).unwrap();
            let failed = failed(&mut start(folder.path(), "127.0.0.1:1").unwrap());
            assert!(failed.contains(&"no usable parameter stays".into()), "{failed:?}");
        }
    }

    #[test]
    fn a_wrong_model_list_or_a_failed_sign_in_changes_nothing_and_is_told() {
        let folder = folder();
        let read = |name: &str| fs::read_to_string(folder.path().join(name)).unwrap();
        has(folder.path(), &["leaves"]);
        let mut upkeep = start(folder.path(), "127.0.0.1:1").unwrap();
        let settings = read("settings.json");
        assert_eq!(settings.matches("keyHash").count(), 3); // one caller, for the models and for both lists
        fs::write(folder.path().join("list.yaml"), "{models: []}").unwrap();
        let expected = [
            "no usable parameter leaves",
            "the model list has a field that is missing or of another kind: JSON, line 0 column 0",
            "sign-in at sign-in.example: aws sts get-web-identity-token: no code, exit 1",
        ];
        assert_eq!(failed(&mut upkeep), expected);
        assert_eq!(
            (read("settings.json"), read("sign-in.example.token")),
            (settings, "none yet".into())
        );
        assert!(!folder.path().join("kept").exists());
    }

    #[test]
    fn a_proof_is_traded_once_and_its_token_is_there_for_agentgateway() {
        let folder = folder();
        has(folder.path(), &["leaves"]);
        fs::write(folder.path().join("sts"), r#"{"WebIdentityToken": "a-proof"}"#).unwrap();
        let exchange = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let address = exchange.local_addr().unwrap().to_string();
        let asked = thread::spawn(move || {
            let (mut asked, _) = exchange.accept().unwrap();
            let (mut text, mut part) = (String::new(), [0; 4096]);
            while !text.contains("a-proof") {
                let length = std::io::Read::read(&mut asked, &mut part).unwrap();
                text += std::str::from_utf8(&part[..length]).unwrap();
            }
            let token = r#"{"access_token": "a-token", "expires_in": 3600}"#;
            write!(
                asked,
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n{token}",
                token.len()
            )
            .unwrap();
            text
        });
        let mut upkeep = start(folder.path(), &address).unwrap();
        assert_eq!(failed(&mut upkeep), ["no usable parameter leaves"]);
        let asked: Value = serde_json::from_str(asked.join().unwrap().split_once("\r\n\r\n").unwrap().1).unwrap();
        assert_eq!((&asked["rule"], &asked["assertion"]), (&json!("r"), &json!("a-proof")));
        let file = folder.path().join("sign-in.example.token");
        fs::remove_file(&file).unwrap();
        assert_eq!(failed(&mut upkeep), ["no usable parameter leaves"]); // nobody is there to trade a second one
        assert_eq!(fs::read_to_string(&file).unwrap(), "a-token");
        fs::set_permissions(&file, fs::Permissions::from_mode(0o644)).unwrap();
        assert_eq!(failed(&mut upkeep), ["no usable parameter leaves"]);
        assert_eq!(fs::metadata(&file).unwrap().permissions().mode() & 0o777, 0o600);
    }
}
