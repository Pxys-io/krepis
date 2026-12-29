//! Tells whoever runs the router that a program sent a secret. The request was refused, but the program goes on sending it.

use crate::fault::log;
use serde_json::json;
use std::{
    collections::{BTreeMap, BTreeSet},
    process::Command,
    sync::{Mutex, PoisonError},
    time::{Duration, Instant},
};

const AGAIN: Duration = Duration::from_secs(24 * 3600);
/// The same news goes out once in seven days. `krepis.alerts` keeps count, so that a restart doesn't repeat it.
const QUIET_MINUTES: &str = "10080";

pub struct Alerts {
    /// The command of `krepis.alerts` that publishes, without its arguments.
    command: Vec<String>,
    told: Mutex<BTreeMap<(String, String), Instant>>,
}

impl Alerts {
    pub fn new(command: Vec<String>) -> Self {
        let told = Mutex::default();
        Self { command, told }
    }

    /// One alert for each caller and rule, with the class and key that LiteLLM's has. It takes as long as the command does.
    pub fn refused(&self, caller: &str, rules: &BTreeSet<String>) {
        for rule in rules {
            // The scan puts `custom.` before the names that these rules have at LiteLLM, and a class has no dot.
            let rule = rule.trim_start_matches("custom.").replace('.', "-");
            let news = (caller.to_owned(), rule.clone());
            let mut told = self.told.lock().unwrap_or_else(PoisonError::into_inner);
            told.retain(|_, at| at.elapsed() < AGAIN);
            let known = told.contains_key(&news);
            told.entry(news.clone()).or_insert_with(Instant::now);
            drop(told);
            if !known && !self.publish(caller, &rule) {
                log("alert failed", json!({"caller": caller, "rule": rule}));
                self.told.lock().unwrap_or_else(PoisonError::into_inner).remove(&news);
            }
        }
    }

    fn publish(&self, caller: &str, rule: &str) -> bool {
        let Some((program, first)) = self.command.split_first() else {
            return true;
        };
        let key = format!("request-scan:{caller}:{rule}");
        let done = Command::new(program)
            .args(first)
            .args([
                "--message",
                &format!("Caller {caller} sent a secret; rule: {rule}. The router refused the request."),
                "--severity",
                "warning",
                "--source",
                "router-request-scan",
                "--alert-class",
                &format!("router-request-scan-{caller}-{rule}"),
                "--dedup-key",
                &key,
                "--identity-key",
                &key,
                "--dedup-window-min",
                QUIET_MINUTES,
                "--impact",
                &format!("{caller}'s request stopped there. No provider got the secret."),
                "--action",
                &format!(
                    "Find where {caller} puts a secret in its prompt, take it out, and rotate it if it was stored."
                ),
                "--auto-fix",
                "The router refuses each such request. It can't repair the caller or rotate its secret.",
            ])
            .output();
        done.is_ok_and(|done| done.status.success())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_secret_is_told_once_for_a_caller_and_rule_and_again_when_that_failed() {
        let folder = tempfile::tempdir().unwrap();
        let (log, works) = (folder.path().join("log"), folder.path().join("works"));
        // $0 is the log, $1 the file that makes it work, $2 and $3 are the message.
        let program = r#"echo "$3" >> "$0"; test -e "$1""#;
        let command = ["sh", "-c", program, log.to_str().unwrap(), works.to_str().unwrap()];
        let alerts = Alerts::new(command.map(str::to_owned).into());
        let refused = |caller: &str| alerts.refused(caller, &["custom.a-rule".to_owned()].into());
        refused("one");
        std::fs::write(&works, "").unwrap();
        for caller in ["one", "one", "two"] {
            refused(caller);
        }
        let told = std::fs::read_to_string(&log).unwrap();
        let news =
            |caller: &str| format!("Caller {caller} sent a secret; rule: a-rule. The router refused the request.");
        assert_eq!(Vec::from_iter(told.lines()), [news("one"), news("one"), news("two")]);
    }
}
