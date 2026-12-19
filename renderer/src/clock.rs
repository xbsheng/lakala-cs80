use std::sync::OnceLock;

use chrono::{DateTime, Local, Utc};

static SNAPSHOT_TIME: OnceLock<DateTime<Utc>> = OnceLock::new();

pub fn freeze(at: DateTime<Utc>) {
    SNAPSHOT_TIME.set(at).expect("snapshot time already set");
}

pub fn utc() -> DateTime<Utc> {
    SNAPSHOT_TIME.get().copied().unwrap_or_else(Utc::now)
}

pub fn local() -> DateTime<Local> {
    utc().with_timezone(&Local)
}
