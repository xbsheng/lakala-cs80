use std::io::Cursor;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, SyncSender};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use skia_safe::{EncodedImageFormat, Image};
use tiny_http::{Header, Method, Response, Server, StatusCode};

use crate::layout::Layout;
use crate::perf;

const MAX_REQUESTED: usize = 8;
const LEASE: Duration = Duration::from_secs(10);
const REFRESH: Duration = Duration::from_secs(1);

struct Frame {
    png: Arc<[u8]>,
    at: Instant,
}

struct Requested {
    id: String,
    seen: Instant,
    frame: Option<Frame>,
}

pub struct Preview {
    generation: u64,
    revision: String,
    pages: Vec<String>,
    active: String,
    active_seen: Option<Instant>,
    active_frame: Option<Frame>,
    requested: Vec<Requested>,
}

impl Preview {
    fn new(layout: &Layout) -> Self {
        let mut preview = Self {
            generation: 0,
            revision: String::new(),
            pages: Vec::new(),
            active: String::new(),
            active_seen: None,
            active_frame: None,
            requested: Vec::new(),
        };
        preview.set_layout(layout);
        preview
    }

    pub fn set_layout(&mut self, layout: &Layout) {
        let revision = layout.layout_revision.as_deref().unwrap_or("local");
        let active = layout
            .active_page()
            .map(|page| page.id.as_str())
            .unwrap_or("");
        if self.revision != revision || layout.layout_revision.is_none() {
            self.generation += 1;
            self.revision = revision.to_owned();
            self.pages = layout.pages.iter().map(|page| page.id.clone()).collect();
            self.requested.clear();
            self.active_frame = None;
        }
        if self.active != active {
            self.generation += 1;
            self.active = active.to_owned();
            self.active_frame = None;
        }
    }

    pub fn generation(&self) -> u64 {
        self.generation
    }

    pub fn report_cache(&self) {
        let frames = self.active_frame.iter().chain(
            self.requested.iter().filter_map(|page| page.frame.as_ref()),
        );
        perf::count("preview_cache_pages", self.requested.len());
        perf::count("preview_cache_bytes", frames.map(|frame| frame.png.len()).sum());
    }

    pub fn active_live(&self, now: Instant) -> bool {
        self.active_frame.is_none()
            || self.active_seen.is_some_and(|seen| now.duration_since(seen) < LEASE)
    }

    pub fn active_due(&self, now: Instant, refresh: Duration, dirty: bool) -> bool {
        self.active_frame.as_ref().is_none_or(|frame| {
            dirty && self.active_seen.is_some_and(|seen| now.duration_since(seen) < LEASE)
                && now.duration_since(frame.at) >= refresh
        })
    }

    pub fn next_page(&mut self, now: Instant) -> Option<String> {
        self.requested.retain(|page| now.duration_since(page.seen) < LEASE);
        self.requested
            .iter()
            .filter(|page| page.id != self.active)
            .filter(|page| {
                page.frame.as_ref().is_none_or(|frame| now.duration_since(frame.at) >= REFRESH)
            })
            .min_by_key(|page| page.frame.as_ref().map(|frame| frame.at))
            .map(|page| page.id.clone())
    }

    pub fn publish_active(&mut self, png: Vec<u8>) {
        if !png.is_empty() {
            self.active_frame = Some(Frame { png: png.into(), at: Instant::now() });
        }
    }

    pub fn publish_page(&mut self, id: &str, png: Vec<u8>) {
        if !png.is_empty() {
            if let Some(page) = self.requested.iter_mut().find(|page| page.id == id) {
                page.frame = Some(Frame { png: png.into(), at: Instant::now() });
            }
        }
    }

    fn get(&mut self, id: &str, revision: &str, now: Instant) -> (u16, Option<Arc<[u8]>>) {
        // 布局可能还在 host → renderer 的同步途中。
        if revision != self.revision {
            return (202, None);
        }
        if id == self.active {
            self.active_seen = Some(now);
            return frame_response(&self.active_frame);
        }
        if !self.pages.iter().any(|page| page == id) {
            return (404, None);
        }
        self.requested.retain(|page| now.duration_since(page.seen) < LEASE);
        if let Some(page) = self.requested.iter_mut().find(|page| page.id == id) {
            page.seen = now;
            return frame_response(&page.frame);
        }
        if self.requested.len() == MAX_REQUESTED {
            let (oldest, _) = self.requested
                .iter()
                .enumerate()
                .min_by_key(|(_, page)| page.seen)
                .unwrap();
            self.requested.remove(oldest);
        }
        self.requested.push(Requested { id: id.to_owned(), seen: now, frame: None });
        (202, None)
    }
}

pub struct EncodeBatch {
    pub generation: u64,
    pub active: Option<Image>,
    pub page: Option<(String, Image)>,
}

pub struct Encoder {
    sender: Option<SyncSender<EncodeBatch>>,
    busy: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
}

