//! Optional native backend for the Host's editor asset version.

use std::env;
use std::fs;
use std::io;
use std::path::PathBuf;
use std::time::UNIX_EPOCH;

fn latest_mtime(root: PathBuf) -> f64 {
    let mut newest = 0.0_f64;
    let mut dirs = vec![root];
    while let Some(dir) = dirs.pop() {
        let Ok(entries) = fs::read_dir(dir) else {
            continue;
        };
        for entry in entries.flatten() {
            let Ok(kind) = entry.file_type() else {
                continue;
            };
            if kind.is_dir() {
                dirs.push(entry.path());
                continue;
            }
            // Match os.walk + getmtime: follow file links, skip directory links.
            let metadata = if kind.is_symlink() {
                fs::metadata(entry.path())
            } else {
                entry.metadata()
            };
            let Ok(metadata) = metadata else {
                continue;
            };
            if metadata.is_dir() {
                continue;
            }
            if let Some(elapsed) = metadata
                .modified()
                .ok()
                .and_then(|mtime| mtime.duration_since(UNIX_EPOCH).ok())
            {
                let seconds = elapsed.as_secs() as f64 + elapsed.subsec_nanos() as f64 * 1e-9;
                newest = newest.max(seconds);
            }
        }
    }
    newest
}

fn main() -> io::Result<()> {
    let mut args = env::args_os().skip(1);
    let (Some(root), None) = (args.next(), args.next()) else {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "usage: cs80-web-build WEB_ROOT",
        ));
    };
    println!("{:.0}", latest_mtime(root.into()) * 1000.0);
    Ok(())
}
