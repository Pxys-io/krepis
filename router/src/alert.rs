//! Tells whoever runs the router that a program sent a secret. The request was refused, but the program goes on sending it.

use crate::fault::{Fault, Result, Told, log};
use serde_json::json;
use std::{
    collections::BTreeSet,
    fs,
    io::ErrorKind,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    thread,
    time::{Duration, Instant},
};

/// The same news goes out once in seven days. `krepis.alerts` keeps count.
const QUIET_MINUTES: &str = "10080";
const LONGEST: Duration = Duration::from_secs(60);

pub struct Alerts {
    /// The command of `krepis.alerts` that publishes, without its arguments.
    command: Vec<String>,
    /// One empty file for each caller and rule that has to be told, named after both. A restart keeps them.
    waiting: PathBuf,
}

impl Alerts {
    pub fn new(command: Vec<String>, directory: &Path) -> Self {
        let waiting = directory.join("refused");
        Self { command, waiting }
    }

    /// One alert for each caller and rule, with the class and key that LiteLLM's has. The next round sends it.
    pub fn refused(&self, caller: &str, rules: &BTreeSet<String>) {
        if self.command.is_empty() {
            return;
        }
        for rule in rules {
            // The scan puts `custom.` before the names that these rules have at LiteLLM, and a class has no dot.
            let rule = rule.trim_start_matches("custom.").replace(['.', ':', '/'], "-");
            let file = self.waiting.join(format!("{caller}:{rule}"));
            if fs::create_dir_all(&self.waiting)
                .and_then(|()| fs::write(file, ""))
                .is_err()
            {
                log("alert failed", json!({"caller": caller, "rule": rule}));
            }
        }
    }

    /// Sends what waits. What couldn't be sent waits on.
    pub fn send(&self) -> Vec<Fault> {
        let files = match fs::read_dir(&self.waiting) {
            Err(error) if error.kind() == ErrorKind::NotFound => return Vec::new(),
            files => files.told("the alerts that wait"),
        };
        let send = |file: std::io::Result<fs::DirEntry>| {
            let file = file.told("an alert that waits")?;
            let name = file.file_name();
            let (caller, rule) = name
                .to_str()
                .and_then(|name| name.rsplit_once(':'))
                .told("an alert's name")?;
            self.publish(caller, rule)?;
            fs::remove_file(file.path()).told("an alert that was sent")
        };
        match files {
            Ok(files) => files.filter_map(|file| send(file).err()).collect(),
            Err(fault) => vec![fault],
        }
    }

    fn publish(&self, caller: &str, rule: &str) -> Result<()> {
        let (program, first) = self.command.split_first().told("no command for alerts")?;
        let key = format!("request-scan:{caller}:{rule}");
        let mut running = Command::new(program)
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
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .told("the command for alerts")?;
        let start = Instant::now();
        while start.elapsed() < LONGEST {
            if let Some(status) = running.try_wait().told("the command for alerts")? {
                let sent = status.success().then_some(());
                return sent.told("the command for alerts failed");
            }
            thread::sleep(Duration::from_millis(50));
        }
        let _ = running.kill();
        let _ = running.wait();
        Err(Fault::new("the command for alerts took too long"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_refused_secret_is_told_also_when_that_failed_at_first_or_the_program_ended() {
        let folder = tempfile::tempdir().unwrap();
        let (log, works) = (folder.path().join("log"), folder.path().join("works"));
        // $0 is the log, $1 the file that makes it work, $2 and $3 are the message.
        let program = r#"echo "$3" >> "$0"; test -e "$1""#;
        let command = ["sh", "-c", program, log.to_str().unwrap(), works.to_str().unwrap()].map(str::to_owned);
        let alerts = || Alerts::new(command.to_vec(), folder.path());
        assert!(alerts().send().is_empty());
        for caller in ["one", "one", "two"] {
            alerts().refused(caller, &["custom.a.rule".to_owned()].into());
        }
        assert_eq!(alerts().send().len(), 2);
        fs::write(&works, "").unwrap();
        assert!(alerts().send().is_empty() && alerts().send().is_empty());
        let told = fs::read_to_string(&log).unwrap();
        let mut told: Vec<_> = told.lines().collect();
        told.sort_unstable();
        let news =
            |caller: &str| format!("Caller {caller} sent a secret; rule: a-rule. The router refused the request.");
        assert_eq!(told, [news("one"), news("one"), news("two"), news("two")]);
    }
}
