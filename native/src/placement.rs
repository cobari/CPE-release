//! Ordered fixed-element placement and open-tail bounds (M0 sections 4, 5, 8).
//! Positions in this module count Unicode scalar values, including selectors.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use std::collections::HashSet;

use crate::bmp::BmpSet;

mod exclusions;
mod representatives;
use exclusions::{Cursor, Literal};
use representatives::{Config, Proposal, Rules};

type Constraint = (usize, usize, Vec<String>);
type Segment = (usize, usize, bool);
type Hit = (usize, usize);
type Placement = (usize, Vec<Hit>, usize, usize, bool, Option<Vec<Proposal>>);
type Outcome = (Option<&'static str>, Vec<Placement>);

#[derive(Debug)]
struct Gap {
    low: usize,
    high: usize,
    forbidden: Vec<Literal>,
}

impl Gap {
    fn new((low, high, forbidden): Constraint) -> PyResult<Self> {
        if low > high || forbidden.iter().any(String::is_empty) {
            return Err(PyValueError::new_err("invalid slot bounds or literal"));
        }
        Ok(Self {
            low,
            high,
            forbidden: forbidden.iter().map(|s| Literal::new(s)).collect(),
        })
    }

    fn first_forbidden_end(
        &self,
        text: &[char],
        start: usize,
        end: usize,
        cursors: &mut Vec<Cursor>,
        check: impl Fn() -> Result<(), Stop>,
    ) -> Result<Option<usize>, Stop> {
        if self.forbidden.is_empty() {
            return Ok(None);
        }
        cursors.resize(self.forbidden.len(), Cursor::default());
        // A later-starting, shorter literal can finish first. M0 section 4.4
        // caps the tail at the first completed occurrence of any literal.
        let mut limit = end;
        for (i, (lit, cursor)) in self.forbidden.iter().zip(cursors).enumerate() {
            if i > 0 && i % 256 == 0 {
                check()?;
            }
            if let Some(hit) = cursor.find(lit, text, start, limit, &check)? {
                limit = hit - 1;
                if limit == start {
                    break;
                }
            }
        }
        Ok((limit != end).then(|| limit + 1))
    }
}

struct Fixed {
    options: Vec<Vec<char>>,
    // First characters of the options. One or two options compare directly.
    firsts: Option<BmpSet>,
}

impl Fixed {
    fn new(options: Vec<String>) -> Self {
        let options: Vec<Vec<char>> = options.iter().map(|s| s.chars().collect()).collect();
        let firsts = (options.len() > 2).then(|| BmpSet::from_chars(options.iter().map(|s| s[0])));
        Self { options, firsts }
    }
}

struct Branch {
    gaps: Vec<Gap>,
    require_tail: bool,
}

#[pyclass(frozen, module = "cpe._native")]
pub struct PlacementPlan {
    fixed: Vec<Fixed>,
    branches: Vec<Branch>,
    tail: Option<Gap>,
    anchored: bool,
    rules: Option<Rules>,
}

#[pymethods]
impl PlacementPlan {
    #[new]
    #[pyo3(signature = (fixed, branches, tail, anchored, heuristics=None))]
    fn new(
        fixed: Vec<Vec<String>>,
        branches: Vec<(Vec<Constraint>, bool)>,
        tail: Option<Constraint>,
        anchored: bool,
        heuristics: Option<Config>,
    ) -> PyResult<Self> {
        if fixed.is_empty()
            || branches.is_empty()
            || fixed
                .iter()
                .any(|v| v.is_empty() || v.iter().any(String::is_empty))
            || branches
                .iter()
                .any(|(gaps, _)| gaps.len() + 1 != fixed.len())
        {
            return Err(PyValueError::new_err("inconsistent placement plan"));
        }
        Ok(Self {
            fixed: fixed.into_iter().map(Fixed::new).collect(),
            branches: branches
                .into_iter()
                .map(|(gaps, require_tail)| {
                    Ok(Branch {
                        gaps: gaps.into_iter().map(Gap::new).collect::<PyResult<_>>()?,
                        require_tail,
                    })
                })
                .collect::<PyResult<_>>()?,
            tail: tail.map(Gap::new).transpose()?,
            anchored,
            rules: heuristics.map(Rules::new).transpose()?,
        })
    }

    #[pyo3(signature = (text, segments, barriers, limits, checkpoint=None, clauses=""))]
    fn scan(
        &self,
        text: &Bound<'_, PyBytes>,
        segments: Vec<Segment>,
        barriers: Vec<usize>,
        limits: (usize, usize),
        checkpoint: Option<Py<PyAny>>,
        clauses: &str,
    ) -> PyResult<Vec<Outcome>> {
        let py = text.py();
        let text = text.as_bytes();
        py.detach(|| {
            let chars: Vec<_> = std::str::from_utf8(text)
                .map_err(|_| PyValueError::new_err("invalid UTF-8 input"))?
                .chars()
                .collect();
            let base = segments.first().map_or(0, |s| s.0);
            let clauses_set = (self.rules.is_some() && !clauses.is_empty())
                .then(|| BmpSet::from_chars(clauses.chars()));
            if !barriers.is_sorted() {
                return Err(PyValueError::new_err("unordered barriers"));
            }
            let mut output = Vec::with_capacity(segments.len());
            for (start, end, truncated) in segments {
                if start < base || end <= start || end - base > chars.len() {
                    return Err(PyValueError::new_err("segment outside the input"));
                }
                let mut search = Search {
                    plan: self,
                    text: &chars[start - base..end - base],
                    start,
                    truncated,
                    barriers: &barriers,
                    limits,
                    used: 0,
                    checkpoint: checkpoint.as_ref(),
                    found: Vec::new(),
                };
                // A budget interruption invalidates every branch in the segment.
                output.push(
                    match search
                        .run()
                        .and_then(|()| search.select_ends(clauses_set.as_ref()))
                    {
                        Ok(()) => (None, search.found),
                        Err(Stop::States) => (Some("state_budget"), Vec::new()),
                        Err(Stop::Results) => (Some("result_budget"), Vec::new()),
                        Err(Stop::Cancelled(err)) => return Err(err),
                    },
                );
            }
            Ok(output)
        })
    }
}

#[derive(Debug)]
enum Stop {
    States,
    Results,
    Cancelled(PyErr),
}

struct Search<'a> {
    plan: &'a PlacementPlan,
    text: &'a [char],
    start: usize,
    truncated: bool,
    barriers: &'a [usize],
    limits: (usize, usize),
    used: usize,
    checkpoint: Option<&'a Py<PyAny>>,
    found: Vec<Placement>,
}

