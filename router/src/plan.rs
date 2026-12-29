//! Whether new work may start on a subscription now.
//!
//! `config::Usage` has the rule. The router refuses new work on a plan that is closed. Work that has begun goes on.

use crate::config::Usage;
use serde::{Deserialize, Deserializer, de::Error};
use serde_json::{Map, Value, json};
use std::{
    collections::BTreeMap,
    time::{Duration, SystemTime},
};

/// A record older than this says nothing about now.
const FRESH: Duration = Duration::from_secs(6 * 3600);
/// How long a meter may take to read a new week. Until then nothing starts, but nothing is broken either.
const NEW_WEEK: Duration = Duration::from_secs(3600);
/// Two readings of the beginning of one week can differ by this.
const SAME_WEEK: Duration = Duration::from_secs(2 * 3600);
const HOUR: u64 = 3600;

/// The settings of a plan's meter: where it writes its record now.
#[derive(Deserialize)]
pub struct Meter {
    pub record: String,
}

/// What a plan's meter wrote last.
#[derive(Deserialize)]
pub struct Record {
    #[serde(deserialize_with = "time")]
    utc: SystemTime,
    weekly: Week,
}

#[derive(Deserialize)]
struct Week {
    used_percent: f64,
    #[serde(deserialize_with = "time")]
    week_start: SystemTime,
    #[serde(deserialize_with = "time")]
    resets_at: SystemTime,
}

/// The cost table, as far as it is read here.
#[derive(Deserialize)]
pub struct Table {
    pub usage: Vec<History>,
}

/// What a plan had used at each hour of a week.
#[derive(Clone, Deserialize)]
pub struct History {
    pub model: String,
    #[serde(deserialize_with = "time")]
    week_started_at: SystemTime,
    /// One for each hour from the full one in which the week began, in order. Null where nobody read it.
    used_pct: Map<String, Value>,
}

impl History {
    fn reaches(&self, percent: f64) -> Option<SystemTime> {
        let hour = self
            .used_pct
            .values()
            .position(|used| used.as_f64().is_some_and(|used| used >= percent))?;
        let start = self
            .week_started_at
            .duration_since(SystemTime::UNIX_EPOCH)
            .ok()?
            .as_secs();
        Some(SystemTime::UNIX_EPOCH + Duration::from_secs((start / HOUR + hour as u64) * HOUR))
    }

    fn is_of(&self, week: &Week) -> bool {
        let (a, b) = (self.week_started_at, week.week_start);
        a.max(b) <= a.min(b) + SAME_WEEK
    }
}

fn time<'a, D: Deserializer<'a>>(from: D) -> std::result::Result<SystemTime, D::Error> {
    humantime::parse_rfc3339_weak(&String::deserialize(from)?.replace("+00:00", "Z")).map_err(D::Error::custom)
}

/// What is known of all plans that have a line. Time alone opens or closes one, so how they stand is told anew for each
/// request.
#[derive(Default)]
pub struct Plans(pub BTreeMap<String, Plan>);

/// When each session began, by its plan and its id. Only those that began on an open plan are here. A restart forgets them,
/// which ends a session early only if its plan is closed then.
pub type Begun = BTreeMap<(String, String), SystemTime>;

impl Plans {
    pub fn standings(&self, now: SystemTime) -> Value {
        let plans = self.0.iter();
        plans.map(|(name, plan)| (name.clone(), plan.standing(now))).collect()
    }

    /// Why a request with these headers, which means a plan, may not go on.
    pub fn refusal<'a>(
        &self,
        begun: &mut Begun,
        header: impl Fn(&str) -> Option<&'a str>,
        now: SystemTime,
    ) -> Option<String> {
        let program = header("user-agent")?;
        let is_of = |plan: &Plan| plan.programs.iter().any(|name| program.starts_with(name));
        let (name, plan) = self.0.iter().find(|(_, plan)| is_of(plan))?;
        let session = header(&plan.rule.session).map(|id| (name.clone(), id.to_owned()));
        let hours = Duration::from_secs_f64(plan.rule.session_hours * 3600.0);
        begun.retain(|(of, _), at| of != name || *at + hours > now);
        if session.as_ref().is_some_and(|session| begun.contains_key(session)) {
            return None;
        }
        let standing = plan.standing(now);
        if standing["open"] == true {
            begun.extend(session.map(|session| (session, now)));
            return None;
        }
        let when = standing["resets_at"]
            .as_str()
            .map_or("its use isn't known, so no new work may begin on it".into(), |at| {
                format!("new work may begin on it again at {at}")
            });
        Some(format!("usage limit reached for {name}: {when}"))
    }
}

