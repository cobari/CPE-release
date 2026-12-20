//! Source positions of contiguous open-slot ends (M0 sections 1.7 and 4.4).

use pyo3::exceptions::{PyIndexError, PyValueError};
use pyo3::prelude::*;

enum Sources {
    Units(Box<[u32]>, bool),
    Runs(Box<[(u32, u32)]>),
}

#[pyclass(frozen, module = "cpe._native")]
pub struct EndMap {
    first: u32,
    last: u32,
    data: Sources,
    #[pyo3(get)]
    source_digits: u64,
    #[pyo3(get)]
    inexact_count: u32,
}

fn words(bytes: &[u8]) -> impl Iterator<Item = u32> + '_ {
    // The caller slices array('I') in this process. No file data crosses
    // this interface, and every slice contains whole four-byte words.
    bytes
        .chunks_exact(4)
        .map(|w| u32::from_ne_bytes([w[0], w[1], w[2], w[3]]))
}

fn digits(mut start: u64, stop: u64) -> u64 {
    let mut total = 0;
    while start < stop {
        let width = start.ilog10() + 1;
        let end = stop.min(10_u64.pow(width));
        total += (end - start) * u64::from(width);
        start = end;
    }
    total
}

#[pymethods]
impl EndMap {
    #[staticmethod]
    fn units(first: u32, starts: &[u8], last_exact: bool) -> PyResult<Self> {
        let invalid = || PyValueError::new_err("invalid unit end map");
        if first == 0 || starts.is_empty() || starts.len() % 4 != 0 {
            return Err(invalid());
        }
        let count = u32::try_from(starts.len() / 4).map_err(|_| invalid())?;
        let last = first.checked_add(count - 1).ok_or_else(invalid)?;
        let data: Box<[_]> = words(starts).collect();
        let mut inexact_count = u32::from(!last_exact);
        let mut source_digits = 0;
        for (i, &value) in data.iter().enumerate() {
            if i > 0 {
                if data[i - 1] > value {
                    return Err(invalid());
                }
                inexact_count += u32::from(data[i - 1] == value);
            }
            source_digits += u64::from((u64::from(value) + 1).ilog10() + 1);
        }
        Ok(Self {
            first,
            last,
            data: Sources::Units(data, last_exact),
            source_digits,
            inexact_count,
        })
    }

    #[staticmethod]
    fn runs(first: u32, last: u32, normalized: &[u8], sources: &[u8]) -> PyResult<Self> {
        let invalid = || PyValueError::new_err("invalid run end map");
        if first == 0
            || first > last
            || normalized.is_empty()
            || normalized.len() != sources.len()
            || normalized.len() % 4 != 0
        {
            return Err(invalid());
        }
        let data: Box<[_]> = words(normalized).zip(words(sources)).collect();
        let mut source_digits = 0;
        let mut start = first;
        let mut previous = 0;
        for (i, &(norm, src)) in data.iter().enumerate() {
            // A run at n supplies ends strictly AFTER n. The boundary at n
            // belongs to the preceding source run even across a deletion.
            let end = data.get(i + 1).map_or(last, |&(n, _)| n);
            if norm >= start || start > end || end > last || u64::from(src) < previous {
                return Err(invalid());
            }
            let lo = u64::from(src) + u64::from(start - norm);
            previous = u64::from(src) + u64::from(end - norm);
            source_digits += digits(lo, previous + 1);
            start = end.saturating_add(1);
        }
        Ok(Self {
            first,
            last,
            data: Sources::Runs(data),
            source_digits,
            inexact_count: 0,
        })
    }

    fn at(&self, position: u32) -> PyResult<(u64, bool)> {
        if position < self.first || position > self.last {
            return Err(PyIndexError::new_err("position outside end map"));
        }
        Ok(match &self.data {
            Sources::Units(data, last_exact) => {
                let index = (position - self.first) as usize;
                let source = data[index];
                let exact = data.get(index + 1).map_or(*last_exact, |&s| s != source);
                (u64::from(source) + 1, exact)
            }
            Sources::Runs(data) => {
                let i = data.partition_point(|&(n, _)| n < position);
                let (norm, source) = data[i - 1];
                (u64::from(source) + u64::from(position - norm), true)
            }
        })
    }

    fn columns(&self, first: u32, last: u32) -> PyResult<(Vec<u64>, Vec<bool>)> {
        if first > last || first < self.first || last > self.last {
            return Err(PyIndexError::new_err("range outside end map"));
        }
        let size = (last - first + 1) as usize;
        let mut sources = Vec::with_capacity(size);
        let mut flags = Vec::with_capacity(size);
        for position in first..=last {
            let (src, exact) = self.at(position)?;
            sources.push(src);
            flags.push(exact);
        }
        Ok((sources, flags))
    }

    #[getter]
    fn storage_bytes(&self) -> usize {
        match &self.data {
            Sources::Units(data, _) => size_of_val(&**data),
            Sources::Runs(data) => size_of_val(&**data),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn packed(words: &[u32]) -> Vec<u8> {
        words.iter().flat_map(|n| n.to_ne_bytes()).collect()
    }

    #[test]
    fn a_clipped_expansion_keeps_the_right_edge_flag() {
        let map = EndMap::units(12, &packed(&[8, 8, 9]), false).unwrap();
        assert_eq!(map.at(12).unwrap(), (9, false));
        assert_eq!(map.at(13).unwrap(), (9, true));
        assert_eq!(map.at(14).unwrap(), (10, false));
        assert_eq!((map.inexact_count, map.source_digits), (2, 4));
    }

    #[test]
    fn count_decimal_widths_across_gaps() {
        let map = EndMap::runs(8, 13, &packed(&[0, 10]), &packed(&[0, 98])).unwrap();
        assert_eq!(map.at(10).unwrap(), (10, true));
        assert_eq!(map.at(11).unwrap(), (99, true));
        assert_eq!(map.source_digits, 1 + 1 + 2 + 2 + 3 + 3);
    }
}
