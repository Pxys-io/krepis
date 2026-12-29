//! Finds the secrets in a request, which it never changes: the request goes on, or it is refused.

use crate::fault::{Fault, Result, Told, end};
use kingfisher_rules::RulesDatabase;
use kingfisher_scanner::{ScanAborted, ScanControl, Scanner, ScannerConfig};
use regex::{Captures, Regex};
use serde::de::IgnoredAny;
use std::{
    borrow::Cow,
    collections::BTreeSet,
    rc::Rc,
    sync::{Arc, LazyLock},
    time::Instant,
};

/// So is what is read of one that is compressed.
pub const LARGEST_REQUEST: usize = 32 << 20;
/// What is scanned of one request. A list repeats its name before each text, so that can be longer than the request.
const LONGEST: usize = 64 << 20;
/// The rule that takes any random-looking text for a key. gitleaks' own form of it still sees everything.
const GUESS: &str = "betterleaks.generic-api-key";

pub struct Scan(Scanner);

impl Scan {
    pub fn new(rules: RulesDatabase) -> Self {
        LazyLock::force(&NO_SECRET); // now, and not at the first request
        let config = ScannerConfig {
            enable_dedup: false,
            ..Default::default()
        };
        Self(Scanner::with_config(Arc::new(rules), config))
    }

    /// Rules that find a secret in the request, none if there is none. An error says why it can't be scanned, also when that
    /// isn't over by the deadline, and never holds a secret.
    pub fn rules(&self, body: &[u8], deadline: Instant) -> Result<BTreeSet<String>> {
        if body.len() > LARGEST_REQUEST {
            return Err(Fault::new("a request that is too long to scan"));
        }
        let body = std::str::from_utf8(body).told("the body")?;
        let _: IgnoredAny = serde_json::from_str(body).told("the body")?;
        let found = self.found(&lines(body, deadline)?, deadline)?;
        // Here for everything before it: whatever took too long, no late answer lets a request go on.
        if Instant::now() >= deadline {
            return Err(too_slow());
        }
        Ok(found)
    }

    /// Ends the program if the scanner fails, because then no request can be scanned.
    fn found(&self, text: &str, deadline: Instant) -> Result<BTreeSet<String>> {
        let findings = match self
            .0
            .scan_bytes_with_control(text.as_bytes(), &ScanControl::default().with_deadline(deadline))
        {
            Err(error) if error.is::<ScanAborted>() => {
                return Err(too_slow());
            }
            findings => findings.unwrap_or_else(|_| end("the scanner")),
        };
        let visible = findings.into_iter().filter(|finding| finding.rule().visible());
        let real = visible.filter(|finding| !(finding.rule_id == GUESS && is_model_name(&finding.secret)));
        Ok(real.map(|finding| finding.rule_id).collect())
    }
}

fn too_slow() -> Fault {
    Fault::new("a request that takes too long to scan")
}

/// Today's scan, which goes with LiteLLM. What isn't scanned stands there alone until then.
const TODAY: &str = include_str!("../../src/krepis/session_dlp.py");

/// An image or a model's encrypted thoughts, which general rules take for a secret and which take most of a scan's time, and
/// an id in the form of a UUID, such as a session's.
static NO_SECRET: LazyLock<Regex> = LazyLock::new(|| {
    let blob = today("_BASE64_BLOB_RE").zip(today("_UUID_RE"));
    let both = blob.and_then(|(blob, uuid)| Regex::new(&format!("{blob}|{uuid}")).ok());
    both.unwrap_or_else(|| end("what isn't scanned"))
});

/// The expression that today's scan compiles under this name.
fn today(name: &str) -> Option<&'static str> {
    let (_, from) = TODAY.split_once(&format!("\n{name} = re.compile("))?;
    let (expression, rest) = from.trim_start().strip_prefix("r\"")?.split_once('"')?;
    (!expression.is_empty() && rest.trim_start().starts_with(')')).then_some(expression)
}

