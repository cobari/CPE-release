//! Select from E without changing the set or its bounds (M0 section 6).

use std::collections::HashMap;
use std::ops::RangeInclusive;

use super::Stop;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

pub(super) type Config = (Vec<String>, Vec<String>, Vec<String>);
// The two labels are a rule index and a membership bit per rule, in the
// caller's order. The final bit is always reserved for max_end.
pub(super) type Proposal = (usize, usize, u8);

enum Rule {
    Clause,
    Connective,
    Particle,
    Segment,
}

#[derive(Default)]
struct Literals {
    singles: Vec<char>,
    longer: HashMap<char, Vec<Vec<char>>>,
}

impl Literals {
    fn new(items: Vec<String>, prefix: bool) -> PyResult<Self> {
        let mut matches = Self::default();
        for item in items {
            let literal: Vec<_> = item.chars().collect();
            match literal.as_slice() {
                [] => return Err(PyValueError::new_err("empty heuristic literal")),
                [c] => matches.singles.push(*c),
                [first, .., last] => {
                    let key = if prefix { *first } else { *last };
                    matches.longer.entry(key).or_default().push(literal);
                }
            }
        }
        matches.singles.sort_unstable();
        Ok(matches)
    }

    fn matches(&self, text: &[char], prefix: bool) -> bool {
        let edge = if prefix { text.first() } else { text.last() };
        let Some(c) = edge else { return false };
        self.singles.binary_search(c).is_ok()
            || self.longer.get(c).is_some_and(|alternatives| {
                alternatives.iter().any(|s| {
                    if prefix {
                        text.starts_with(s)
                    } else {
                        text.ends_with(s)
                    }
                })
            })
    }
}

pub(super) struct Rules {
    order: Vec<Rule>,
    connectives: Literals,
    particles: Literals,
}

impl Rules {
    pub(super) fn new((order, connectives, particles): Config) -> PyResult<Self> {
        if order.is_empty() || order.len() > 4 {
            return Err(PyValueError::new_err("invalid heuristic order"));
        }
        let order = order
            .iter()
            .map(|rule| match rule.as_str() {
                "clause_boundary" => Ok(Rule::Clause),
                "connective" => Ok(Rule::Connective),
                "final_particle" => Ok(Rule::Particle),
                "segment_end" => Ok(Rule::Segment),
                _ => Err(PyValueError::new_err("unknown heuristic rule")),
            })
            .collect::<PyResult<_>>()?;
        Ok(Self {
            order,
            connectives: Literals::new(connectives, true)?,
            particles: Literals::new(particles, false)?,
        })
    }

    pub(super) fn select(
        &self,
        text: &[char],
        clauses: &[char],
        base: usize,
        b: usize,
        ends: RangeInclusive<usize>,
        checkpoint: impl Fn() -> Result<(), Stop>,
    ) -> Result<Vec<Proposal>, Stop> {
        let (first, last) = ends.into_inner();
        if first > last {
            return Ok(Vec::new());
        }
        let proposes = |rule: &Rule, e: usize| match rule {
            Rule::Clause => e < text.len() && clauses.binary_search(&text[e]).is_ok(),
            Rule::Connective => self.connectives.matches(&text[e..], true),
            Rule::Particle => self.particles.matches(&text[b..e], false),
            Rule::Segment => e == text.len(),
        };
        let mut selected = Vec::with_capacity(3);
        let mut next = [first; 4];
        let limit = (last - first + 1).min(3);
        // Each rule proposes in ascending order. Later passes can resume at
        // the first untested end because selections are never removed.
        loop {
            let before = selected.len();
            for (i, rule) in self.order.iter().enumerate() {
                if matches!(rule, Rule::Segment) {
                    next[i] = next[i].max(text.len());
                }
                while next[i] <= last {
                    let e = next[i];
                    if e > first && (e - first) % 16384 == 0 {
                        checkpoint()?;
                    }
                    next[i] += 1;
                    if !selected.iter().any(|&(p, _, _)| p == e) && proposes(rule, e) {
                        selected.push((e, i, 0));
                        break;
                    }
                }
                if selected.len() == limit {
                    break;
                }
            }
            if selected.len() == before || selected.len() == limit {
                break;
            }
        }
        if selected.len() < 3 && !selected.iter().any(|&(p, _, _)| p == last) {
            selected.push((last, self.order.len(), 0));
        }
        // Membership includes proposals after the third selection and after
        // an earlier rule claimed the same end.
        selected.sort_unstable_by_key(|&(e, _, _)| e);
        for (e, _, mask) in &mut selected {
            for (i, rule) in self.order.iter().enumerate() {
                if proposes(rule, *e) {
                    *mask |= 1 << i;
                }
            }
            if *e == last {
                *mask |= 1 << self.order.len();
            }
            *e += base;
        }
        Ok(selected)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn consecutive_passes_and_late_memberships_preserve_selection_order() {
        let rules = Rules::new((
            vec![
                "segment_end".into(),
                "final_particle".into(),
                "connective".into(),
            ],
            vec!["乙甲".into()],
            vec!["甲".into()],
        ))
        .unwrap();
        let text: Vec<_> = "甲乙甲乙甲".chars().collect();
        assert_eq!(
            rules.select(&text, &[], 40, 0, 1..=5, || Ok(())).unwrap(),
            [(41, 1, 0b0110), (43, 2, 0b0110), (45, 0, 0b1011)]
        );
    }

    #[test]
    fn proposals_may_look_past_the_last_end_but_not_before_b() {
        let rules = Rules::new((
            vec!["final_particle".into(), "connective".into()],
            vec!["丙丁".into()],
            vec!["甲乙".into()],
        ))
        .unwrap();
        let text: Vec<_> = "甲乙丙丁".chars().collect();
        assert_eq!(
            rules.select(&text, &[], 0, 1, 2..=2, || Ok(())).unwrap(),
            [(2, 1, 0b110)]
        );
    }
}
