use anyhow::{Context, Result};
use serde::Deserialize;
use crate::perf;
use skia_safe::{ColorType, Surface};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::Duration;

pub const WIDTH: usize = 800;
pub const HEIGHT: usize = 1280;
const TILE_W: usize = 32;
const TILE_H: usize = 16;

pub struct Push {
    host: String,
    agent: ureq::Agent,
    prev: Vec<u16>,
    prev_seq: Option<u64>,
    ack_started: Option<std::time::Instant>,
    available: bool,
    pending: Option<u64>,
    ack_wait: bool,
    session: String,
    client_id: String,
    lease: String,
    /// 连续失败次数 / 下次重试时间：没接屏时别每帧都转 3 MB 整帧 + 刷日志。
    fail_streak: u32,
    retry_at: Option<std::time::Instant>,
    // 复用缓冲：每帧 4 MB 像素 + 2 MB BGR565 若重复分配，macOS malloc 不归还导致 RSS 翻倍。
    scratch: Vec<u16>,
    rgb: Vec<u8>,
    patch_body: Vec<u8>,
    dirty: Vec<(usize, usize)>,
}

#[derive(Deserialize)]
struct FrameStatus {
    session: String,
    ready: bool,
    accepted: u64,
    pending: Option<u64>,
    completed: Option<u64>,
    need_full: bool,
    queued: Option<bool>,
    lease: Option<String>,
    #[serde(default)]
    ack_wait: bool,
}

impl Push {
    pub fn new(host: impl Into<String>) -> Self {
        let agent = ureq::AgentBuilder::new()
            .timeout(std::time::Duration::from_secs(3))
            .build();
        let started = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos();
        Self {
            host: host.into().trim_end_matches('/').to_string(),
            agent,
            prev: Vec::new(),
            prev_seq: None,
            ack_started: None,
            available: false,
            pending: None,
            ack_wait: false,
            session: String::new(),
            client_id: format!("{}-{started}", std::process::id()),
            lease: String::new(),
            fail_streak: 0,
            retry_at: None,
            scratch: Vec::new(),
            rgb: Vec::new(),
            patch_body: Vec::new(),
            dirty: Vec::new(),
        }
    }

    /// 退避中 = 这一帧无论渲染得多漂亮也发不出去（没接屏 / 设备掉线）。
    fn backing_off(&self) -> bool {
        self.retry_at.map(|at| std::time::Instant::now() < at).unwrap_or(false)
    }

    fn reset_base(&mut self) {
        self.prev_seq = None;
        self.ack_started = None;
    }

    fn wait_seq(&self) -> Option<u64> {
        self.pending.filter(|seq| self.ack_wait && Some(*seq) == self.prev_seq)
    }

    fn claim(&self, wait_seq: Option<u64>) -> Result<FrameStatus> {
        let mut request = self.agent
            .post(&format!("{}/api/push/claim", self.host))
            .set("X-CS80-Source", "rust")
            .set("X-CS80-Client", &self.client_id);
        if let Some(seq) = wait_seq {
            request = request.set("X-CS80-Wait-Ack", &seq.to_string());
        }
        Ok(request.send_bytes(&[])?.into_json()?)
    }

    pub fn push_once(&mut self, surface: &mut Surface) -> bool {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(20);
        while std::time::Instant::now() < deadline {
            self.push(surface);
            if let Some(seq) = self.prev_seq {
                let status = self.agent.get(&format!("{}/api/push/status", self.host)).call()
                    .ok().and_then(|response| response.into_json::<FrameStatus>().ok());
                if status.is_some_and(|s| s.ready && !s.need_full &&
                    s.session == self.session && s.completed == Some(seq)) {
                    return true;
                }
            }
            std::thread::sleep(std::time::Duration::from_millis(100));
        }
        false
    }

