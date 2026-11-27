//! A small fast generator for the environment's draws and random opponents:
//! xoshiro256++ seeded through `SplitMix64`.

/// `SplitMix64`'s step: the next state and its output.
const fn split_mix(state: u64) -> (u64, u64) {
    let state = state.wrapping_add(0x9E37_79B9_7F4A_7C15);
    let mut z = state;
    z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
    (state, z ^ (z >> 31))
}

/// xoshiro256++ (Blackman and Vigna).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Rng {
    s: [u64; 4],
}

impl Rng {
    /// A generator for stream `stream` of `seed`: each environment of a
    /// vector gets its own stream, so a run does not depend on the threads.
    #[must_use]
    pub fn new(seed: u64, stream: u64) -> Self {
        let (mut state, _) = split_mix(seed ^ stream.wrapping_mul(0xD1B5_4A32_D192_ED03));
        let mut s = [0; 4];
        for word in &mut s {
            let (next, out) = split_mix(state);
            state = next;
            *word = out;
        }
        Self { s }
    }

    pub fn next_u64(&mut self) -> u64 {
        let [s0, s1, s2, s3] = self.s;
        let out = s0.wrapping_add(s3).rotate_left(23).wrapping_add(s0);
        let t = s1 << 17;
        let mut s = [s0, s1, s2 ^ s0, s3 ^ s1];
        s[1] ^= s[2];
        s[0] ^= s[3];
        s[2] ^= t;
        s[3] = s[3].rotate_left(45);
        self.s = s;
        out
    }

    /// A uniform number in `0..n` (Lemire's method, without bias); 0 for `n == 0`.
    pub fn below(&mut self, n: u32) -> u32 {
        if n == 0 {
            return 0;
        }
        let n = u64::from(n);
        let threshold = (u64::MAX - n + 1) % n;
        loop {
            let product = u128::from(self.next_u64()) * u128::from(n);
            #[expect(clippy::cast_possible_truncation, reason = "the low half of the product")]
            let low = product as u64;
            if low >= threshold {
                return u32::try_from(product >> 64).unwrap_or(0);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::Rng;

    #[test]
    fn below_is_in_range_and_covers_it() {
        let mut rng = Rng::new(7, 0);
        let mut seen = [0u32; 5];
        for _ in 0..5000 {
            seen[usize::try_from(rng.below(5)).unwrap()] += 1;
        }
        assert!(seen.iter().all(|count| (800..1200).contains(count)), "{seen:?}");
        assert_eq!(rng.below(0), 0);
        assert_ne!(Rng::new(7, 0), Rng::new(7, 1), "streams differ");
    }
}
