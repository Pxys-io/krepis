//! Whether new work may start on a subscription now.
//!
//! `config::Usage` has the rule. The router refuses new work on a plan that is closed. Work that has begun goes on.

use crate::config::Usage;
use serde::{Deserialize, Deserializer, Serialize, de::Error};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    time::{Duration, SystemTime},
};

/// A record older than this says nothing about now.
const FRESH: Duration = Duration::from_secs(6 * 3600);
/// How long a meter may take to read a new week. Until then nothing starts, but nothing is broken either.
const NEW_WEEK: Duration = Duration::from_secs(3600);
/// The clock of whoever wrote a record can be ahead by this.
const CLOCKS: Duration = Duration::from_secs(300);
/// Two readings of the beginning of one week can differ by this.
const SAME_WEEK: Duration = Duration::from_secs(2 * 3600);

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

fn time<'a, D: Deserializer<'a>>(from: D) -> std::result::Result<SystemTime, D::Error> {
    humantime::parse_rfc3339_weak(&String::deserialize(from)?.replace("+00:00", "Z")).map_err(D::Error::custom)
}

/// What is known of all plans that have a line. Time alone opens or closes one, so how they stand is told anew for each
/// request.
#[derive(Default)]
pub struct Plans(pub BTreeMap<String, Plan>);

/// A plan and the id of a session on it.
type Session = (String, String);
/// Longer ids are of no program that we know.
const LONGEST_ID: usize = 200;
/// A week of our programs has some hundred.
const MOST_SESSIONS: usize = 10_000;

/// When each session began. Only those are here whose first request went on while the plan was open. A restart forgets them,
/// which ends a session early only if its plan is closed then. So does an id that is too long, or one too many.
#[derive(Default)]
pub struct Begun(BTreeMap<Session, SystemTime>);

impl Begun {
    pub fn add(&mut self, session: Session, now: SystemTime) {
        if session.1.len() <= LONGEST_ID && self.0.len() < MOST_SESSIONS {
            self.0.entry(session).or_insert(now);
        }
    }
}

impl Plans {
    pub fn standings(&self, now: SystemTime) -> Value {
        let plans = self.0.iter();
        plans.map(|(name, plan)| (name.clone(), plan.standing(now))).collect()
    }

    /// Why a request with these headers, which means a plan, may not go on. If it may, the session that it begins, if it has
    /// one that is new: that counts once the request went on, and not when it is refused for something else.
    pub fn refusal<'a>(
        &self,
        begun: &mut Begun,
        header: impl Fn(&str) -> Option<&'a str>,
        now: SystemTime,
    ) -> Result<Option<Session>, String> {
        let program = header("user-agent").unwrap_or_default();
        let is_of = |plan: &Plan| plan.programs.iter().any(|name| program.starts_with(name));
        let Some((name, plan)) = self.0.iter().find(|(_, plan)| is_of(plan)) else {
            return Ok(None);
        };
        let session = header(&plan.rule.session).map(|id| (name.clone(), id.to_owned()));
        let hours = Duration::from_secs_f64(plan.rule.session_hours * 3600.0);
        begun.0.retain(|(of, _), at| of != name || *at + hours > now);
        if session.as_ref().is_some_and(|session| begun.0.contains_key(session)) {
            return Ok(None);
        }
        let standing = plan.standing(now);
        if standing["open"] == true {
            return Ok(session);
        }
        let when = standing["resets_at"]
            .as_str()
            .map_or("its use isn't known, so no new work may begin on it".into(), |at| {
                format!("new work may begin on it again at {at}")
            });
        Err(format!("usage limit reached for {name}: {when}"))
    }
}

/// The moment at which a plan was first seen with its free part used up, and the beginning of that week.
#[derive(Clone, Copy, Deserialize, Serialize)]
pub struct Passed {
    week: SystemTime,
    at: SystemTime,
}

impl Passed {
    /// The one that is known, or this record's if it is the first of its week to show that.
    pub fn seen(known: Option<Self>, record: &Record, free: f64) -> Option<Self> {
        let (week, at) = (&record.weekly, record.utc);
        let known = known.filter(|passed| passed.is_of(week));
        let first = (week.used_percent >= free).then_some(Self {
            week: week.week_start,
            at,
        });
        known.or(first)
    }

    fn is_of(&self, week: &Week) -> bool {
        self.week.max(week.week_start) <= self.week.min(week.week_start) + SAME_WEEK
    }
}

pub struct Plan {
    /// How the user-agent of its program begins.
    pub programs: Vec<String>,
    pub rule: Usage,
    /// None if it couldn't be read.
    pub record: Option<Record>,
    /// When the free part was used up.
    pub passed: Option<Passed>,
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