    /// The host assigns a sequence on enqueue. It can serve as a delta base
    /// only once the sidecar confirms the same sequence.
    pub fn push(&mut self, surface: &mut Surface) -> bool {
        if !self.poll(None) {
            return false;
        }
        let pixmap = surface.peek_pixels().expect("raster pixels");
        self.push_pixels(
            pixmap.bytes().expect("pixels"),
            pixmap.info().color_type() == ColorType::BGRA8888,
        )
    }

    fn poll(&mut self, wait_seq: Option<u64>) -> bool {
        if self.backing_off() {
            self.available = false;
            return false;
        }
        let started = perf::start();
        let status = self.claim(wait_seq);
        perf::elapsed("http_claim", started);
        let status = match status {
            Ok(status) => status,
            Err(e) => {
                self.available = false;
                self.fail(e, "status");
                return false;
            }
        };
        self.ok_reset();
        self.available = status.ready && status.lease.is_some();
        self.pending = status.pending;
        self.ack_wait = status.ack_wait;
        let Some(lease) = status.lease else {
            return false;
        };
        if !status.ready || status.pending.is_some() {
            return false;
        }
        if self.session == status.session && status.completed == self.prev_seq && !status.need_full {
            perf::elapsed("ack_observed", self.ack_started.take());
        }
        if self.lease != lease || self.session != status.session || status.need_full ||
            status.completed != self.prev_seq {
            self.reset_base();
        }
        self.session = status.session;
        self.lease = lease;

        true
    }

    fn push_pixels(&mut self, bytes: &[u8], bgra: bool) -> bool {
        self.prepare_pixels(bytes, bgra).is_none_or(|path| self.submit(path))
    }

    fn prepare_pixels(&mut self, bytes: &[u8], bgra: bool) -> Option<&'static str> {
        let started = perf::start();
        if self.scratch.capacity() < WIDTH * HEIGHT {
            perf::buffer(WIDTH * HEIGHT * 2);
        }
        self.scratch.resize(WIDTH * HEIGHT, 0);
        fill_bgr565(bytes, bgra, &mut self.scratch);
        perf::elapsed("convert_565", started);

        let path = if self.prev_seq.is_some() {
            diff(&self.prev, &self.scratch, &mut self.dirty);
            if self.dirty.is_empty() {
                return None;
            }
            if self.dirty.len() <= 120 { "/api/patch" } else { "/api/frame" }
        } else {
            "/api/frame"
        };
        if path == "/api/patch" {
            let len = 4 + self.dirty.len() * (4 + TILE_W * TILE_H * 2);
            self.patch_body.clear();
            if self.patch_body.capacity() < len {
                perf::buffer(len);
                self.patch_body.reserve_exact(len);
            }
            self.patch_body.extend_from_slice(&(self.dirty.len() as u32).to_le_bytes());
            for &(tx, ty) in &self.dirty {
                self.patch_body.extend_from_slice(&((tx * TILE_W) as u16).to_le_bytes());
                self.patch_body.extend_from_slice(&((ty * TILE_H) as u16).to_le_bytes());
                for row in 0..TILE_H {
                    let base = (ty * TILE_H + row) * WIDTH + tx * TILE_W;
                    for px in &self.scratch[base..base + TILE_W] {
                        self.patch_body.extend_from_slice(&px.to_le_bytes());
                    }
                }
            }
        } else {
            let started = perf::start();
            if self.rgb.capacity() < WIDTH * HEIGHT * 3 {
                perf::buffer(WIDTH * HEIGHT * 3);
            }
            self.rgb.resize(WIDTH * HEIGHT * 3, 0);
            fill_rgb888(bytes, bgra, &mut self.rgb);
            perf::elapsed("convert_rgb", started);
        }
        Some(path)
    }

    fn submit(&mut self, path: &str) -> bool {
        let body = if path == "/api/patch" { &self.patch_body } else { &self.rgb };
        let started = perf::start();
        let posted = self.post(path, body);
        perf::elapsed("http_submit", started);
        match posted {
            Ok(Some(seq)) => {
                self.prev_seq = Some(seq);
                self.ack_started = started;
                self.pending = Some(seq);
                std::mem::swap(&mut self.scratch, &mut self.prev);
                true
            }
            Ok(None) => false,
            Err(e) => {
                self.fail(e, path);
                false
            }
        }
    }

    /// 连续失败按 0.5→1→2→4→8 s 退避；日志只在第 1 次、每 50 次和恢复时打，别把 journal 刷爆。
    fn note_fail(&mut self, desc: String) {
        self.fail_streak += 1;
        if self.fail_streak == 1 || self.fail_streak % 50 == 0 {
            eprintln!("{}（连续 {} 次失败，退避中）", desc, self.fail_streak);
        }
        let secs = 0.5 * 2f32.powi(self.fail_streak.min(5) as i32 - 1);
        self.retry_at =
            Some(std::time::Instant::now() + std::time::Duration::from_secs_f32(secs.min(8.0)));
    }

    fn fail(&mut self, e: anyhow::Error, what: &str) {
        self.note_fail(format!("push {what}: {e}"));
    }

    fn ok_reset(&mut self) {
        if self.fail_streak > 0 {
            eprintln!("push 恢复（之前连续失败 {} 次）", self.fail_streak);
        }
        self.fail_streak = 0;
        self.retry_at = None;
    }

    fn post(&self, path: &str, body: &[u8]) -> Result<Option<u64>> {
        let mut req = self.agent.post(&format!("{}{path}", self.host))
            .set("Content-Type", "application/octet-stream")
            .set("X-CS80-Session", &self.session)
            .set("X-CS80-Lease", &self.lease);
        if let Some(base) = self.prev_seq {
            req = req.set("X-CS80-Base", &base.to_string());
        }
        let status: FrameStatus = req.send_bytes(body)?.into_json()?;
        if status.queued.context("missing enqueue result")? {
            Ok(Some(status.accepted))
        } else {
            Ok(None)
        }
    }

}

