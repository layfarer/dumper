use pyo3::prelude::*;

#[pymodule]
mod fastmath {
    use pyo3::prelude::*;

    /// Trivial division, same algo as the Python version.
    #[pyfunction]
    fn is_prime(n: u64) -> bool {
        n >= 2 && (2..=n.isqrt()).all(|d| !n.is_multiple_of(d))
    }

    /// The whole loop runs in Rust: only one FFI call.
    #[pyfunction]
    fn count_primes(limit: u64) -> usize {
        (0..limit).filter(|&n| is_prime(n)).count()
    }

    /// Tiny function used to measure the cost of crossing the FFI boundary.
    #[pyfunction]
    fn add(a: u64, b: u64) -> u64 {
        a + b
    }
}
