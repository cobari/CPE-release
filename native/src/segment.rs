//! Sentence and clause spans over normalized code points (spec 3.2–3.3).

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

#[pyclass(frozen, module = "cpe._native")]
struct Segmenter {
    // The usual punctuation fits in one bit per BMP code point. A custom
    // supplementary delimiter does not require a full Unicode-sized table.
    bmp: [u64; 1024],
    supplementary: Vec<u32>,
    closing: Vec<u32>,
}

#[pymethods]
impl Segmenter {
    #[new]
    fn new(delimiters: Vec<u32>, closing: Vec<u32>) -> Self {
        let mut bmp = [0; 1024];
        let mut supplementary = Vec::new();
        for c in delimiters {
            if c <= 0xffff {
                bmp[(c >> 6) as usize] |= 1 << (c & 63);
            } else {
                supplementary.push(c);
            }
        }
        supplementary.sort_unstable();
        Self {
            bmp,
            supplementary,
            closing,
        }
    }

    fn split(
        &self,
        py: Python<'_>,
        text: &[u8],
        base: usize,
        start: usize,
    ) -> PyResult<(Vec<u8>, usize)> {
        if text.len() % 4 != 0 {
            return Err(PyValueError::new_err(
                "expected complete UTF-32LE code points",
            ));
        }
        if start > base || base.checked_add(text.len() / 4).is_none() {
            return Err(PyValueError::new_err("invalid segment chunk coordinates"));
        }
        Ok(py.detach(|| self.offsets(text, base, start)))
    }
}

impl Segmenter {
    fn delimiter(&self, c: u32) -> bool {
        if c <= 0xffff {
            self.bmp[(c >> 6) as usize] & (1 << (c & 63)) != 0
        } else {
            self.supplementary.binary_search(&c).is_ok()
        }
    }

    fn offsets(&self, text: &[u8], base: usize, mut start: usize) -> (Vec<u8>, usize) {
        let mut spans = Vec::new();
        for (index, bytes) in text.chunks_exact(4).enumerate() {
            let i = base + index;
            let c = u32::from_le_bytes([bytes[0], bytes[1], bytes[2], bytes[3]]);
            // Only a delimiter can begin a boundary. A closing quote directly
            // after that boundary extends it, including a chain of quotes.
            if self.delimiter(c) || (i == start && i > 0 && self.closing.contains(&c)) {
                if i > start {
                    spans.extend((start as u64).to_ne_bytes());
                    spans.extend((i as u64).to_ne_bytes());
                }
                start = i + 1;
            }
        }
        // The next chunk may extend either an unfinished sentence or a
        // delimiter run. Only the caller knows the actual edge of the text.
        (spans, start)
    }
}

pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<Segmenter>()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn encoded(text: &str) -> Vec<u8> {
        text.chars()
            .flat_map(|c| u32::from(c).to_le_bytes())
            .collect()
    }

    fn spans(pairs: &[u64]) -> Vec<u8> {
        pairs.iter().flat_map(|i| i.to_ne_bytes()).collect()
    }

    #[test]
    fn closing_marks_carry_across_chunks_only_after_a_delimiter() {
        let splitter = Segmenter::new(vec!['。' as u32], vec!['」' as u32, '』' as u32]);
        let (before, start) = splitter.offsets(&encoded("」甲。"), 0, 0);
        assert_eq!(before, spans(&[0, 2]));
        assert_eq!(start, 3);
        let (middle, start) = splitter.offsets(&encoded("」』。乙"), 3, start);
        assert!(middle.is_empty());
        assert_eq!(start, 6);
        let (after, start) = splitter.offsets(&encoded("』丙。"), 7, start);
        assert_eq!(after, spans(&[6, 9]));
        assert_eq!(start, 10);
    }

    #[test]
    fn supplementary_delimiters_and_content_take_one_position_each() {
        let splitter = Segmenter::new(vec![0x20000, 0x10001], vec![]);
        let (pairs, start) = splitter.offsets(&encoded("\u{20000}\u{20001}甲\u{10001}乙"), 0, 0);
        assert_eq!(pairs, spans(&[1, 3]));
        assert_eq!(start, 4);
    }
}