    /// The later the free part was seen to end, the stricter the line. So if nobody was there to see it, it ends when the
    /// meter last looked.
    fn line_reaches(&self, record: &Record) -> SystemTime {
        let (rule, week, used) = (&self.rule, &record.weekly, record.weekly.used_percent);
        let (mut free, mut from) = (0.0, week.week_start);
        if let Some(part) = rule.free {
            if used < part {
                return from;
            }
            let passed = self.passed.filter(|passed| passed.is_of(week));
            (free, from) = (part, passed.map_or(record.utc, |passed| passed.at));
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
    } else if record.utc > now + CLOCKS || record.utc + SAME_WEEK < week.week_start {
        Some("of another time")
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

    /// How a plan stands at an hour of its week, with a use that its meter read in the same hour. The free part was seen to
    /// end at the second hour of the week that began at the first one.
    fn plan(free: Option<f64>, used: f64, passed: Option<(f64, f64)>, now: f64) -> Plan {
        let passed = passed.map(|(week, at)| Passed {
            week: hour(week),
            at: hour(at),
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
            passed,
        }
    }

    fn hour(of_week: f64) -> SystemTime {
        SystemTime::UNIX_EPOCH + Duration::from_secs(1_893_456_000) + Duration::from_secs_f64(of_week * 3600.0)
    }

    fn stands(free: Option<f64>, used: f64, passed: Option<(f64, f64)>, now: f64) -> Value {
        let said = plan(free, used, passed, now).standing(hour(now));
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
        let mut begun = Begun::default();
        let mut asked = |used: f64, now: f64, program: &str, session: Option<&str>| {
            let plans = Plans([("p".to_owned(), plan(None, used, None, now))].into());
            let header = |name: &str| match name {
                "user-agent" => Some(program),
                "session" => session,
                _ => None,
            };
            match plans.refusal(&mut begun, header, hour(now)) {
                Ok(session) => {
                    // One whose first request is refused for something else has not begun.
                    if let Some(session) = session.filter(|(_, id)| id != "refused") {
                        begun.add(session, hour(now));
                    }
                    None
                }
                Err(why) => Some(why),
            }
        };
        let closed =
            Some("usage limit reached for p: new work may begin on it again at 2030-01-04T04:30:00Z".to_owned());
        assert_eq!(asked(48.0, 76.0, "codex_exec/1", Some("a")), None);
        assert_eq!(asked(48.0, 76.0, "codex_exec/1", None), None);
        assert_eq!(asked(48.0, 76.0, "codex_exec/1", Some("refused")), None);
        assert_eq!(asked(49.0, 76.1, "codex_exec/1", Some("refused")), closed);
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
        let mut far = plan(None, 1.0, None, 100.0);
        assert_eq!(far.standing(hour(76.0))["open"], Value::Null); // read in the future
        far.record.as_mut().unwrap().weekly.week_start = hour(103.0);
        assert_eq!(far.standing(hour(104.0))["open"], Value::Null); // read before its week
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
        let at_24 = Some((0.0, 24.0));
        for (used, passed, now, said) in [
            (49.9, None, 2.0, json!(true)),
            // 50 at hour 24, so 74 is due halfway to hour 153.
            (74.0, at_24, 60.0, json!(88.5)),
            (74.0, at_24, 89.0, json!(true)),
            (97.0, at_24, 160.0, json!(true)),
            (98.0, at_24, 154.0, json!(168.0)),
            (60.0, Some((0.0, 160.0)), 160.0, json!(true)),
            // The week began anew, or nobody saw the free part end: it ends now, which is the strictest that can be true.
            (74.0, Some((20.0, 24.0)), 125.0, json!(139.0)),
            (74.0, None, 125.0, json!(139.0)),
        ] {
            assert_eq!(stands(Some(50.0), used, passed, now), said, "{used} at {now}");
        }
    }

    #[test]
    fn the_end_of_the_free_part_is_kept_for_its_week_and_no_longer() {
        let record = |used: f64, now: f64| plan(None, used, None, now).record.unwrap();
        let at = |passed: Option<Passed>| passed.map(|passed| passed.at);
        assert_eq!(at(Passed::seen(None, &record(49.0, 20.0), 50.0)), None);
        let first = Passed::seen(None, &record(50.0, 24.0), 50.0);
        assert_eq!(at(first), Some(hour(24.0)));
        assert_eq!(at(Passed::seen(first, &record(70.0, 60.0), 50.0)), Some(hour(24.0)));
        // Codex's week can begin anew at any hour.
        let anew = |used: f64| {
            let mut record = record(used, 61.0);
            record.weekly.week_start = hour(60.0);
            at(Passed::seen(first, &record, 50.0))
        };
        assert_eq!((anew(1.0), anew(55.0)), (None, Some(hour(61.0))));
    }
}