struct Snapshot {
    serial: u64,
    layout: u64,
    bytes: Vec<u8>,
    bgra: bool,
}

#[derive(Default)]
struct Snapshots {
    latest: Option<Snapshot>,
    spare: Vec<u8>,
}

#[derive(Default)]
struct WorkerState {
    snapshots: Mutex<Snapshots>,
    available: AtomicBool,
    stopping: AtomicBool,
}

pub struct Worker {
    state: Arc<WorkerState>,
    thread: Option<JoinHandle<()>>,
    serial: u64,
}

impl Worker {
    pub fn new(host: &str) -> Self {
        let state = Arc::new(WorkerState::default());
        let shared = Arc::clone(&state);
        let mut push = Push::new(host);
        let renderer = thread::current();
        let thread = thread::spawn(move || {
            let mut processed = None;
            let mut layout = None;
            while !shared.stopping.load(Ordering::Acquire) {
                let ready = push.poll(push.wait_seq());
                if shared.available.swap(push.available, Ordering::Relaxed) != push.available {
                    renderer.unpark();
                }
                if shared.stopping.load(Ordering::Acquire) {
                    break;
                }
                // Take the latest snapshot after the potentially slow claim. Hold
                // no queue lock while converting or diffing. HTTP only needs
                // the converted body, so release the snapshot before posting.
                if ready {
                    let latest = shared.snapshots.lock().unwrap().latest.take_if(|frame| {
                        push.prev_seq.is_none() || processed != Some(frame.serial)
                    });
                    if let Some(frame) = latest {
                        if layout != Some(frame.layout) {
                            layout = Some(frame.layout);
                            push.reset_base();
                        }
                        let path = push.prepare_pixels(&frame.bytes, frame.bgra);
                        let serial = frame.serial;
                        {
                            let mut snapshots = shared.snapshots.lock().unwrap();
                            if snapshots.latest.is_some() {
                                snapshots.spare = frame.bytes;
                            } else {
                                // Keep the latest frame for static reconnects.
                                snapshots.latest = Some(frame);
                            }
                        }
                        if path.is_none_or(|path| push.submit(path)) {
                            processed = Some(serial);
                        }
                    }
                }
                // An ACK-capable Host waits on its condition variable while
                // this exact sequence is pending. Legacy Hosts still poll.
                if push.available && push.wait_seq().is_some() {
                    continue;
                }
                let delay = if push.available && push.pending.is_some() {
                    Duration::from_millis(100)
                } else {
                    Duration::from_secs(1)
                };
                thread::park_timeout(delay);
            }
        });
        Self { state, thread: Some(thread), serial: 0 }
    }

