use std::time::Duration;

use serde_json::Value;
use skia_safe::Rect;

use crate::canvas::{Align, Baseline, Canvas2D};
use crate::data::Need;
use crate::theme::Theme;
use crate::widgets::common::card;

pub fn needs() -> Vec<Need> {
    vec![Need::new("local_uptime", Vec::new(), Duration::from_secs(5))]
}

pub fn draw(c: &mut Canvas2D, rect: Rect, cfg: &Value, data: &Value, theme: &Theme) {
    let minutes = cfg["unit"].as_str() == Some("min");
    let title = cfg["title"]
        .as_str()
        .filter(|title| !title.is_empty())
        .unwrap_or("本地运行时长");
    let unit = if minutes { "分钟" } else { "秒" };
    let inner = card(c, rect, theme, title, unit, theme.fg3, 16.0).rect;
    let value = data["seconds"]
        .as_u64()
        .filter(|seconds| *seconds <= 9_007_199_254_740_991)
        .map(|seconds| (seconds / if minutes { 60 } else { 1 }).to_string())
        .unwrap_or_else(|| "—".to_owned());
    c.set_baseline(Baseline::Middle);
    c.set_align(Align::Left);
    c.set_fill(if data["stale"] == true { theme.fg3 } else { theme.accent });
    c.fit_font(&value, inner.width(), (inner.height() * 0.72).min(70.0), 500, true);
    c.fill_text(&value, inner.left, inner.center_y());
}
