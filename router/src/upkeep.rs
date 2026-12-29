//! What the router needs from outside. The keys are read once, when it starts, and stand in agentgateway's settings. The
//! model list is kept true while it runs.

use crate::{
    config::Config,
    fault::{Fault, Result, Told},
    serve::log,
    settings,
};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    io::Write,
    path::{Path, PathBuf},
    process::Command,
    thread,
    time::Duration,
};
use tokio::sync::oneshot;

const EVERY: Duration = Duration::from_secs(60);

pub struct Upkeep {
    config: Config,
    /// By the name of its parameter.
    secrets: BTreeMap<String, String>,
}

impl Upkeep {
    /// Reads the keys, writes the settings, and starts the rounds. Without AWS or a right model list there is no router:
    /// whatever started the program tries again.
    /// What it returns is over when the rounds are.
    pub fn start(config: Config) -> Result<oneshot::Receiver<()>> {
        let upkeep = Self::new(config, &Aws("aws".into()))?;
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

    fn new(config: Config, aws: &Aws) -> Result<Self> {
        let secrets = aws.parameters(&names(&config))?;
        let upkeep = Self { config, secrets };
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
    fn round(&self) -> Vec<Fault> {
        let mut failed = Vec::new();
        let missing = names(&self.config)
            .into_iter()
            .filter(|name| !self.secrets.contains_key(*name));
        failed.extend(missing.map(|name| Fault::new(format!("no parameter {name}"))));
        failed.extend(self.write_settings().err());
        if failed.is_empty() {
            failed.extend(fs::write(self.config.directory.join("kept"), "").told("kept").err());
        }
        failed
    }
}

/// The parameters with the secrets.
fn names(config: &Config) -> BTreeSet<&String> {
    let callers = config.callers.values();
    callers
        .chain(config.providers.values().map(|provider| &provider.key))
        .collect()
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

/// Readers see the old file or the new one, and never a part. Only its owner may read it.
fn write(path: &Path, text: &str) -> Result<()> {
    if fs::read_to_string(path).is_ok_and(|now| now == text) {
        return Ok(());
    }
    let what = format!("writing {}", path.display());
    let mut file = tempfile::NamedTempFile::new_in(path.parent().told("no directory")?).told(&what)?;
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
models = "@/list.yaml"
directory = "@"
[agentgateway]
[callers]
stays = "stays"
leaves = "leaves"
[providers."example.com"]
address = "https://example.com"
kind = "anthropic"
key = "key"
"#;
    const LIST: &str = "{models: [], keywords: {}, model_groups: {}}";

    /// Its aws command answers with the file `ssm`, and fails without one.
    fn folder() -> tempfile::TempDir {
        let folder = tempfile::tempdir().unwrap();
        let aws = folder.path().join("aws");
        let program = "#!/bin/sh\nfor a; do case $a in ssm) exec cat \"$(dirname \"$0\")/$a\";; esac; done\n";
        fs::write(folder.path().join("list.yaml"), LIST).unwrap();
        fs::write(&aws, program).unwrap();
        fs::set_permissions(&aws, fs::Permissions::from_mode(0o700)).unwrap();
        folder
    }

    fn has(folder: &Path, unknown: &[&str]) {
        let all = json!([{"Name": "stays", "Value": "stays-0123456789"}, {"Name": "key", "Value": "a-key"}]);
        let answer = json!({"Parameters": all, "InvalidParameters": unknown});
        fs::write(folder.join("ssm"), answer.to_string()).unwrap();
    }

    fn start(folder: &Path) -> Result<Upkeep> {
        let config = CONFIG.replace('@', folder.to_str().unwrap());
        Upkeep::new(toml::from_str(&config).unwrap(), &Aws(folder.join("aws")))
    }

    fn failed(upkeep: &Upkeep) -> Vec<String> {
        upkeep.round().iter().map(Fault::to_string).collect()
    }

    #[test]
    fn what_aws_does_not_say_starts_no_router() {
        let folder = folder();
        let refused = || start(folder.path()).err().unwrap().to_string();
        assert_eq!(refused(), "aws ssm get-parameters: no code, exit 1");
        has(folder.path(), &[]);
        assert_eq!(refused(), "AWS's answer leaves out 1 parameters");
        assert!(!folder.path().join("settings.json").exists());
    }

    #[test]
    fn a_wrong_model_list_changes_nothing_and_is_told() {
        let folder = folder();
        let read = |name: &str| fs::read_to_string(folder.path().join(name)).unwrap();
        has(folder.path(), &["leaves"]);
        let upkeep = start(folder.path()).unwrap();
        let settings = read("settings.json");
        assert_eq!(settings.matches("keyHash").count(), 1);
        fs::write(folder.path().join("list.yaml"), "{models: []}").unwrap();
        let expected = [
            "no parameter leaves",
            "the model list has a field that is missing or of another kind: JSON, line 0 column 0",
        ];
        assert_eq!(failed(&upkeep), expected);
        assert_eq!(read("settings.json"), settings);
        assert!(!folder.path().join("kept").exists());
    }
}
