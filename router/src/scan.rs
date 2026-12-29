//! Finds the secrets in a request, which it never changes: the request goes on, or it is refused.

use crate::fault::{Fault, Result, Told, end};
use kingfisher_rules::RulesDatabase;
use kingfisher_scanner::{ScanAborted, ScanControl, Scanner, ScannerConfig};
use regex::Regex;
use serde::de::{DeserializeSeed, Deserializer, Error, MapAccess, SeqAccess, Visitor};
use std::{
    collections::BTreeSet,
    fmt::Formatter,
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
        // Now, and not at the first request.
        LazyLock::force(&BLOB);
        LazyLock::force(&ID);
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
        let found = self.found(&Lines::of(body, deadline)?, deadline)?;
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

/// An image or a model's encrypted thoughts, which general rules take for a secret and which take most of a scan's time.
static BLOB: LazyLock<Regex> = LazyLock::new(|| today("_BASE64_BLOB_RE"));
/// An id in the form of a UUID, such as a session's.
static ID: LazyLock<Regex> = LazyLock::new(|| today("_UUID_RE"));

/// The expression that today's scan compiles under this name.
fn today(name: &str) -> Regex {
    let expression = || {
        let (_, from) = TODAY.split_once(&format!("\n{name} = re.compile("))?;
        let (expression, rest) = from.trim_start().strip_prefix("r\"")?.split_once('"')?;
        let whole = !expression.is_empty() && rest.trim_start().starts_with(')');
        whole.then(|| Regex::new(expression).ok())?
    };
    expression().unwrap_or_else(|| end("what isn't scanned"))
}

/// The text without what isn't scanned. Python and Rust differ on which signs beyond ASCII are part of a word, and a word's end
/// is the end of an id. So an id next to such a sign is scanned.
fn scanned(text: &str) -> String {
    let text = BLOB.replace_all(text, "[left out]");
    let ascii = |sign: Option<char>| sign.is_none_or(|sign| sign.is_ascii());
    let (mut out, mut done) = (String::new(), 0);
    for id in ID.find_iter(&text) {
        if ascii(text[..id.start()].chars().next_back()) && ascii(text[id.end()..].chars().next()) {
            out.extend([&text[done..id.start()], "[left out]"]);
            done = id.end();
        }
    }
    out + &text[done..]
}

/// What is scanned of a request.
struct Lines {
    /// Every text, each on a line behind the name of its field, which can tell that it is a secret, and one in a list behind
    /// the name of the list. `krepis.session_dlp` scans these lines.
    texts: String,
    /// Every name.
    names: String,
    deadline: Instant,
}

impl Lines {
    fn of(body: &[u8], deadline: Instant) -> Result<String> {
        let (texts, names) = Default::default();
        let mut lines = Self { texts, names, deadline };
        let mut from = serde_json::Deserializer::from_slice(body);
        let read = Field(&mut lines, "\"\"")
            .deserialize(&mut from)
            .and_then(|()| from.end());
        lines.limits()?;
        read.told("the body")?;
        Ok(lines.texts + &lines.names)
    }

    fn limits(&self) -> Result<()> {
        if Instant::now() >= self.deadline {
            return Err(too_slow());
        }
        if self.texts.len() + self.names.len() > LONGEST {
            return Err(Fault::new("a request that is too long to scan"));
        }
        Ok(())
    }
}

/// Reads a value into the lines, behind the name of its field in quotation marks.
struct Field<'a>(&'a mut Lines, &'a str);

impl<'de> DeserializeSeed<'de> for Field<'_> {
    type Value = ();

    fn deserialize<D: Deserializer<'de>>(self, from: D) -> std::result::Result<(), D::Error> {
        from.deserialize_any(self)
    }
}

impl<'de> Visitor<'de> for Field<'_> {
    type Value = ();

    fn expecting(&self, to: &mut Formatter) -> std::fmt::Result {
        to.write_str("JSON")
    }

    fn visit_str<E: Error>(self, text: &str) -> std::result::Result<(), E> {
        self.0.texts.extend([self.1, " = ", &scanned(text), "\n"]);
        self.0.limits().map_err(E::custom)
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut list: A) -> std::result::Result<(), A::Error> {
        while list.next_element_seed(Field(self.0, self.1))?.is_some() {}
        Ok(())
    }

    fn visit_map<A: MapAccess<'de>>(self, mut fields: A) -> std::result::Result<(), A::Error> {
        while let Some(name) = fields.next_key::<String>()? {
            self.0.names.extend([&scanned(&name), "\n"]);
            self.0.limits().map_err(Error::custom)?;
            let name = serde_json::to_string(&name).map_err(Error::custom)?;
            fields.next_value_seed(Field(self.0, &scanned(&name)))?;
        }
        Ok(())
    }

    fn visit_unit<E>(self) -> std::result::Result<(), E> {
        Ok(())
    }

    fn visit_bool<E>(self, _: bool) -> std::result::Result<(), E> {
        Ok(())
    }

    fn visit_i64<E>(self, _: i64) -> std::result::Result<(), E> {
        Ok(())
    }

    fn visit_u64<E>(self, _: u64) -> std::result::Result<(), E> {
        Ok(())
    }

    fn visit_f64<E>(self, _: f64) -> std::result::Result<(), E> {
        Ok(())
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
        ] {
            assert!(found(&body), "{body}");
        }
    }

    #[test]
    fn a_model_name_or_an_id_refuses_no_request() {
        for body in [
            r#"{"input":"\\ud83d, \ud83d\ude00", "n": [1, -1, 0.5, null, true, 18446744073709551617]}"#,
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
        for body in [
            r#"{"input": "a\uZZZZb"}"#,
            r#"{"input": "half an emoji \ud83d"}"#,
            r#"{"input": "a"} "b""#,
            &long,
            &image,
        ] {
            assert!(SCAN.rules(body.as_bytes(), soon()).is_err());
        }
        let now = Instant::now();
        assert!(Lines::of(br#"{"input": "a"}"#, now).is_err());
        assert!(SCAN.found("text", now).is_err());
        assert!(SCAN.rules(b"1", now).is_err());
    }

    #[test]
    fn a_text_is_scanned_behind_the_name_of_its_field_and_a_name_last() {
        let body = br#"{"a \"b\"": ["x", {"c": 0.5, "d": "y\nz"}, "w"], "a": {"a": "v"}}"#;
        let lines = Lines::of(body, soon()).unwrap();
        let texts = [
            "\"a \\\"b\\\"\" = x",
            "\"d\" = y",
            "z",
            "\"a \\\"b\\\"\" = w",
            "\"a\" = v",
        ];
        assert_eq!(
            lines.lines().collect::<Vec<_>>(),
            [&texts[..], &["a \"b\"", "c", "d", "a", "a"]].concat()
        );
    }

    #[test]
    fn only_a_whole_id_or_a_long_run_is_left_out() {
        let (id, run) = ("0f8fad5b-d9cb-469f-a165-70867728950e", "A".repeat(2000));
        for left_out in [id, &run] {
            assert_eq!(scanned(left_out), "[left out]");
        }
        assert_eq!(scanned(&format!("\u{201c}{run}\u{201d}")), "\u{201c}[left out]\u{201d}");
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