    pub fn available(&self) -> bool {
        self.state.available.load(Ordering::Relaxed)
    }

    pub fn publish(&mut self, surface: &mut Surface, layout: u64) {
        let started = perf::start();
        let pixmap = surface.peek_pixels().expect("raster pixels");
        let bytes = pixmap.bytes().expect("pixels");
        self.serial += 1;
        {
            // Reuse the latest slot unless the worker took it for conversion.
            // The spare covers that overlap, so at most two pixels buffers live.
            let mut snapshots = self.state.snapshots.lock().unwrap();
            let mut buffer = snapshots.latest.take().map(|frame| frame.bytes)
                .unwrap_or_else(|| std::mem::take(&mut snapshots.spare));
            if buffer.len() == bytes.len() {
                buffer.copy_from_slice(bytes);
            } else {
                perf::buffer(bytes.len());
                buffer.extend_from_slice(bytes);
            }
            snapshots.latest = Some(Snapshot {
                serial: self.serial,
                layout,
                bytes: buffer,
                bgra: pixmap.info().color_type() == ColorType::BGRA8888,
            });
        }
        perf::elapsed("snapshot_copy", started);
        self.thread.as_ref().unwrap().thread().unpark();
    }
}

impl Drop for Worker {
    fn drop(&mut self) {
        self.state.stopping.store(true, Ordering::Release);
        let thread = self.thread.take().unwrap();
        thread.thread().unpark();
        thread.join().expect("push thread");
    }
}

fn fill_bgr565(bytes: &[u8], bgra: bool, out: &mut [u16]) {
    let (r, b) = if bgra { (2, 0) } else { (0, 2) };
    for (pixel, dst) in bytes.chunks_exact(4).zip(out) {
        *dst = ((pixel[b] as u16 & 0xf8) << 8)
            | ((pixel[1] as u16 & 0xfc) << 3)
            | (pixel[r] as u16 >> 3);
    }
}

fn fill_rgb888(bytes: &[u8], bgra: bool, out: &mut [u8]) {
    let (r, b) = if bgra { (2, 0) } else { (0, 2) };
    for (pixel, dst) in bytes.chunks_exact(4).zip(out.chunks_exact_mut(3)) {
        dst.copy_from_slice(&[pixel[r], pixel[1], pixel[b]]);
    }
}