pub struct Plan {
    /// How the user-agent of its program begins.
    pub programs: Vec<String>,
    pub rule: Usage,
    /// None if it couldn't be read.
    pub record: Option<Record>,
    pub history: Option<History>,
}

impl Plan {
    /// `open` is true or false, or null if it can't be told; then nothing may start either.
    fn standing(&self, now: SystemTime) -> Value {
        let Some(record) = self.record.as_ref().filter(|r| unusable(r, now).is_none()) else {
            return json!({"open": null});
        };
        let (rule, week) = (&self.rule, &record.weekly);
        let mut until = week.resets_at;
        if now >= until {
            until += NEW_WEEK;
        } else if week.used_percent < rule.percent {
            until = until.min(self.line_reaches(record));
        }
        if now >= until {
            json!({"open": true})
        } else {
            json!({"open": false, "resets_at": humantime::format_rfc3339_seconds(until).to_string()})
        }
    }

    /// Until the history shows the end of the free part, that is when the meter last looked. Without a history of this
    /// week the line begins with the week, which is stricter.
    fn line_reaches(&self, record: &Record) -> SystemTime {
        let (rule, week, used) = (&self.rule, &record.weekly, record.weekly.used_percent);
        let (mut free, mut from) = (0.0, week.week_start);
        if let Some(part) = &rule.free {
            if used < part.percent {
                return from;
            }
            if let Some(history) = self.history.as_ref().filter(|history| history.is_of(week)) {
                (free, from) = (part.percent, history.reaches(part.percent).unwrap_or(record.utc));
            }
        }
        let end = week.week_start + Duration::from_secs_f64(rule.hours * 3600.0);
        let time = end.duration_since(from).unwrap_or_default();
        from + time.mul_f64((used - free) / (rule.percent - free))
    }
}