#[cfg(test)]
mod tests;

#[derive(Default)]
struct Frame {
    choices: Vec<Hit>,
    cache: Vec<Hit>,
    cached: Option<(usize, usize)>,
    next: usize,
    previous_end: usize,
    exclusions: Vec<Cursor>,
}

impl Search<'_> {
    fn select_ends(&mut self, clauses: Option<&BmpSet>) -> Result<(), Stop> {
        let (Some(rules), Some(slot)) = (&self.plan.rules, &self.plan.tail) else {
            return Ok(());
        };
        // A budget stop discards every placement. Select only for successful
        // segments and once per distinct tail, just as Python shares OpenSlotHit.
        let multiple = self.found.len() > 1;
        let mut seen = HashSet::new();
        let last = self.plan.fixed.len() - 1;
        for i in 0..self.found.len() {
            if i > 0 && i % 256 == 0 {
                self.check()?;
            }
            let (_, hits, upper, _, incomplete, _) = &self.found[i];
            if *incomplete {
                continue;
            }
            let (pos, alt) = hits[last];
            let b = pos - self.start + self.plan.fixed[last].options[alt].len();
            if !multiple || seen.insert(b) {
                self.found[i].5 = Some(rules.select(
                    self.text,
                    clauses,
                    self.start,
                    b,
                    b.saturating_add(slot.low)..=*upper - self.start,
                    || self.check(),
                )?);
            }
        }
        Ok(())
    }

    fn check(&self) -> Result<(), Stop> {
        if let Some(callback) = self.checkpoint {
            Python::attach(|py| callback.call0(py)).map_err(Stop::Cancelled)?;
        }
        Ok(())
    }

    fn count(&mut self, added: usize) -> Result<(), Stop> {
        let before = self.used;
        self.used = before.saturating_add(added);
        if before / 256 != self.used / 256 {
            self.check()?;
        }
        if self.used > self.limits.0 {
            return Err(Stop::States);
        }
        Ok(())
    }

    fn scan_range(
        &self,
        depth: usize,
        start: usize,
        end: usize,
        out: &mut Vec<Hit>,
        budget: usize,
    ) -> Result<bool, Stop> {
        let Fixed { options, firsts } = &self.plan.fixed[depth];
        for pos in start..=end {
            if pos > start && (pos - start) % 16384 == 0 {
                self.check()?;
            }
            let first = self.text[pos];
            if firsts.as_ref().is_some_and(|set| !set.contains(first)) {
                continue;
            }
            for (alt, literal) in options.iter().enumerate() {
                if literal[0] == first && self.text[pos..].starts_with(literal) {
                    out.push((pos, alt));
                    if out.len() >= budget {
                        return Ok(false);
                    }
                }
            }
        }
        Ok(true)
    }

    fn collect(
        &self,
        depth: usize,
        low: usize,
        high: usize,
        frame: &mut Frame,
    ) -> Result<(), Stop> {
        let out = &mut frame.choices;
        out.clear();
        let high = high.min(self.text.len() - 1);
        if low > high {
            return Ok(());
        }
        let budget = (self.limits.0 - self.used).saturating_add(1);
        let cache_cap = self.limits.0.saturating_mul(2).max(256);
        // Reuse any cached interval across sliding windows and diagnostic
        // branches, while still pushing and charging the full candidate list.
        if let Some((c_low, c_high)) = frame.cached {
            if c_low <= high && low <= c_high {
                let mut prefix_len = 0;
                if low < c_low {
                    if !self.scan_range(depth, low, c_low - 1, out, budget)? {
                        return Ok(());
                    }
                    prefix_len = out.len();
                }
                let start_idx = frame.cache.partition_point(|&(pos, _)| pos < low);
                let end_idx = frame.cache.partition_point(|&(pos, _)| pos <= high);
                let mut cache_done = true;
                for &hit in &frame.cache[start_idx..end_idx] {
                    out.push(hit);
                    if out.len() >= budget {
                        cache_done = false;
                        break;
                    }
                }
                if !cache_done {
                    return Ok(());
                }
                let mut suffix_start = out.len();
                let mut suffix_ok = false;
                if high > c_high {
                    suffix_start = out.len();
                    suffix_ok = self.scan_range(depth, c_high + 1, high, out, budget)?;
                }
                let add_prefix = low < c_low;
                let add_suffix = high > c_high && suffix_ok;
                let added = (if add_prefix { prefix_len } else { 0 })
                    + (if add_suffix {
                        out.len() - suffix_start
                    } else {
                        0
                    });
                if (add_prefix || add_suffix) && frame.cache.len() + added <= cache_cap {
                    if add_prefix && prefix_len > 0 {
                        frame.cache.splice(0..0, out[..prefix_len].iter().copied());
                    }
                    if add_suffix && suffix_start < out.len() {
                        frame.cache.extend_from_slice(&out[suffix_start..]);
                    }
                    frame.cached = Some((
                        if add_prefix { low } else { c_low },
                        if add_suffix { high } else { c_high },
                    ));
                }
                return Ok(());
            }
        }
        let completed = self.scan_range(depth, low, high, out, budget)?;
        if completed && out.len() <= cache_cap {
            let replace = frame
                .cached
                .is_none_or(|(c_low, c_high)| high - low >= c_high - c_low);
            if replace {
                frame.cache.clear();
                frame.cache.extend_from_slice(out);
                frame.cached = Some((low, high));
            }
        }
        Ok(())
    }

    fn end(&self, depth: usize, (pos, alt): Hit) -> usize {
        pos + self.plan.fixed[depth].options[alt].len()
    }

    fn crosses(&self, anchor: usize, end: usize) -> bool {
        let i = self.barriers.partition_point(|&p| p <= self.start + anchor);
        self.barriers.get(i).is_some_and(|&p| p < self.start + end)
    }

    fn run(&mut self) -> Result<(), Stop> {
        let n = self.plan.fixed.len();
        let mut stack: Vec<Frame> = (0..n).map(|_| Frame::default()).collect();
        let high = if self.plan.anchored {
            0
        } else {
            self.text.len() - 1
        };
        self.collect(0, 0, high, &mut stack[0])?;
        if stack[0].choices.is_empty() {
            return Ok(());
        }
        let mut placed = vec![(0, 0); n];
        let mut tail = Vec::new();
        for (index, branch) in self.plan.branches.iter().enumerate() {
            if index > 0 {
                // A diagnostic replaces one gap and can change its literals.
                for frame in &mut stack {
                    frame.exclusions.clear();
                }
            }
            self.count(stack[0].choices.len())?;
            stack[0].next = 0;
            let mut depth = 0;
            // Explicit frames keep even 500-element DSL inputs off the call stack.
            loop {
                let frame = &mut stack[depth];
                let Some(&hit) = frame.choices.get(frame.next) else {
                    if depth == 0 {
                        break;
                    }
                    depth -= 1;
                    continue;
                };
                frame.next += 1;
                if frame.next % 4096 == 0 {
                    self.check()?;
                }
                let end = self.end(depth, hit);
                if depth != 0
                    && branch.gaps[depth - 1]
                        .first_forbidden_end(
                            self.text,
                            frame.previous_end,
                            hit.0,
                            &mut frame.exclusions,
                            || self.check(),
                        )?
                        .is_some()
                {
                    // Candidates ascend and share previous_end. A slot that
                    // holds a complete literal keeps it for every later one.
                    // The whole list is already charged to the budget.
                    frame.next = frame.choices.len();
                    continue;
                }
                placed[depth] = hit;
                if self.crosses(placed[0].0, end) {
                    continue;
                }
                if depth + 1 == n {
                    self.complete(index, &placed, end, &mut tail)?;
                    continue;
                }
                let gap = &branch.gaps[depth];
                depth += 1;
                let next = &mut stack[depth];
                next.previous_end = end;
                next.next = 0;
                self.collect(
                    depth,
                    end.saturating_add(gap.low),
                    end.saturating_add(gap.high),
                    next,
                )?;
                // The whole candidate list counts before barriers or exclusions.
                self.count(next.choices.len())?;
            }
        }
        Ok(())
    }

    fn complete(
        &mut self,
        branch: usize,
        placed: &[Hit],
        b: usize,
        tail: &mut Vec<Cursor>,
    ) -> Result<(), Stop> {
        let mut upper = b;
        let mut observed = b;
        let mut indeterminate = false;
        if let Some(slot) = &self.plan.tail {
            let i = self.barriers.partition_point(|&p| p < self.start + b);
            let barrier = self.barriers.get(i).map_or(usize::MAX, |&p| p - self.start);
            let max_end = b.saturating_add(slot.high);
            observed = max_end.min(self.text.len()).min(barrier);
            let forbidden =
                slot.first_forbidden_end(self.text, b, observed, tail, || self.check())?;
            upper = forbidden.map_or(observed, |end| end - 1);
            if b.saturating_add(slot.low) > upper && self.plan.branches[branch].require_tail {
                if self.truncated
                    && max_end > self.text.len()
                    && barrier > self.text.len()
                    && forbidden.is_none()
                {
                    indeterminate = true;
                } else {
                    return Ok(());
                }
            }
        }
        if self.found.len() >= self.limits.1 {
            return Err(Stop::Results);
        }
        self.found.push((
            branch,
            placed
                .iter()
                .map(|&(pos, alt)| (self.start + pos, alt))
                .collect(),
            self.start + upper,
            self.start + observed,
            indeterminate,
            None,
        ));
        Ok(())
    }
}