fn diff(prev: &[u16], curr: &[u16], dirty: &mut Vec<(usize, usize)>) {
    dirty.clear();
    for ty in 0..(HEIGHT / TILE_H) {
        for tx in 0..(WIDTH / TILE_W) {
            for row in 0..TILE_H {
                let y = ty * TILE_H + row;
                let base = y * WIDTH + tx * TILE_W;
                if prev[base..base + TILE_W] != curr[base..base + TILE_W] {
                    dirty.push((tx, ty));
                    break;
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn shutdown_finishes_in_flight_claim_without_submitting() {
        use serde_json::json;
        use std::sync::mpsc;

        let server = tiny_http::Server::http("127.0.0.1:0").unwrap();
        let host = format!("http://{}", server.server_addr());
        let (claiming, claimed) = mpsc::channel();
        let worker = Worker::new(&host);
        let state = Arc::clone(&worker.state);
        let simulator = thread::spawn(move || {
            let req = server.recv_timeout(Duration::from_secs(5)).unwrap().unwrap();
            assert_eq!(req.url(), "/api/push/claim");
            claiming.send(()).unwrap();
            while !state.stopping.load(Ordering::Acquire) {
                thread::park_timeout(Duration::from_millis(5));
            }
            let status = json!({
                "session": "test", "lease": "lease", "ready": true,
                "accepted": 0, "need_full": true,
            });
            req.respond(tiny_http::Response::from_string(status.to_string())).unwrap();
            assert!(server.recv_timeout(Duration::from_millis(100)).unwrap().is_none());
        });
        claimed.recv_timeout(Duration::from_secs(5)).unwrap();
        let mut worker = worker;
        worker.publish(&mut crate::make_surface(), 0);
        drop(worker);
        simulator.join().unwrap();
    }

    #[test]
    fn slow_submit_coalesces_burst_and_recovers_after_reconnect() {
        for ack_wait in [false, true] {
            check_slow_submit(ack_wait);
        }
    }

    fn check_slow_submit(ack_wait: bool) {
        use serde_json::json;
        use skia_safe::{Color, Paint, Rect};
        use std::sync::mpsc;
        use std::time::Instant;

        let server = tiny_http::Server::http("127.0.0.1:0").unwrap();
        let host = format!("http://{}", server.server_addr());
        let (blocking, blocked) = mpsc::channel();
        let (release, released) = mpsc::channel();
        let (pending, saw_pending) = mpsc::channel();
        let (confirm, confirmed) = mpsc::channel();
        let (final_ack, saw_final_ack) = mpsc::channel();
        let simulator = thread::spawn(move || {
            let mut seq = 0;
            let mut observed_pending = false;
            let mut acked_first = false;
            let mut acked_patch = false;
            let mut reconnected = false;
            let mut pixels = Vec::new();
            let mut patch_body = Vec::new();
            loop {
                let mut req = server.recv_timeout(Duration::from_secs(5)).unwrap().unwrap();
                let mut body = Vec::new();
                req.as_reader().read_to_end(&mut body).unwrap();
                let mut queued = false;
                match req.url() {
                    "/api/push/claim" => {
                        if seq == 1 && !observed_pending {
                            let wait = req.headers().iter()
                                .find(|h| h.field.equiv("X-CS80-Wait-Ack"))
                                .map(|h| h.value.as_str());
                            assert_eq!(wait, ack_wait.then_some("1"));
                            pending.send(()).unwrap();
                            observed_pending = true;
                            if ack_wait {
                                confirmed.recv_timeout(Duration::from_secs(5)).unwrap();
                                acked_first = true;
                            }
                        } else if seq == 1 && !acked_first {
                            confirmed.recv_timeout(Duration::from_secs(5)).unwrap();
                            acked_first = true;
                        } else if seq == 2 && !acked_patch {
                            // Apply the pending tile only when the simulated device ACKs it.
                            for (i, pixel) in patch_body[8..].chunks_exact(2).enumerate() {
                                let index = i / TILE_W * WIDTH + i % TILE_W;
                                pixels[index] = u16::from_le_bytes([pixel[0], pixel[1]]);
                            }
                            for (i, &pixel) in pixels.iter().enumerate() {
                                let expected = if i % WIDTH < TILE_W && i / WIDTH < TILE_H {
                                    0xf800
                                } else {
                                    0x001f
                                };
                                assert_eq!(pixel, expected, "final display pixel {i}");
                            }
                        }
                    }
                    "/api/frame" if seq == 0 => {
                        assert!(body.chunks_exact(3).all(|pixel| pixel == [255, 0, 0]));
                        assert_eq!(body.len(), WIDTH * HEIGHT * 3);
                        pixels.resize(WIDTH * HEIGHT, 0x001fu16);
                        blocking.send(()).unwrap();
                        released.recv_timeout(Duration::from_secs(5)).unwrap();
                        seq = 1;
                        queued = true;
                    }
                    "/api/frame" => {
                        assert!(reconnected);
                        assert_eq!(seq, 2);
                        let session = req.headers().iter()
                            .find(|h| h.field.equiv("X-CS80-Session"))
                            .unwrap();
                        assert_eq!(session.value.as_str(), "restored");
                        assert_eq!(body.len(), WIDTH * HEIGHT * 3);
                        for (i, pixel) in body.chunks_exact(3).enumerate() {
                            let expected = if i % WIDTH < TILE_W && i / WIDTH < TILE_H {
                                [0, 0, 255]
                            } else {
                                [255, 0, 0]
                            };
                            assert_eq!(pixel, expected);
                        }
                        seq = 3;
                        queued = true;
                    }
                    "/api/patch" => {
                        assert!(acked_first);
                        assert_eq!(seq, 1);
                        assert_eq!(
                            req.headers().iter().find(|h| h.field.equiv("X-CS80-Base"))
                                .unwrap().value.as_str(),
                            "1",
                        );
                        assert_eq!(body.len(), 8 + TILE_W * TILE_H * 2);
                        assert_eq!(&body[..8], &[1, 0, 0, 0, 0, 0, 0, 0]);
                        patch_body = body;
                        seq = 2;
                        queued = true;
                    }
                    url => panic!("unexpected request {url}"),
                }
                let completed = if reconnected {
                    (seq == 3 && !queued).then_some(3)
                } else if acked_first && seq > 0 {
                    Some(if queued { seq - 1 } else { seq })
                } else {
                    None
                };
                let status = json!({
                    "session": if reconnected { "restored" } else { "test" },
                    "lease": "lease", "ready": true, "accepted": seq,
                    "completed": completed,
                    "pending": (queued || (seq == 1 && !acked_first)).then_some(seq),
                    "ack_wait": ack_wait,
                    "need_full": seq == 0 || (reconnected && completed.is_none()), "queued": queued,
                });
                req.respond(tiny_http::Response::from_string(status.to_string())).unwrap();
                if seq == 2 && !queued {
                    if acked_patch {
                        // The next request must be an idle claim. Then change the session
                        // to check recovery independently of same-page convergence.
                        reconnected = true;
                    } else {
                        acked_patch = true;
                        final_ack.send(Instant::now()).unwrap();
                    }
                }
                if seq == 3 && !queued {
                    break;
                }
            }
        });

        let mut worker = Worker::new(&host);
        let mut surface = crate::make_surface();
        surface.canvas().clear(Color::RED);
        worker.publish(&mut surface, 0);
        blocked.recv_timeout(Duration::from_secs(5)).unwrap();
        let buffer_address = || worker.state.snapshots.lock().unwrap().latest.as_ref()
            .unwrap().bytes.as_ptr();
        let before = buffer_address();
        let publish_tile = |worker: &mut Worker, surface: &mut Surface, color| {
            let mut paint = Paint::default();
            paint.set_color(color);
            surface.canvas().draw_rect(
                Rect::from_xywh(0.0, 0.0, TILE_W as f32, TILE_H as f32),
                &paint,
            );
            worker.publish(surface, 0);
        };
        for color in [Color::GREEN, Color::WHITE, Color::BLACK] {
            publish_tile(&mut worker, &mut surface, color);
        }
        let snapshots = worker.state.snapshots.lock().unwrap();
        assert_eq!(snapshots.latest.as_ref().unwrap().bytes.as_ptr(), before);
        assert!(snapshots.spare.is_empty());
        drop(snapshots);
        release.send(()).unwrap();
        saw_pending.recv_timeout(Duration::from_secs(5)).unwrap();
        let frozen_at = Instant::now();
        publish_tile(&mut worker, &mut surface, Color::BLUE);
        thread::sleep(Duration::from_millis(180));
        confirm.send(()).unwrap();
        let drained_at = saw_final_ack.recv_timeout(Duration::from_secs(5))
            .expect("same-page patch did not drain");
        eprintln!("ack_wait={ack_wait}: final /api/patch ACK after {:.1} ms, {} BGR565 pixels matched",
                  drained_at.duration_since(frozen_at).as_secs_f64() * 1000.0, WIDTH * HEIGHT);
        simulator.join().unwrap();
        let stopped = Instant::now();
        drop(worker);
        assert!(stopped.elapsed() < Duration::from_secs(2));
    }

    #[test]
    fn pixel_conversion_preserves_channel_order_and_565_quantization() {
        for (bytes, bgra) in [
            ([0x12, 0x83, 0xe9, 0xff, 0xf1, 0x05, 0x27, 0xff], false),
            ([0xe9, 0x83, 0x12, 0xff, 0x27, 0x05, 0xf1, 0xff], true),
        ] {
            let mut rgb = [0; 6];
            let mut bgr565 = [0; 2];
            fill_rgb888(&bytes, bgra, &mut rgb);
            fill_bgr565(&bytes, bgra, &mut bgr565);
            assert_eq!(rgb, [0x12, 0x83, 0xe9, 0xf1, 0x05, 0x27]);
            assert_eq!(bgr565, [0xec02, 0x203e]);
        }
    }

    #[test]
    fn diff_detects_changed_tile_only() {
        let prev = vec![0u16; WIDTH * HEIGHT];
        let mut curr = prev.clone();
        curr[0] = 1; // 左上角第一个 tile
        let mut dirty = Vec::new();
        diff(&prev, &curr, &mut dirty);
        assert_eq!(dirty, vec![(0, 0)]);
        diff(&prev, &prev, &mut dirty);
        assert!(dirty.is_empty());
        curr[5 * TILE_H * WIDTH + 5 * TILE_W] = 1;
        diff(&prev, &curr, &mut dirty);
        assert_eq!(dirty, vec![(0, 0), (5, 5)]);
    }

    #[test]
    fn static_reconnect_and_partial_patch_recover_to_latest_bgr565() {
        use serde_json::{json, Value};
        use skia_safe::{Color, Paint, Rect};
        use std::time::{Duration, Instant};

        let server = tiny_http::Server::http("127.0.0.1:0").unwrap();
        let mut pusher = Push::new(format!("http://{}", server.server_addr()));
        let status = |session, accepted, pending: Option<u64>, completed: Option<u64>, need_full| {
            json!({"session": session, "ready": true, "lease": "lease", "accepted": accepted,
                   "pending": pending, "completed": completed, "need_full": need_full})
        };
        let enqueue = |session, seq| json!({
            "session": session, "ready": true, "accepted": seq, "pending": seq,
            "completed": null, "need_full": false, "queued": true
        });
        let steps: [(&str, Value); 15] = [
            ("claim", status("a", 0, None, None, true)),
            ("frame", enqueue("a", 1)),
            ("claim", status("a", 1, Some(1), None, true)),
            ("claim", status("a", 1, None, Some(1), false)),
            ("claim", status("b", 1, None, None, true)),
            ("frame", enqueue("b", 2)),
            ("claim", status("b", 2, None, Some(2), false)),
            ("claim", status("b", 2, None, Some(2), false)),
            ("patch", enqueue("b", 3)),
            ("claim", status("b", 3, None, Some(2), true)),
            ("frame", enqueue("b", 4)),
            ("claim", status("b", 4, None, Some(4), false)),
            ("claim", status("b", 4, None, Some(4), false)),
            ("patch", enqueue("b", 5)),
            ("claim", status("b", 5, None, Some(5), false)),
        ];
        let simulator = std::thread::spawn(move || {
            let mut pixels = vec![0u16; WIDTH * HEIGHT];
            for (path, response) in steps {
                let mut req = server.recv_timeout(Duration::from_secs(3)).unwrap().unwrap();
                let endpoint = if path == "claim" {
                    "/api/push/claim".to_owned()
                } else {
                    format!("/api/{path}")
                };
                assert_eq!(req.url(), endpoint);
                if path != "claim" {
                    let header = |name: &str| req.headers().iter()
                        .find(|item| item.field.as_str().as_str() == name)
                        .map(|item| item.value.as_str());
                    assert_eq!(header("X-CS80-Lease"), Some("lease"));
                    assert_eq!(header("X-CS80-Session"), response["session"].as_str());
                    if path == "patch" {
                        let base = if response["accepted"] == 3 { "2" } else { "4" };
                        assert_eq!(header("X-CS80-Base"), Some(base));
                    }
                    let mut body = Vec::new();
                    req.as_reader().read_to_end(&mut body).unwrap();
                    if path == "frame" {
                        assert_eq!(body.len(), WIDTH * HEIGHT * 3);
                        for (dst, rgb) in pixels.iter_mut().zip(body.chunks_exact(3)) {
                            *dst = ((rgb[2] as u16 & 248) << 8) |
                                ((rgb[1] as u16 & 252) << 3) | (rgb[0] as u16 >> 3);
                        }
                    } else {
                        let lost_tile = response["accepted"] == 3;
                        assert_eq!(body[0], if lost_tile { 2 } else { 1 });
                        for tile in body[4..].chunks_exact(4 + TILE_W * TILE_H * 2).take(1) {
                            let x = u16::from_le_bytes([tile[0], tile[1]]) as usize;
                            let y = u16::from_le_bytes([tile[2], tile[3]]) as usize;
                            for (i, color) in tile[4..].chunks_exact(2).enumerate() {
                                pixels[(y + i / TILE_W) * WIDTH + x + i % TILE_W] =
                                    u16::from_le_bytes([color[0], color[1]]);
                            }
                        }
                    }
                }
                req.respond(tiny_http::Response::from_string(response.to_string())).unwrap();
            }
            pixels
        });

        let mut surface = skia_safe::surfaces::raster_n32_premul((WIDTH as i32, HEIGHT as i32)).unwrap();
        surface.canvas().clear(Color::RED);
        assert!(pusher.push(&mut surface));
        assert!(!pusher.push(&mut surface)); // HTTP queued; ACK still pending.
        assert!(pusher.push(&mut surface));
        let reconnected = Instant::now();
        assert!(pusher.push(&mut surface)); // Identical pixels in a new USB session.
        assert!(pusher.push(&mut surface)); // ACK of the static recovery frame.
        let reconnect_ms = reconnected.elapsed().as_millis();

        let draw = |surface: &mut Surface, tile: usize, color| {
            let mut paint = Paint::default();
            paint.set_color(color);
            surface.canvas().draw_rect(
                Rect::from_xywh((tile * TILE_W) as f32, 0.0, TILE_W as f32, TILE_H as f32),
                &paint,
            );
        };
        draw(&mut surface, 0, Color::GREEN);
        draw(&mut surface, 1, Color::BLUE);
        assert!(pusher.push(&mut surface)); // Simulated device drops the second tile.
        let rejected = Instant::now();
        draw(&mut surface, 2, Color::WHITE);
        assert!(pusher.push(&mut surface)); // Needs the latest full frame, including all three tiles.
        assert!(pusher.push(&mut surface)); // ACK of the full recovery frame.
        let reject_ms = rejected.elapsed().as_millis();
        draw(&mut surface, 3, Color::BLACK);
        assert!(pusher.push(&mut surface)); // Partial updates resume once recovery is confirmed.
        assert!(pusher.push(&mut surface));
        let mut expected = vec![0x001f; WIDTH * HEIGHT];
        for row in expected.chunks_exact_mut(WIDTH).take(TILE_H) {
            for (tile, color) in [0x07e0, 0xf800, 0xffff, 0x0000].into_iter().enumerate() {
                row[tile * TILE_W..(tile + 1) * TILE_W].fill(color);
            }
        }
        assert!(simulator.join().unwrap() == expected);
        println!("simulated recovery: static reconnect {reconnect_ms} ms, dropped tile/rejection {reject_ms} ms");
    }

}