/// Why a record says nothing about now.
pub fn unusable(record: &Record, now: SystemTime) -> Option<&'static str> {
    let week = &record.weekly;
    if record.utc + FRESH < now {
        Some("stale")
    } else if now < week.week_start || now >= week.resets_at + NEW_WEEK {
        Some("another week")
    } else if week.used_percent.is_nan() || week.used_percent < 0.0 {
        Some("not a use")
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::Free;

    /// How a plan stands at an hour of its week, with a use that its meter read in the same hour. A history is the hours
    /// between the beginnings of its week and of the meter's, and the use at each hour that has one.
    fn plan(free: Option<f64>, used: f64, history: Option<(f64, &[(usize, f64)])>, now: f64) -> Plan {
        let history = history.map(|(off, seen)| {
            let mut used_pct: Map<_, _> = (0..168).map(|h| (h.to_string(), Value::Null)).collect();
            for (h, used) in seen {
                used_pct[&h.to_string()] = json!(used);
            }
            History {
                model: "".into(),
                week_started_at: hour(off),
                used_pct,
            }
        });
        let free = free.map(|percent| Free {
            percent,
            history: "".into(),
            model: "".into(),
        });
        let rule = Usage {
            meter: "".into(),
            percent: 98.0,
            hours: 153.0,
            free,
            session: "session".into(),
            session_hours: 6.0,
        };
        let weekly = Week {
            used_percent: used,
            week_start: hour(0.0),
            resets_at: hour(168.0),
        };
        let utc = hour(now.floor());
        Plan {
            programs: ["codex", "@agentclientprotocol/codex-acp/"].map(Into::into).into(),
            rule,
            record: Some(Record { utc, weekly }),
            history,
        }
    }

    fn hour(of_week: f64) -> SystemTime {
        SystemTime::UNIX_EPOCH + Duration::from_secs(1_893_456_000) + Duration::from_secs_f64(of_week * 3600.0)
    }

    fn stands(free: Option<f64>, used: f64, history: Option<(f64, &[(usize, f64)])>, now: f64) -> Value {
        let said = plan(free, used, history, now).standing(hour(now));
        match said["resets_at"].as_str() {
            Some(at) => {
                let after = humantime::parse_rfc3339(at).unwrap().duration_since(hour(0.0)).unwrap();
                json!(after.as_secs_f64() / 3600.0)
            }
            None => said["open"].clone(),
        }
    }

    #[test]
    fn a_closed_plan_takes_no_new_session_and_lets_one_that_began_go_on_for_its_hours() {
        let mut begun = Begun::new();
        let mut asked = |used: f64, now: f64, program: &str, session: Option<&str>| {
            let plans = Plans([("p".to_owned(), plan(None, used, None, now))].into());
            let header = |name: &str| match name {
                "user-agent" => Some(program),
                "session" => session,
                _ => None,
            };
            plans.refusal(&mut begun, header, hour(now))
        };
        let closed =
            Some("usage limit reached for p: new work may begin on it again at 2030-01-04T04:30:00Z".to_owned());
        assert_eq!(asked(48.0, 76.0, "codex_exec/1", Some("a")), None);
        assert_eq!(asked(48.0, 76.0, "codex_exec/1", None), None);
        assert_eq!(asked(49.0, 76.1, "codex_exec/1", Some("a")), None);
        assert_eq!(asked(49.0, 76.1, "codex_exec/1", Some("b")), closed);
        assert_eq!(asked(49.0, 76.1, "codex_exec/1", Some("b")), closed);
        assert_eq!(asked(49.0, 76.1, "codex_exec/1", None), closed);
        // As krepis-agent starts it.
        assert_eq!(
            asked(49.0, 76.1, "@agentclientprotocol/codex-acp/0.180.0 (x)", None),
            closed
        );
        assert_eq!(asked(49.0, 76.1, "other", None), None); // the settings refuse it
        assert_eq!(asked(98.0, 81.9, "codex_exec/1", Some("a")), None);
        assert!(asked(98.0, 82.0, "codex_exec/1", Some("a")).is_some());
        let unknown = asked(-1.0, 1.0, "codex_exec/1", Some("c")).unwrap();
        assert!(unknown.contains("its use isn't known"));
    }

    #[test]
    fn a_plan_with_a_line_from_the_start_is_open_only_below_it() {
        for (used, now, said) in [
            (0.0, 0.0, json!(true)),
            (49.0, 76.6, json!(true)),
            (49.0, 76.0, json!(76.5)),
            (97.9, 160.0, json!(true)),
            (98.0, 160.0, json!(168.0)),
            // The week is over and its meter hasn't seen the new one: closed for an hour, then unknown.
            (0.0, 168.0, json!(169.0)),
            (0.0, 169.0, json!(null)),
            (-1.0, 1.0, json!(null)),
        ] {
            assert_eq!(stands(None, used, None, now), said, "{used} at {now}");
        }
    }

    #[test]
    fn a_plan_with_a_free_part_gets_its_line_from_the_hour_that_part_ended() {
        let at_24 = Some((0.0, &[(23, 49.0), (24, 50.0), (60, 74.0)][..]));
        for (used, history, now, said) in [
            (49.9, None, 2.0, json!(true)),
            // 50 at hour 24, so 74 is due halfway to hour 153.
            (74.0, at_24, 60.0, json!(88.5)),
            (74.0, at_24, 89.0, json!(true)),
            (97.0, at_24, 160.0, json!(true)),
            (98.0, at_24, 154.0, json!(168.0)),
            // The table's week began half an hour later by its own reading, and its hours are full ones.
            (74.0, Some((0.5, &[(72, 51.0)][..])), 80.0, json!(112.5)),
            (60.0, Some((0.0, &[(160, 50.0)][..])), 160.0, json!(true)),
            // The table has no 50 yet: it began when the meter looked.
            (74.0, Some((0.0, &[(24, 48.0)][..])), 25.0, json!(89.0)),
            // No table, or one of another week.
            (73.5, None, 110.0, json!(114.75)),
            (73.5, Some((100.0, &[(24, 50.0)][..])), 110.0, json!(114.75)),
        ] {
            assert_eq!(stands(Some(50.0), used, history, now), said, "{used} at {now}");
        }
    }
}