/// The text without what isn't scanned. Today's expression ends an id at a sign of no word, and the two languages differ on
/// which signs beyond ASCII are part of one. So an id next to such a sign is scanned.
fn scanned(text: &str) -> Cow<'_, str> {
    NO_SECRET.replace_all(text, |found: &Captures| {
        let Some(found) = found.get(0) else {
            return String::new();
        };
        let before = text[..found.start()].chars().next_back();
        let after = text[found.end()..].chars().next();
        if before.into_iter().chain(after).all(|sign| sign.is_ascii()) {
            "[left out]".into()
        } else {
            found.as_str().into()
        }
    })
}

/// Every text of the request, each on a line behind the name of its field, which can tell that it is a secret, and one in a
/// list behind the name of the list. These are the lines that `krepis.session_dlp` scans. After them comes every name.
fn lines(body: &str, deadline: Instant) -> Result<String> {
    let (mut texts, mut names, mut length, mut rest) = (String::new(), String::new(), 0, body);
    let (mut name, mut around): (Rc<str>, Vec<Rc<str>>) = ("\"\"".into(), Vec::new());
    while let Some((between, after)) = rest.split_once('"') {
        if Instant::now() >= deadline {
            return Err(too_slow());
        }
        let text;
        (text, rest) = unescaped(after).told("the body")?;
        for sign in between.chars() {
            match sign {
                '{' | '[' => around.push(Rc::clone(&name)),
                '}' | ']' => name = around.pop().told("the body")?,
                _ => {}
            }
        }
        length += name.len() + text.len();
        if length > LONGEST {
            return Err(Fault::new("a request that is too long to scan"));
        }
        if rest.trim_start().starts_with(':') {
            name = serde_json::to_string(&text).told("a name")?.into();
            names.extend([&scanned(&text), "\n"]);
        } else {
            texts.extend([&scanned(&format!("{name} = {text}")), "\n"]);
        }
    }
    Ok(texts + &names)
}

/// A text of JSON up to its end, and what comes after it. Half an emoji, which a program leaves that cuts a text, becomes the
/// sign for "unreadable", because Rust's texts can't hold it.
fn unescaped(mut rest: &str) -> Option<(String, &str)> {
    let unit = |digits: &str| u16::from_str_radix(digits.get(..4)?, 16).ok();
    let mut text = String::new();
    loop {
        let at = rest.find(['"', '\\'])?;
        text += &rest[..at];
        if rest[at..].starts_with('"') {
            return Some((text, &rest[at + 1..]));
        }
        let mut signs = rest[at + 1..].chars();
        let sign = signs.next()?;
        rest = signs.as_str();
        text.push(match sign {
            'n' => '\n',
            't' => '\t',
            'r' => '\r',
            'b' => '\u{8}',
            'f' => '\u{c}',
            'u' => {
                let first = unit(rest)?;
                rest = &rest[4..];
                let second = rest.strip_prefix("\\u").and_then(unit);
                let both = second.and_then(|second| String::from_utf16(&[first, second]).ok());
                match both.filter(|both| both.chars().count() == 1) {
                    Some(emoji) => {
                        rest = &rest[6..];
                        emoji.chars().next()?
                    }
                    None => char::from_u32(first.into()).unwrap_or(char::REPLACEMENT_CHARACTER),
                }
            }
            itself => itself,
        });
    }
}

/// Such as claude-sonnet-4-6: a family, then only short words and numbers. The rule can take the field's name as well.
fn is_model_name(text: &str) -> bool {
    let mut parts = text.rsplit(['=', ':', ' ', '"']).next().unwrap_or("").split('-');
    let word = |part: &str| {
        part.len() <= 8
            && (part.bytes().all(|b| b.is_ascii_lowercase()) || part.bytes().all(|b| b.is_ascii_digit() || b == b'.'))
    };
    matches!(parts.next(), Some("claude" | "gpt" | "gemini" | "deepseek")) && parts.all(word)
}

#[cfg(test)]
pub mod tests {
    use super::*;
    use serde_json::json;
    use std::{sync::LazyLock, time::Duration};

    // Compiled once. In parts, so that the repository's own secret scan sees no key here.
    pub static SCAN: LazyLock<Arc<Scan>> = LazyLock::new(|| {
        Arc::new(Scan::new(
            RulesDatabase::from_rule_collection(crate::rules::all().unwrap()).unwrap(),
        ))
    });

