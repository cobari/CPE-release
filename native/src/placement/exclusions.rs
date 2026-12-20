//! First completed forbidden occurrence in overlapping slot ranges (M0 4.3–4.6).

use super::Stop;

#[derive(Debug)]
pub(super) struct Literal {
    chars: Vec<char>,
    fallback: Vec<usize>,
}

impl Literal {
    pub(super) fn new(value: &str) -> Self {
        let chars: Vec<_> = value.chars().collect();
        // KMP failure links retain overlapping partial matches when the
        // start of the slot advances through a previously examined prefix.
        let mut fallback = vec![0; chars.len()];
        let mut matched = 0;
        for i in 1..chars.len() {
            while matched > 0 && chars[matched] != chars[i] {
                matched = fallback[matched - 1];
            }
            if chars[matched] == chars[i] {
                matched += 1;
            }
            fallback[i] = matched;
        }
        Self { chars, fallback }
    }
}

#[derive(Clone, Default)]
pub(super) struct Cursor {
    // Every range beginning at or after low has no complete hit before end.
    // matched is the longest literal prefix ending there, possibly a full hit.
    low: usize,
    end: usize,
    matched: usize,
}

impl Cursor {
    pub(super) fn find(
        &mut self,
        lit: &Literal,
        text: &[char],
        start: usize,
        end: usize,
        check: impl Fn() -> Result<(), Stop>,
    ) -> Result<Option<usize>, Stop> {
        let width = lit.chars.len();
        if end - start < width {
            return Ok(None);
        }
        if start < self.low || start > self.end {
            // Backtracking and alternatives can revisit an earlier prefix.
            self.low = start;
            self.end = start;
            self.matched = 0;
        }
        if end < self.end {
            return Ok(None);
        }
        while self.end - self.matched < start {
            self.low = self.end - self.matched + 1;
            self.matched = lit.fallback[self.matched - 1];
        }
        if self.matched == width {
            return Ok(Some(self.end));
        }
        for &ch in &text[self.end..end] {
            self.end += 1;
            if self.end % 16384 == 0 {
                check()?;
            }
            while self.matched > 0 && lit.chars[self.matched] != ch {
                self.matched = lit.fallback[self.matched - 1];
            }
            if lit.chars[self.matched] == ch {
                self.matched += 1;
                if self.matched == width {
                    return Ok(Some(self.end));
                }
            }
        }
        Ok(None)
    }
}
