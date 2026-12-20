use std::time::Duration;

use serde_json::Value;
use skia_safe::{Color, Rect};

use crate::canvas::{Align, Baseline, Canvas2D};
use crate::data::Need;
use crate::theme::Theme;
use crate::widgets::common::{card, fresh_stamp_ago, news_label, news_sources, now_ms};

pub fn needs(cfg: &Value) -> Vec<Need> {
    let sources = news_sources(cfg).join(",");
    vec![Need::new("news", vec![("sources".into(), sources)], Duration::from_secs(180))]
}

fn rotate_seconds(cfg: &Value) -> f64 {
    cfg.get("rotate")
        .and_then(|value| value.as_f64().or_else(|| value.as_str()?.trim().parse().ok()))
        .filter(|seconds| seconds.is_finite() && *seconds != 0.0)
        .unwrap_or(60.0)
        .max(5.0)
}

fn active_tab(cfg: &Value, time_ms: i64, count: usize) -> usize {
    (time_ms as f64 / 1000.0 / rotate_seconds(cfg)).floor().rem_euclid(count as f64) as usize
}

pub fn draw(c: &mut Canvas2D, r: Rect, cfg: &Value, d: &Value, t: &Theme) {
    draw_at(c, r, cfg, d, t, now_ms());
}

fn draw_at(c: &mut Canvas2D, r: Rect, cfg: &Value, d: &Value, t: &Theme, time_ms: i64) {
    let pad = (r.width() * 0.028).max(10.0);
    let inner = card(c, r, t, "", "", t.fg4, pad);
    let ids = news_sources(cfg);
    if ids.is_empty() {
        c.set_fill(t.fg4);
        c.set_font((inner.rect.height() * 0.09).clamp(13.0, 20.0), 400, false);
        c.set_align(Align::Left);
        c.set_baseline(Baseline::Top);
        c.fill_text("未选择数据源", inner.rect.left, inner.rect.top + inner.rect.height() * 0.44);
        return;
    }
    let mut tab_font = (inner.rect.height() * 0.1).min(inner.rect.width() * 0.034).clamp(13.0, 24.0);
    let labels: Vec<String> = ids.iter().map(|id| news_label(cfg, id)).collect();
    let strip_w = |c: &mut Canvas2D, f: f32| -> f32 {
        c.set_font(f, 500, false);
        labels.iter().map(|s| c.measure_text(s) + f * 1.5).sum()
    };
    while strip_w(c, tab_font) > inner.rect.width() && tab_font > 11.0 {
        tab_font *= 0.94;
    }
    let tab_h = tab_font * 1.9;
    let active = active_tab(cfg, time_ms, ids.len());
    let stamp = fresh_stamp_ago(d).map(|(text, color)| {
        c.set_font(tab_font * 0.78, 500, false);
        (c.ellipsis(&text, inner.rect.width() * 0.42), color)
    }).filter(|(text, _)| !text.is_empty());
    let tab_w = inner.rect.width() - stamp.as_ref().map_or(0.0, |(text, _)| {
        c.measure_text(text) + tab_font * 0.6
    });
    c.set_baseline(Baseline::Middle);
    c.set_font(tab_font, 500, false);
    let gap = tab_font * 0.3;
    let tabs: Vec<f32> = labels.iter().map(|s| (c.measure_text(s) + tab_font * 1.2).min(tab_w)).collect();
    let total: f32 = tabs.iter().sum::<f32>() + gap * (tabs.len() as f32 - 1.0);
    let (a, b) = if total > tab_w {
        let mut a = active;
        let mut b = active;
        let mut used = tabs[active];
        let mut l = active as isize - 1;
        let mut r = active + 1;
        loop {
            if r < tabs.len() && used + tabs[r] + gap <= tab_w {
                used += tabs[r] + gap;
                b = r;
                r += 1;
            } else if l >= 0 && used + tabs[l as usize] + gap <= tab_w {
                used += tabs[l as usize] + gap;
                a = l as usize;
                l -= 1;
            } else {
                break;
            }
        }
        (a, b)
    } else {
        (0, tabs.len() - 1)
    };
    let mut tx = inner.rect.left;
    for i in a..=b {
        let w = tabs[i];
        if i == active {
            c.set_fill(Color::from_argb(0x1a, 0xff, 0xff, 0xff));
            c.fill_rrect(Rect::from_xywh(tx, inner.rect.top, w, tab_h), tab_h * 0.28);
            c.set_fill(t.fg);
        } else {
            c.set_fill(t.fg3);
        }
        c.set_align(Align::Center);
        let label = c.ellipsis(&labels[i], w - tab_font * 1.2);
        c.fill_text(&label, tx + w / 2.0, inner.rect.top + tab_h / 2.0);
        tx += w + gap;
    }

    if let Some((text, color)) = stamp {
        c.set_font(tab_font * 0.78, 500, false);
        c.set_align(Align::Right);
        c.set_fill(if color == Color::TRANSPARENT { t.fg4 } else { color });
        c.fill_text(&text, inner.rect.right, inner.rect.top + tab_h / 2.0);
    }

    let list_y = inner.rect.top + tab_h + tab_font * 0.5;
    let list_h = inner.rect.bottom - list_y;
    let items = d.get(ids[active]).and_then(Value::as_array);
    let Some(items) = items else {
        c.set_fill(t.fg4);
        c.set_font((inner.rect.height() * 0.08).clamp(13.0, 20.0), 400, false);
        c.set_align(Align::Left);
        c.set_baseline(Baseline::Middle);
        c.fill_text("加载中…", inner.rect.left, list_y + list_h.min(24.0) / 2.0);
        return;
    };
    if items.is_empty() {
        c.set_fill(t.fg4);
        c.set_font((inner.rect.height() * 0.08).clamp(13.0, 20.0), 400, false);
        c.set_align(Align::Left);
        c.set_baseline(Baseline::Middle);
        c.fill_text("暂无数据", inner.rect.left, list_y + list_h.min(24.0) / 2.0);
        return;
    }
    let row_font = (inner.rect.width() * 0.028).clamp(13.0, 24.0);
    let rows = ((list_h / (row_font * 1.9)).floor() as usize).max(1);
    let row_h = (list_h / rows as f32).min(row_font * 2.4);
    let rank_w = row_font * 1.6;
    c.set_font(row_font * 0.88, 400, true);
    let hot_w = items.iter().take(rows)
        .filter_map(|it| it.get("hot").and_then(Value::as_i64))
        .map(|v| c.measure_text(&v.to_string()))
        .fold(0.0, f32::max)
        .min(inner.rect.width() * 0.45);
    let title_w = inner.rect.width() - rank_w - hot_w - row_font * if hot_w > 0.0 { 1.4 } else { 0.0 };
    for (i, it) in items.iter().take(rows).enumerate() {
        let cy = list_y + i as f32 * row_h + row_h / 2.0;
        c.set_baseline(Baseline::Middle);
        c.set_font(row_font * 0.88, 600, true);
        c.set_fill(t.fg4);
        c.set_align(Align::Left);
        c.fill_text(&(i + 1).to_string(), inner.rect.left, cy);
        c.set_font(row_font, 400, false);
        c.set_fill(t.fg2);
        let title = it.get("title").and_then(Value::as_str).unwrap_or("");
        let title = c.ellipsis(title, title_w);
        c.fill_text(&title, inner.rect.left + rank_w, cy);
        if let Some(hot) = it.get("hot").and_then(Value::as_i64) {
            if hot_w > 0.0 {
                c.set_font(row_font * 0.88, 400, true);
                c.set_fill(t.fg4);
                c.set_align(Align::Right);
                let hot = c.ellipsis(&hot.to_string(), hot_w);
                c.fill_text(&hot, inner.rect.right, cy);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::canvas::Fonts;
    use serde_json::json;
    use skia_safe::surfaces;

    #[test]
    fn old_string_and_numeric_intervals_rotate_at_the_same_boundary() {
        let fonts = Fonts::new();
        let theme = Theme::default();
        let title = "很长的中文资讯标题".repeat(20);
        let data = json!({
            "fetchedAt": 1000, "stale": true,
            "baidu": [{"title": title, "hot": 9876543210_i64}],
            "weibo": [{"title": "新的来源", "hot": 12}],
        });
        let pixels = |rotate, now| {
            let mut surface = surfaces::raster_n32_premul((160, 160)).unwrap();
            let cfg = json!({"sources": ["baidu", "weibo"], "rotate": rotate,
                "labels": {"baidu": title}});
            let mut canvas = Canvas2D::new(surface.canvas(), &fonts);
            draw_at(&mut canvas, Rect::from_wh(160.0, 160.0), &cfg, &data, &theme, now);
            surface.peek_pixels().unwrap().bytes().unwrap().to_vec()
        };
        assert_eq!(active_tab(&json!({"rotate": "12"}), 11_999, 2), 0);
        assert_eq!(active_tab(&json!({"rotate": 12}), 12_000, 2), 1);
        assert_eq!(pixels(json!("12"), 11_999), pixels(json!(12), 11_999));
        assert_eq!(pixels(json!("12"), 12_000), pixels(json!(12), 12_000));
        assert_ne!(pixels(json!(12), 11_999), pixels(json!(12), 12_000));
    }

    #[test]
    fn narrow_news_widget_leaves_adjacent_pixels_and_canvas_state_intact() {
        let fonts = Fonts::new();
        let theme = Theme::default();
        let mut assets = crate::assets::Assets::new();
        let mut surface = surfaces::raster_n32_premul((320, 160)).unwrap();
        let mut canvas = Canvas2D::new(surface.canvas(), &fonts);
        let neighbor = Rect::from_xywh(160.0, 0.0, 160.0, 160.0);
        canvas.set_fill(Color::BLUE);
        canvas.fill_rect(neighbor);
        canvas.set_fill(Color::RED);
        let title = "很长的中文资讯标题".repeat(32);
        let widget = serde_json::from_value(json!({
            "id": "news", "type": "news", "cell": [0, 0, 1, 1],
            "config": {"sources": ["baidu"], "labels": {"baidu": title}}
        })).unwrap();
        crate::widgets::draw(&widget, &mut canvas, &json!({
            "baidu": [{"title": title, "hot": 12345678901234_i64}],
            "fetchedAt": 1000, "stale": true,
        }), &theme, &mut assets);
        canvas.fill_rect(Rect::from_xywh(160.0, 0.0, 1.0, 1.0));
        let pixels = surface.peek_pixels().unwrap();
        assert_eq!(pixels.get_color((160, 0)), Color::RED);
        let mut status_pixels = 0;
        for y in 0..160 {
            for x in 160..320 {
                if (x, y) != (160, 0) {
                    assert_eq!(pixels.get_color((x, y)), Color::BLUE, "邻格像素 ({x}, {y})");
                }
            }
            for x in 90..160 {
                let color = pixels.get_color((x, y));
                if color.r() > 110 && color.r() > color.b().saturating_add(45) {
                    status_pixels += 1;
                }
            }
        }
        assert!(status_pixels > 0);
    }
}