impl Encoder {
    pub fn new(preview: Arc<Mutex<Preview>>) -> Self {
        let (sender, receiver) = mpsc::sync_channel::<EncodeBatch>(1);
        let busy = Arc::new(AtomicBool::new(false));
        let encoding = Arc::clone(&busy);
        let renderer = thread::current();
        let thread = thread::spawn(move || {
            while let Ok(batch) = receiver.recv() {
                if preview.lock().unwrap().generation() == batch.generation {
                    if let Some(image) = batch.active {
                        let png = encode_png(image);
                        let mut state = preview.lock().unwrap();
                        if state.generation() == batch.generation {
                            state.publish_active(png);
                        }
                    }
                    if let Some((id, image)) = batch.page {
                        let png = encode_png(image);
                        let mut state = preview.lock().unwrap();
                        if state.generation() == batch.generation {
                            state.publish_page(&id, png);
                        }
                    }
                }
                encoding.store(false, Ordering::Release);
                renderer.unpark();
            }
        });
        Self { sender: Some(sender), busy, thread: Some(thread) }
    }

    pub fn idle(&self) -> bool {
        !self.busy.load(Ordering::Acquire)
    }

    pub fn submit(&self, batch: EncodeBatch) {
        self.busy.store(true, Ordering::Release);
        self.sender.as_ref().unwrap().try_send(batch).expect("idle encoder");
    }
}

impl Drop for Encoder {
    fn drop(&mut self) {
        self.sender.take();
        self.thread.take().unwrap().join().expect("encoder thread");
    }
}

#[allow(deprecated)]
pub fn encode_png(image: Image) -> Vec<u8> {
    let started = perf::start();
    let png = image
        .encode_to_data(EncodedImageFormat::PNG)
        .map(|data| data.as_bytes().to_vec())
        .unwrap_or_default();
    perf::elapsed("png", started);
    png
}

fn frame_response(frame: &Option<Frame>) -> (u16, Option<Arc<[u8]>>) {
    match frame {
        Some(frame) => (200, Some(Arc::clone(&frame.png))),
        None => (202, None),
    }
}

fn header(name: &str, value: &str) -> Header {
    Header::from_bytes(name, value).unwrap()
}

fn headers() -> Vec<Header> {
    vec![
        header("Access-Control-Allow-Origin", "*"),
        header("Access-Control-Allow-Methods", "GET, OPTIONS"),
        header("Access-Control-Expose-Headers", "X-CS80-Preview-Page, X-CS80-Layout-Revision"),
        header("Cache-Control", "no-store"),
    ]
}

fn query(url: &str, key: &str) -> Result<Option<String>, ()> {
    let Some((_, query)) = url.split_once('?') else {
        return Ok(None);
    };
    query.split('&')
        .map(|param| param.split_once('=').unwrap_or((param, "")))
        .find(|(name, _)| *name == key)
        .map(|(_, value)| {
            urlencoding::decode(&value.replace('+', " "))
                .map(|v| v.into_owned())
                .map_err(|_| ())
        })
        .transpose()
}

