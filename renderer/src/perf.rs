use std::sync::atomic::{AtomicBool, Ordering::Relaxed};
use std::time::Instant;

static ENABLED: AtomicBool = AtomicBool::new(false);

pub fn init() {
    ENABLED.store(std::env::var_os("CS80_RENDER_PERF").is_some(), Relaxed);
}

pub fn start() -> Option<Instant> {
    ENABLED.load(Relaxed).then(Instant::now)
}

pub fn count(name: &str, value: usize) {
    if ENABLED.load(Relaxed) {
        println!("perf {name} {value}");
    }
}

pub fn elapsed(stage: &str, start: Option<Instant>) {
    if let Some(start) = start {
        if ENABLED.load(Relaxed) {
            println!("perf {stage} {}", start.elapsed().as_micros());
        }
    }
}

// Requested capacity at explicit pixel and wire-buffer allocations.
pub fn buffer(bytes: usize) {
    count("buffer_bytes", bytes);
}
