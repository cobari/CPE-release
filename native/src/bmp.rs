//! Character sets with a bitmap for the Basic Multilingual Plane.

#[derive(Clone)]
pub(crate) struct BmpSet {
    bits: Box<[u64; 1024]>,
    extra: Vec<char>,
}

impl BmpSet {
    pub(crate) fn from_chars(chars: impl IntoIterator<Item = char>) -> Self {
        let mut bits = Box::new([0u64; 1024]);
        let mut extra = Vec::new();
        for c in chars {
            let code = c as u32;
            if code < 0x10000 {
                bits[(code >> 6) as usize] |= 1u64 << (code & 63);
            } else {
                extra.push(c);
            }
        }
        extra.sort_unstable();
        extra.dedup();
        Self { bits, extra }
    }

    #[inline]
    pub(crate) fn contains(&self, c: char) -> bool {
        let code = c as u32;
        if code < 0x10000 {
            (self.bits[(code >> 6) as usize] & (1u64 << (code & 63))) != 0
        } else {
            !self.extra.is_empty() && self.extra.binary_search(&c).is_ok()
        }
    }
}