/// GET /preview.png reads the active page by default. A page-scoped request supplies
/// both page and revision, and receives 202 until that exact pair has a PNG.
pub fn start(addr: &str, push_enabled: bool, layout: &Layout) -> Option<Arc<Mutex<Preview>>> {
    let server = match Server::http(addr) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("preview server {addr}: {e}");
            return None;
        }
    };
    let preview = Arc::new(Mutex::new(Preview::new(layout)));
    let shared = Arc::clone(&preview);
    let renderer = thread::current();
    thread::spawn(move || {
        for request in server.incoming_requests() {
            let url = request.url();
            let path = url.split('?').next().unwrap_or("/");
            let mut headers = headers();
            if request.method() == &Method::Options {
                let mut resp = Response::new_empty(StatusCode(204));
                for h in headers {
                    resp.add_header(h);
                }
                let _ = request.respond(resp);
                continue;
            }
            if request.method() != &Method::Get {
                let _ = request.respond(Response::from_string("method not allowed").with_status_code(405));
                continue;
            }
            match path {
                "/preview.png" => {
                    let (id, revision, status, png) = {
                        let mut state = shared.lock().unwrap();
                        let key = match (query(url, "page"), query(url, "revision")) {
                            (Ok(None), Ok(None)) => Some((state.active.clone(), state.revision.clone())),
                            (Ok(Some(id)), Ok(Some(revision)))
                                if !id.is_empty() && !revision.is_empty() =>
                            {
                                Some((id, revision))
                            }
                            _ => None,
                        };
                        match key {
                            Some((id, revision)) => {
                                let (status, png) = state.get(&id, &revision, Instant::now());
                                if revision == state.revision && matches!(status, 200 | 202) {
                                    renderer.unpark();
                                }
                                (id, revision, status, png)
                            }
                            None => (String::new(), String::new(), 400, None),
                        }
                    };
                    headers.push(header("X-CS80-Preview-Page", &urlencoding::encode(&id)));
                    headers.push(header("X-CS80-Layout-Revision", &urlencoding::encode(&revision)));
                    if let Some(png) = png {
                        headers.push(header("Content-Type", "image/png"));
                        let len = png.len();
                        let _ = request.respond(Response::new(
                            StatusCode(status), headers, Cursor::new(png), Some(len), None,
                        ));
                    } else {
                        let message = match status {
                            202 => "pending",
                            404 => "page not found",
                            _ => "page and revision are both required",
                        };
                        let mut resp = Response::from_string(message).with_status_code(status);
                        for h in headers {
                            resp.add_header(h);
                        }
                        let _ = request.respond(resp);
                    }
                }
                "/health" => {
                    let ready = shared.lock().unwrap().active_frame.is_some();
                    let body = serde_json::json!({
                        "ok": true,
                        "frame": if ready { "ready" } else { "pending" },
                        "push_enabled": push_enabled,
                    });
                    let mut resp = Response::from_string(body.to_string());
                    resp.add_header(header("Content-Type", "application/json"));
                    for h in headers {
                        resp.add_header(h);
                    }
                    let _ = request.respond(resp);
                }
                _ => {
                    let mut resp = Response::from_string("not found").with_status_code(404);
                    for h in headers {
                        resp.add_header(h);
                    }
                    let _ = request.respond(resp);
                }
            }
        }
    });
    Some(preview)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn layout(active: &str, revision: &str, count: usize) -> Layout {
        serde_json::from_value(json!({
            "layoutRevision": revision,
            "activePage": active,
            "pages": (0..count).map(|i| json!({"id": format!("page {i}")})).collect::<Vec<_>>(),
        })).unwrap()
    }

    fn assert_frame(preview: &mut Preview, id: &str, revision: &str, byte: u8) {
        let (status, png) = preview.get(id, revision, Instant::now());
        assert_eq!(status, 200);
        assert_eq!(png.unwrap().as_ref(), &[byte]);
    }

    #[test]
    fn cold_start_and_interleaved_clients_only_receive_matching_frames() {
        let mut state = Preview::new(&layout("page 0", "r1", 3));
        let now = Instant::now();
        for id in ["page 0", "page 1", "page 2"] {
            assert_eq!(state.get(id, "r1", now), (202, None));
        }
        state.publish_active(vec![0]);
        for byte in [1, 2] {
            let id = state.next_page(Instant::now()).unwrap();
            assert_eq!(id, format!("page {byte}"));
            state.publish_page(&id, vec![byte]);
        }
        for _ in 0..3 {
            assert_frame(&mut state, "page 2", "r1", 2);
            assert_frame(&mut state, "page 0", "r1", 0);
            assert_frame(&mut state, "page 1", "r1", 1);
        }
        state.set_layout(&layout("page 1", "r1", 3));
        assert_eq!(state.get("page 1", "r1", Instant::now()), (202, None));
        assert_frame(&mut state, "page 2", "r1", 2);
        state.publish_active(vec![3]);
        assert_frame(&mut state, "page 1", "r1", 3);
        state.set_layout(&layout("page 1", "r2", 3));
        assert_eq!(state.get("page 1", "r1", Instant::now()), (202, None));
        assert_eq!(state.get("page 2", "r2", Instant::now()), (202, None));
        state.publish_active(vec![4]);
        assert_frame(&mut state, "page 1", "r2", 4);
        assert_eq!(state.get("absent", "r2", Instant::now()), (404, None));
    }

    #[test]
    fn evicts_oldest_requests_and_expires_inactive_leases() {
        let mut state = Preview::new(&layout("page 0", "r1", MAX_REQUESTED + 2));
        let now = Instant::now();
        for i in 1..=MAX_REQUESTED + 1 {
            assert_eq!(state.get(&format!("page {i}"), "r1", now), (202, None));
        }
        assert_eq!(state.requested.len(), MAX_REQUESTED);
        assert_eq!(state.next_page(now).as_deref(), Some("page 2"));
        assert!(state.next_page(now + LEASE).is_none());
        assert!(state.requested.is_empty());
    }

    #[test]
    fn encoder_discards_a_batch_from_an_older_layout_generation() {
        let preview = Arc::new(Mutex::new(Preview::new(&layout("page 0", "r1", 2))));
        let mut surface = crate::make_surface();
        let generation = preview.lock().unwrap().generation();
        preview.lock().unwrap().set_layout(&layout("page 0", "r2", 2));
        let encoder = Encoder::new(Arc::clone(&preview));
        encoder.submit(EncodeBatch {
            generation,
            active: Some(surface.image_snapshot()),
            page: None,
        });
        drop(encoder);
        assert_eq!(preview.lock().unwrap().get("page 0", "r2", Instant::now()), (202, None));
    }
}
