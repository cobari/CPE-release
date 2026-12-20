//! Batched lookups in the normalized local corpus.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyString, PyTuple};

type Captured<'py> = Option<Bound<'py, PyTuple>>;

/// Keep CPython's Unicode substring search and borrow the already normalized
/// strings. Copying a whole library into UTF-8 would require a second corpus.
#[pyfunction]
fn document_postings<'py>(
    documents: Option<&Bound<'py, PyTuple>>,
    normalized: &Bound<'py, PyAny>,
    count: usize,
    term: &Bound<'py, PyString>,
    limit: usize,
    checkpoint: Option<&Bound<'py, PyAny>>,
) -> PyResult<(Captured<'py>, Captured<'py>)> {
    let py = term.py();
    let mut capture = Vec::new();
    let mut matches = Vec::new();
    for index in 0..count {
        if index % 128 == 0 {
            if let Some(check) = checkpoint {
                check.call0()?;
            }
            py.check_signals()?;
        }
        let found = if let Some(corpus) = documents {
            corpus.get_borrowed_item(index)?.contains(term)?
        } else {
            let document = normalized.call1((index,))?;
            let found = document.contains(term)?;
            capture.push(document);
            found
        };
        if found {
            if matches.len() == limit {
                return Ok((None, None));
            }
            matches.push(index);
        }
    }
    let captured = if documents.is_none() {
        Some(PyTuple::new(py, capture)?)
    } else {
        None
    };
    Ok((Some(PyTuple::new(py, matches)?), captured))
}

type Span = (usize, usize);

// Python supplies UTF-32LE units, so all span arithmetic stays in normalized
// code points even when a supplementary character occurs before a hit.
struct LiteralScan<'a> {
    text: &'a [u8],
    offset: usize,
    term: &'a [u8],
    other: Option<&'a [u8]>,
    barriers: &'a [usize],
}

impl LiteralScan<'_> {
    // Terms run in length order at each start, yielding sorted spans even
    // when one literal is a prefix of the other (spec 14.2).
    fn visit(
        &self,
        start: usize,
        stop: usize,
        end: usize,
        mut hit: impl FnMut(usize, Span, usize) -> bool,
    ) -> bool {
        let mut boundary = self.barriers.partition_point(|&b| b <= start);
        let chunk = &self.text[(start - self.offset) * 4..(stop - self.offset) * 4];
        for (index, unit) in chunk.chunks_exact(4).enumerate() {
            let first = unit == &self.term[..4];
            let second = self.other.filter(|word| unit == &word[..4]);
            if !first && second.is_none() {
                continue;
            }
            let pos = start + index;
            while self.barriers.get(boundary).is_some_and(|&b| b <= pos) {
                boundary += 1;
            }
            let limit = end.min(self.barriers.get(boundary).copied().unwrap_or(end));
            let floor = if boundary > 0 {
                self.barriers[boundary - 1]
            } else {
                0
            };
            let mut matched = |side, word: &[u8]| {
                let length = word.len() / 4;
                length <= limit - pos
                    && (length == 1 || self.text[(pos - self.offset) * 4..].starts_with(word))
                    && hit(side, (pos, pos + length), floor)
            };
            if (first && matched(0, self.term)) || second.is_some_and(|word| matched(1, word)) {
                return true;
            }
        }
        false
    }

    fn scan(
        &self,
        py: Python<'_>,
        (start, end): Span,
        checkpoint: Option<&Bound<'_, PyAny>>,
        mut hit: impl FnMut(usize, Span, usize) -> bool + Send,
    ) -> PyResult<bool> {
        // Split the scan at candidate starts, never at hit ends. A long
        // segment can be cancelled without losing matches across chunks.
        const CHUNK: usize = 32768;
        if end - start < CHUNK {
            return Ok(self.visit(start, end, end, hit));
        }
        for pos in (start..end).step_by(CHUNK) {
            if let Some(check) = checkpoint {
                check.call0()?;
            }
            py.check_signals()?;
            let stop = end.min(pos.saturating_add(CHUNK));
            if py.detach(|| self.visit(pos, stop, end, &mut hit)) {
                return Ok(true);
            }
        }
        Ok(false)
    }
}

#[derive(Default)]
struct Nearby {
    latest_end: [usize; 2],
}

