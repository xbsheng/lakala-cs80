use anyhow::{Context, Result};
use serde::Deserialize;
use skia_safe::{ColorType, Surface};

pub const WIDTH: usize = 800;
pub const HEIGHT: usize = 1280;
const TILE_W: usize = 32;
const TILE_H: usize = 16;

pub struct Push {
    host: String,
    agent: ureq::Agent,
    prev: Option<Vec<u16>>,
    prev_seq: Option<u64>,
    session: String,
    /// 连续失败次数 / 下次重试时间：没接屏时别每帧都转 3 MB 整帧 + 刷日志。
    fail_streak: u32,
    retry_at: Option<std::time::Instant>,
    // 复用缓冲：每帧 4 MB 像素 + 2 MB BGR565 若重复分配，macOS malloc 不归还导致 RSS 翻倍。
    scratch: Vec<u16>,
    rgba: Vec<u8>,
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
}

impl Push {
    pub fn new(host: impl Into<String>) -> Self {
        let agent = ureq::AgentBuilder::new()
            .timeout(std::time::Duration::from_secs(3))
            .build();
        Self {
            host: host.into().trim_end_matches('/').to_string(),
            agent,
            prev: None,
            prev_seq: None,
            session: String::new(),
            fail_streak: 0,
            retry_at: None,
            scratch: Vec::new(),
            rgba: Vec::new(),
        }
    }

    /// 退避中 = 这一帧无论渲染得多漂亮也发不出去（没接屏 / 设备掉线）。
    pub fn backing_off(&self) -> bool {
        self.retry_at.map(|at| std::time::Instant::now() < at).unwrap_or(false)
    }

    pub fn reset(&mut self) {
        self.prev = None;
        self.prev_seq = None;
        self.fail_streak = 0;
        self.retry_at = None;
    }

    fn status(&self) -> Result<FrameStatus> {
        Ok(self.agent.get(&format!("{}/api/push/status", self.host)).call()?.into_json()?)
    }

    /// The host assigns a sequence on enqueue. It can serve as a delta base
    /// only once the sidecar confirms the same sequence.
    pub fn push(&mut self, surface: &mut Surface) -> bool {
        if self.backing_off() {
            return false;
        }
        let status = match self.status() {
            Ok(status) => status,
            Err(e) => {
                self.fail(e, "status");
                return false;
            }
        };
        if !status.ready {
            self.note_fail("push: 设备离线".into());
            return false;
        }
        self.ok_reset();
        if status.pending.is_some() {
            return false;
        }
        if self.session != status.session || status.need_full || status.completed != self.prev_seq {
            self.prev = None;
            self.prev_seq = None;
        }
        self.session = status.session;

        let mut curr = std::mem::take(&mut self.scratch);
        curr.resize(WIDTH * HEIGHT, 0);
        self.fill_bgr565(surface, &mut curr);
        let dirty = self.prev.as_ref().map(|prev| diff(prev, &curr));
        match dirty {
            Some(ref dirty) if dirty.is_empty() => {
                self.scratch = curr;
                return true;
            }
            Some(dirty) if dirty.len() <= 120 => self.patch(dirty, curr),
            _ => {
                let rgb = self.rgb888(surface);
                self.submit("/api/frame", &rgb, curr)
            }
        }
    }

    fn patch(&mut self, dirty: Vec<(usize, usize)>, curr: Vec<u16>) -> bool {
        let mut body = Vec::with_capacity(4 + dirty.len() * (4 + TILE_W * TILE_H * 2));
        body.extend_from_slice(&(dirty.len() as u32).to_le_bytes());
        for (tx, ty) in dirty {
            body.extend_from_slice(&((tx * TILE_W) as u16).to_le_bytes());
            body.extend_from_slice(&((ty * TILE_H) as u16).to_le_bytes());
            for row in 0..TILE_H {
                let y = ty * TILE_H + row;
                let base = y * WIDTH + tx * TILE_W;
                for px in &curr[base..base + TILE_W] {
                    body.extend_from_slice(&px.to_le_bytes());
                }
            }
        }
        self.submit("/api/patch", &body, curr)
    }

    fn submit(&mut self, path: &str, body: &[u8], curr: Vec<u16>) -> bool {
        match self.post(path, body) {
            Ok(Some(seq)) => {
                self.prev_seq = Some(seq);
                self.scratch = self.prev.replace(curr).unwrap_or_default();
                true
            }
            Ok(None) => {
                self.scratch = curr;
                false
            }
            Err(e) => {
                self.scratch = curr;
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
            .set("X-CS80-Session", &self.session);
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

    fn fill_rgba(&mut self, surface: &mut Surface) -> (bool, usize) {
        let image = surface.image_snapshot();
        let pixmap = image.peek_pixels().expect("pixmap");
        let info = pixmap.info();
        let bytes = pixmap.bytes().expect("pixels");
        self.rgba.clear();
        self.rgba.extend_from_slice(bytes);
        let bgra = matches!(info.color_type(), ColorType::BGRA8888);
        (bgra, info.width() as usize)
    }

    fn fill_bgr565(&mut self, surface: &mut Surface, out: &mut [u16]) {
        let (bgra, _width) = self.fill_rgba(surface);
        let bytes = &self.rgba;
        for (i, px) in out.iter_mut().enumerate() {
            let p = i * 4;
            let (r, g, b) = if bgra {
                (bytes[p + 2], bytes[p + 1], bytes[p])
            } else {
                (bytes[p], bytes[p + 1], bytes[p + 2])
            };
            *px = (((b as u16) & 0xf8) << 8) | (((g as u16) & 0xfc) << 3) | ((r as u16) >> 3);
        }
    }

    fn rgb888(&mut self, surface: &mut Surface) -> Vec<u8> {
        let (bgra, _) = self.fill_rgba(surface);
        let bytes = &self.rgba;
        let mut out = vec![0u8; WIDTH * HEIGHT * 3];
        for i in 0..WIDTH * HEIGHT {
            let p = i * 4;
            let q = i * 3;
            if bgra {
                out[q] = bytes[p + 2];
                out[q + 1] = bytes[p + 1];
                out[q + 2] = bytes[p];
            } else {
                out[q] = bytes[p];
                out[q + 1] = bytes[p + 1];
                out[q + 2] = bytes[p + 2];
            }
        }
        out
    }
}

fn diff(prev: &[u16], curr: &[u16]) -> Vec<(usize, usize)> {
    let mut dirty = Vec::new();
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
    dirty
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn diff_detects_changed_tile_only() {
        let prev = vec![0u16; WIDTH * HEIGHT];
        let mut curr = prev.clone();
        curr[0] = 1; // 左上角第一个 tile
        assert_eq!(diff(&prev, &curr), vec![(0, 0)]);
        assert!(diff(&prev, &prev).is_empty());
        curr[5 * TILE_H * WIDTH + 5 * TILE_W] = 1;
        assert_eq!(diff(&prev, &curr), vec![(0, 0), (5, 5)]);
    }
}
