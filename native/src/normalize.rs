//! Normalize UTF-8 input with code point source offsets (spec 1.5–1.7, 2.3–2.9).

use pyo3::exceptions::{PyOverflowError, PyValueError};
use pyo3::prelude::*;
use std::collections::HashMap;
use std::ops::Range;

use crate::bmp::BmpSet;

type Markers = (String, String);
type Removed = (usize, usize, usize);
type SourceNote = (usize, usize, &'static str);
type ResultParts = (String, Option<Vec<u8>>, Vec<u8>, Vec<Removed>, Vec<Removed>);

#[derive(Debug)]
enum Error {
    InvalidUtf8,
    Markup(String),
    Offset,
}

impl From<Error> for PyErr {
    fn from(err: Error) -> Self {
        match err {
            Error::InvalidUtf8 => PyValueError::new_err("expected UTF-8 input"),
            Error::Markup(message) => PyValueError::new_err(message),
            Error::Offset => PyOverflowError::new_err("source map offset exceeds 32 bits"),
        }
    }
}

/// Byte indices are only for slicing UTF-8. Only the code point range is exported.
struct Removal {
    bytes: Range<usize>,
    source: Range<usize>,
    kind: &'static str,
}

#[pyclass(frozen, module = "cpe._native")]
struct Normalizer {
    line_breaks: bool,
    whitespace: bool,
    selectors: bool,
    variants: HashMap<char, (String, usize)>,
    variant_keys: BmpSet,
    expanding_keys: Vec<char>,
    note: Option<Markers>,
    annotation: Option<Markers>,
}

#[pymethods]
impl Normalizer {
    #[new]
    fn new(
        delete: (bool, bool, bool),
        variants: Vec<(char, String)>,
        note: Option<Markers>,
        annotation: Option<Markers>,
    ) -> PyResult<Self> {
        for (open, close) in note.iter().chain(annotation.iter()) {
            if open.is_empty() || close.is_empty() {
                return Err(PyValueError::new_err("empty markup marker"));
            }
        }
        let (line_breaks, whitespace, selectors) = delete;
        let mut table = HashMap::with_capacity(variants.len());
        let mut expanding_keys = Vec::new();
        for (key, value) in variants {
            let length = value.chars().count();
            if length == 0 {
                return Err(PyValueError::new_err("empty variant value"));
            }
            let shadowed = (line_breaks && matches!(key, '\r' | '\n'))
                || (whitespace && matches!(key, ' ' | '\t' | '\u{3000}'))
                || (selectors
                    && matches!(key, '\u{fe00}'..='\u{fe0f}' | '\u{e0100}'..='\u{e01ef}'));
            if length > 1 && !shadowed {
                expanding_keys.push(key);
            }
            table.insert(key, (value, length));
        }
        expanding_keys.sort_unstable();
        Ok(Self {
            line_breaks,
            whitespace,
            selectors,
            variant_keys: BmpSet::from_chars(table.keys().copied()),
            variants: table,
            expanding_keys,
            note,
            annotation,
        })
    }

    fn normalize(&self, py: Python<'_>, text: &[u8]) -> PyResult<ResultParts> {
        Ok(py.detach(|| self.apply(utf8(text)?))?)
    }

    fn note_spans(&self, py: Python<'_>, text: &[u8]) -> PyResult<Vec<SourceNote>> {
        Ok(py.detach(|| self.source_notes(utf8(text)?))?)
    }
}

fn utf8(text: &[u8]) -> Result<&str, Error> {
    std::str::from_utf8(text).map_err(|_| Error::InvalidUtf8)
}

impl Normalizer {
    fn source_notes(&self, text: &str) -> Result<Vec<SourceNote>, Error> {
        let mut notes = Vec::new();
        self.scan(text, |item| {
            notes.push((item.source.start, item.source.end, item.kind));
            Ok(())
        })?;
        Ok(notes)
    }

    fn scan(
        &self,
        text: &str,
        mut visit: impl FnMut(Removal) -> Result<(), Error>,
    ) -> Result<(), Error> {
        if self.note.is_none() && self.annotation.is_none() {
            return Ok(());
        }
        // Ties use declaration priority: both openers precede either closer.
        let markers = [
            self.note.as_ref().map(|m| m.0.as_str()),
            self.annotation.as_ref().map(|m| m.0.as_str()),
            self.note.as_ref().map(|m| m.1.as_str()),
            self.annotation.as_ref().map(|m| m.1.as_str()),
        ];
        let mut next = markers.map(|marker| marker.and_then(|m| text.find(m)));
        let (mut cursor, mut source) = (0, 0);
        while let Some((start, index)) = next
            .iter()
            .enumerate()
            .filter_map(|(i, pos)| pos.map(|p| (p, i)))
            .min()
        {
            let left = source + text[cursor..start].chars().count();
            let kind = if index % 2 == 0 { "note" } else { "annotation" };
            if index >= 2 {
                return Err(Error::Markup(format!(
                    "closing {kind} marker outside a {kind} at {left}"
                )));
            }
            let after_open = start + markers[index].unwrap().len();
            let close = markers[index + 2].unwrap();
            let Some(relative) = text[after_open..].find(close) else {
                return Err(Error::Markup(format!(
                    "{kind} opened at {left} is never closed"
                )));
            };
            cursor = after_open + relative + close.len();
            source = left + text[start..cursor].chars().count();
            visit(Removal {
                bytes: start..cursor,
                source: left..source,
                kind,
            })?;
            // A marker absent from the rest of the input stays absent. Searching
            // again after every removal would be quadratic on dense notes.
            for (i, pos) in next.iter_mut().enumerate() {
                if pos.is_some_and(|p| p < cursor) {
                    *pos = text[cursor..].find(markers[i].unwrap()).map(|p| cursor + p);
                }
            }
        }
        Ok(())
    }

    fn has_expanding(&self, text: &str) -> bool {
        if self.expanding_keys.is_empty() {
            false
        } else if self.expanding_keys.len() <= 8 {
            self.expanding_keys.iter().any(|&c| text.contains(c))
        } else {
            text.chars()
                .any(|c| self.expanding_keys.binary_search(&c).is_ok())
        }
    }

    fn apply(&self, text: &str) -> Result<ResultParts, Error> {
        let expands = self.has_expanding(text);
        let mut output = Output {
            text: String::with_capacity(text.len()),
            norm_starts: (!expands).then(Vec::new),
            ..Output::default()
        };
        let (mut notes, mut annotations) = (Vec::new(), Vec::new());
        let (mut cursor, mut source) = (0, 0);
        self.scan(text, |item| {
            self.append(&mut output, &text[cursor..item.bytes.start], source)?;
            let removed = (output.length, item.source.start, item.source.end);
            if item.kind == "note" {
                notes.push(removed);
            } else {
                annotations.push(removed);
            }
            cursor = item.bytes.end;
            source = item.source.end;
            Ok(())
        })?;
        self.append(&mut output, &text[cursor..], source)?;
        Ok((
            output.text,
            output.norm_starts,
            output.src_starts,
            notes,
            annotations,
        ))
    }

    fn append(&self, output: &mut Output, segment: &str, base: usize) -> Result<(), Error> {
        if segment.is_empty() {
            return Ok(());
        }
        if self.variants.is_empty()
            && !self.whitespace
            && !self.selectors
            && (!self.line_breaks || (!segment.contains('\n') && !segment.contains('\r')))
        {
            output.text.push_str(segment);
            return output.record(base, segment.chars().count());
        }
        for (i, c) in segment.chars().enumerate() {
            if (self.line_breaks && matches!(c, '\r' | '\n'))
                || (self.whitespace && matches!(c, ' ' | '\t' | '\u{3000}'))
                || (self.selectors
                    && matches!(c, '\u{fe00}'..='\u{fe0f}' | '\u{e0100}'..='\u{e01ef}'))
            {
                continue;
            }
            // A replacement is emitted once, even if its text is itself a key.
            // Most characters have no variant, and the bitmap avoids hashing them.
            // Outside the BMP the set would add a binary search before the hash.
            let known = c > '\u{ffff}' || self.variant_keys.contains(c);
            let variant = known.then(|| self.variants.get(&c)).flatten();
            let count = if let Some((replacement, count)) = variant {
                output.text.push_str(replacement);
                *count
            } else {
                output.text.push(c);
                1
            };
            output.record(base + i, count)?;
        }
        Ok(())
    }
}

#[derive(Default)]
struct Output {
    text: String,
    length: usize,
    norm_starts: Option<Vec<u8>>,
    src_starts: Vec<u8>,
    next_source: Option<usize>,
}

impl Output {
    fn record(&mut self, source: usize, count: usize) -> Result<(), Error> {
        // Python array("I") consumes native-endian bytes without boxing one
        // integer per character. Strict maps need only the start of each run.
        if let Some(norm_starts) = &mut self.norm_starts {
            if self.next_source != Some(source) {
                norm_starts.extend(offset(self.length)?);
                self.src_starts.extend(offset(source)?);
            }
            self.next_source = Some(source + count);
        } else {
            let position = offset(source)?;
            for _ in 0..count {
                self.src_starts.extend(position);
            }
        }
        self.length += count;
        Ok(())
    }
}

fn offset(value: usize) -> Result<[u8; 4], Error> {
    u32::try_from(value)
        .map(u32::to_ne_bytes)
        .map_err(|_| Error::Offset)
}

pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<Normalizer>()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn positions(bytes: &[u8]) -> Vec<u32> {
        bytes
            .chunks_exact(4)
            .map(|word| u32::from_ne_bytes(word.try_into().unwrap()))
            .collect()
    }

    #[test]
    fn removals_use_output_code_points_after_expansion_and_deletion() {
        let plan = Normalizer::new(
            (true, true, true),
            vec![
                ('甲', "乙丙".into()),
                ('乙', "丁".into()),
                ('\n', "甲".into()),
            ],
            Some(("〔".into(), "〕".into())),
            Some(("〈".into(), "〉".into())),
        )
        .unwrap();
        let (text, runs, sources, notes, annotations) = plan
            .apply("甲\n乙\u{e0100}〔丙〕〔〕〈丙〉\u{3000}\u{20000}丁")
            .unwrap();
        assert_eq!(text, "乙丙丁\u{20000}丁");
        assert_eq!(runs, None);
        assert_eq!(positions(&sources), [0, 0, 2, 13, 14]);
        assert_eq!(notes, [(3, 4, 7), (3, 7, 9)]);
        assert_eq!(annotations, [(3, 9, 12)]);
    }

    #[test]
    fn variant_keys_outside_the_bmp_are_exact() {
        let plan = Normalizer::new(
            (true, false, false),
            vec![('\u{24e00}', "甲".into()), ('乙', "\u{20000}".into())],
            None,
            None,
        )
        .unwrap();
        // U+4E00 and U+24E00 share their low sixteen bits.
        let (text, ..) = plan.apply("\u{4e00}\u{24e00}乙\n\u{20000}").unwrap();
        assert_eq!(text, "\u{4e00}甲\u{20000}\u{20000}");
    }

    #[test]
    fn strict_maps_preserve_kept_runs_and_marker_precedence() {
        let plan = Normalizer::new(
            (true, false, false),
            vec![],
            Some(("{{".into(), "}}".into())),
            Some(("{".into(), "}".into())),
        )
        .unwrap();
        let input = "\n甲乙{{丙}}丁{戊}甲\r\n乙";
        let (text, runs, sources, _, _) = plan.apply(input).unwrap();
        assert_eq!(text, "甲乙丁甲乙");
        assert_eq!(positions(&runs.unwrap()), [0, 2, 3, 4]);
        assert_eq!(positions(&sources), [1, 8, 12, 15]);
        assert_eq!(
            plan.source_notes(input).unwrap(),
            [(3, 8, "note"), (9, 12, "annotation")]
        );
    }

    #[test]
    fn malformed_markers_report_source_code_point_offsets() {
        let plan = Normalizer::new(
            (true, false, false),
            vec![],
            Some(("〔".into(), "〕".into())),
            Some(("〈".into(), "〉".into())),
        )
        .unwrap();
        for (input, expected) in [
            ("\u{20000}〔甲", "note opened at 1 is never closed"),
            (
                "\u{20000}〔甲〕〉",
                "closing annotation marker outside a annotation at 4",
            ),
        ] {
            assert!(matches!(plan.apply(input), Err(Error::Markup(msg)) if msg == expected));
        }
    }
}