impl Nearby {
    fn accept(&mut self, side: usize, (start, end): Span, floor: usize, distance: usize) -> bool {
        self.latest_end[side] = end;
        let previous = self.latest_end[1 - side];
        // Each hit already fits before the next note. An earlier hit ending
        // at or before the last barrier cannot form a pair with this one.
        previous > floor && start.saturating_sub(previous) <= distance
    }
}

#[pyfunction(signature = (text, bounds, barriers, term, near, checkpoint, *, include_hits=true))]
fn literal_segments(
    text: &Bound<'_, PyBytes>,
    bounds: Vec<Span>,
    barriers: Vec<usize>,
    term: &[u8],
    near: Option<(&[u8], usize)>,
    checkpoint: Option<&Bound<'_, PyAny>>,
    include_hits: bool,
) -> PyResult<Vec<(usize, Vec<Span>)>> {
    let py = text.py();
    let text = text.as_bytes();
    let invalid = |word: &[u8]| word.is_empty() || word.len() % 4 != 0;
    if text.len() % 4 != 0
        || invalid(term)
        || near.is_some_and(|(word, _)| invalid(word))
        || !barriers.is_sorted()
    {
        return Err(PyValueError::new_err("invalid literal search data"));
    }
    let offset = bounds.first().map_or(0, |bound| bound.0);
    let (term, other) = match near {
        Some((word, _)) if word.len() < term.len() => (word, Some(term)),
        _ => (term, near.map(|(word, _)| word)),
    };
    let scan = LiteralScan {
        text,
        offset,
        term,
        other,
        barriers: &barriers,
    };
    let mut result = Vec::new();
    let mut previous = offset;
    for (index, (start, end)) in bounds.into_iter().enumerate() {
        if start < previous || end < start || end - offset > text.len() / 4 {
            return Err(PyValueError::new_err("invalid segment bounds"));
        }
        previous = end;
        if let Some((_, distance)) = near {
            // Rejected segments may have millions of individual hits. Probe
            // the pair before allocating spans for the whole accepted segment.
            let mut pair = Nearby::default();
            if !scan.scan(py, (start, end), checkpoint, |side, span, floor| {
                pair.accept(side, span, floor, distance)
            })? {
                continue;
            }
        } else if !include_hits && !scan.scan(py, (start, end), checkpoint, |_, _, _| true)? {
            continue;
        }
        if !include_hits {
            // A reference names the matching segment. Enumerating every hit
            // here would allocate unbounded evidence that no caller can use.
            result.push((index, Vec::new()));
            continue;
        }
        let mut hits = Vec::new();
        scan.scan(py, (start, end), checkpoint, |_, span, _| {
            if hits.last() != Some(&span) {
                hits.push(span);
            }
            false
        })?;
        if !hits.is_empty() {
            result.push((index, hits));
        }
    }
    Ok(result)
}

pub fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(document_postings, module)?)?;
    module.add_function(wrap_pyfunction!(literal_segments, module)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn overlapping_hits_stay_inside_note_and_segment_boundaries() {
        let value = [1u8; 24];
        let scan = LiteralScan {
            text: &value,
            offset: 10,
            term: &value[..8],
            other: None,
            barriers: &[13],
        };
        let mut hits = Vec::new();
        let mut save = |_, span, _| {
            hits.push(span);
            false
        };
        scan.visit(10, 11, 15, &mut save);
        scan.visit(11, 15, 15, &mut save);
        assert_eq!(hits, [(10, 12), (11, 13), (13, 15)]);
    }

    #[test]
    fn a_barrier_at_the_earlier_end_blocks_even_touching_hits() {
        let mut pair = Nearby::default();
        assert!(!pair.accept(0, (10, 12), 0, 0));
        assert!(!pair.accept(1, (12, 14), 12, usize::MAX));
        assert!(pair.accept(0, (13, 17), 12, 0));
    }

    #[test]
    fn proximity_counts_the_gap_between_hits_in_either_order() {
        for first in [0, 1] {
            let mut pair = Nearby::default();
            assert!(!pair.accept(first, (5, 7), 0, 1));
            assert!(!pair.accept(1 - first, (9, 12), 0, 1));
            assert!(pair.accept(first, (13, 15), 0, 1));
        }
    }
}