    pub fn key() -> String {
        format!("sk-ant-{}-{}", "api03", "planted".repeat(3))
    }

    pub fn soon() -> Instant {
        Instant::now() + Duration::from_secs(120)
    }

    fn found(body: &str) -> bool {
        !SCAN.rules(body.as_bytes(), soon()).unwrap().is_empty()
    }

    fn random(seed: usize) -> String {
        let signs = "q7Zp2Lx9Vb4Nc8Rt1Ky6Wm3Hd5".chars().cycle();
        signs.skip(seed).step_by(5).take(64).collect()
    }

    #[test]
    fn a_secret_is_found_wherever_a_request_can_hold_it() {
        let key = key();
        let guess = "q7Zp2Lx9Vb4Nc8Rt1Ky6Wm3Hd5";
        let (begin, end) = (
            concat!("-----BEGIN RSA PRIV", "ATE KEY-----"),
            "-----END RSA PRIVATE KEY-----",
        );
        for body in [
            json!({"messages": [{"content": format!("line one\nkey {key}")}]}).to_string(),
            json!({"input": [{"arguments": json!({"id": key}).to_string()}]}).to_string(),
            json!({"input": {key.clone(): [1, null, true, 0.5]}}).to_string(),
            json!({"api_key": random(0)}).to_string(),
            json!({"password": [concat!("q7Zp2Lx9Vb4N", "$winter42")]}).to_string(),
            json!({"input": format!("{begin}\n{}\n{}\n{end}", random(1), random(2))}).to_string(),
            // The name of the list tells that its last text is a key, also after an object with names of its own.
            json!({"api_keys": [{"note": "a"}, "old", guess]}).to_string(),
            json!({"input": {"command": concat!("curl https", "://example.org -u alice", ":q7Zpa9")}}).to_string(),
            // The provider can take the first of two fields, or the second.
            format!(r#"{{"input": "{key}", "input": "x"}}"#),
            format!(r#"{{"input": "\ud83d {key}"}}"#),
        ] {
            assert!(found(&body), "{body}");
        }
    }

    #[test]
    fn a_model_name_an_id_or_half_an_emoji_refuses_no_request() {
        for body in [
            r#"{"input":"half of one \ud83d, \\ud83d, \ud83d\ude00", "n": [1, -1, 0.5, null, true, 18446744073709551617]}"#,
            r#"{"input":"api key claude-credit-sonnet-4-6 (stream_broken), key claude-sonnet-5, api_key=gemini-3.5-flash"}"#,
            concat!(
                r#"{"input": "hi", "prompt_cache_"#,
                r#"key": "01a2c2d2-7e8f"#,
                "-7502-93c7-b8e8697981c8\"}"
            ),
        ] {
            assert!(!found(body), "{body}");
        }
    }

    #[test]
    fn what_cannot_be_scanned_whole_is_refused() {
        let long = json!({"n ".repeat(1 << 19): vec!["a"; 64]}).to_string();
        // Although an image is left out.
        let image = json!({"data": "A".repeat(LARGEST_REQUEST)}).to_string();
        for body in [r#"{"input": "a\uZZZZb"}"#, r#"{"input": "a"} "b""#, &long, &image] {
            assert!(SCAN.rules(body.as_bytes(), soon()).is_err());
        }
        let now = Instant::now();
        assert!(lines(r#"{"input": "a"}"#, now).is_err());
        assert!(SCAN.found("text", now).is_err());
        assert!(SCAN.rules(b"1", now).is_err());
    }

    #[test]
    fn only_a_whole_id_or_a_long_run_is_left_out() {
        let (id, run) = ("0f8fad5b-d9cb-469f-a165-70867728950e", "A".repeat(2000));
        for left_out in [id, &run] {
            assert_eq!(scanned(left_out), "[left out]");
        }
        for kept in [
            &format!("{id}0"),
            &format!("0{id}"),
            &format!("{id}\u{b2}"),
            &run[1..],
            "words",
        ] {
            assert_eq!(scanned(kept), *kept);
        }
    }
}
