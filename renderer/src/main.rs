mod assets;
mod canvas;
mod clock;
mod data;
mod layout;
mod lunar;
mod notify;
mod pages;
mod perf;
mod preview;
mod push;
mod theme;
mod widgets;

use std::env;
use std::fs;
use std::path::PathBuf;
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use anyhow::{bail, Context, Result};
use serde_json::Value;
use skia_safe::{surfaces, Surface};

use crate::assets::Assets;
use crate::canvas::{Canvas2D, Fonts};
use crate::data::DataStore;
use crate::layout::{Layout, Page as LayoutPage};
use crate::push::Push;
use crate::theme::Theme;

fn main() -> Result<()> {
    perf::init();
    let mut host = "http://127.0.0.1:8787".to_string();
    let mut layout_path: Option<PathBuf> = None;
    let mut out = "/tmp/cs80-renderer.png".to_string();
    let mut push_enabled = false;
    let mut once = false;
    let mut wait_data = false;
    let mut at = None;
    let mut font_file = None;
    let mut preview_port = 8788u16;
    let mut preview_bind = "0.0.0.0".to_string();
    let mut fps = 5.0f32;
    let mut notify_sound: Option<String> = Some(format!(
        "{}/../docs/assets/audio/计时器结束提示音.mp3",
        env!("CARGO_MANIFEST_DIR")
    ));
    let mut notify_volume = 20u8;

    let args: Vec<String> = env::args().skip(1).collect();
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--host" if i + 1 < args.len() => { host = args[i + 1].clone(); i += 2; }
            "--layout" if i + 1 < args.len() => { layout_path = Some(PathBuf::from(&args[i + 1])); i += 2; }
            "--out" if i + 1 < args.len() => { out = args[i + 1].clone(); i += 2; }
            "--preview-port" if i + 1 < args.len() => { preview_port = args[i + 1].parse().unwrap_or(8788); i += 2; }
            "--preview-bind" if i + 1 < args.len() => { preview_bind = args[i + 1].clone(); i += 2; }
            "--fps" if i + 1 < args.len() => { fps = args[i + 1].parse::<f32>().unwrap_or(1.0).max(0.2); i += 2; }
            "--notify-sound" if i + 1 < args.len() => {
                let v = args[i + 1].clone();
                notify_sound = if v == "off" || v.is_empty() { None } else { Some(v) };
                i += 2;
            }
            "--notify-volume" if i + 1 < args.len() => {
                notify_volume = args[i + 1].parse::<u8>().unwrap_or(20).min(100);
                i += 2;
            }
            "--push" => { push_enabled = true; i += 1; }
            "--once" => { once = true; i += 1; }
            "--wait-data" => { wait_data = true; i += 1; }
            "--at" => {
                let value = args.get(i + 1).context("--at requires an RFC 3339 timestamp")?;
                at = Some(chrono::DateTime::parse_from_rfc3339(value)?);
                i += 2;
            }
            "--font-file" => {
                let path = args.get(i + 1).context("--font-file requires a font path")?;
                font_file = Some(PathBuf::from(path));
                i += 2;
            }
            other => { eprintln!("unknown arg: {other}"); i += 1; }
        }
    }
    if (!once || push_enabled) && (wait_data || at.is_some() || font_file.is_some()) {
        bail!("--wait-data, --at and --font-file require --once without --push");
    }
    if let Some(at) = at {
        clock::freeze(at.to_utc());
    }

    let data = DataStore::new(&host);
    let watch_layout = layout_path.is_none();
    let (mut layout, mut last_layout) = load_layout(&data, layout_path.as_ref())?;
    let fonts = match font_file {
        Some(path) => Fonts::from_file(&path)?,
        None => Fonts::new(),
    };
    let mut theme = Theme::from_config(&layout.theme);
    let mut assets = Assets::new();
    // 顶部消息弹窗；CS80_NOTIFY_DEMO=1 启动就来一条，方便看动效。
    let mut notifier = notify::Notifier::new(&host, notify_sound.and_then(|p| {
        if std::path::Path::new(&p).exists() {
            Some((
                fs::canonicalize(&p).map(|c| c.display().to_string()).unwrap_or(p),
                notify_volume,
            ))
        } else {
            eprintln!("notify sound: 文件不存在 -> {p}（用 --notify-sound off 关掉）");
            None
        }
    }));
    if env::var_os("CS80_NOTIFY_DEMO").is_some() {
        notifier.push_demo();
    }

    let mut surface = make_surface();
    if once {
        let page = layout.active_page();
        let values = if wait_data {
            wait_for_page_data(page, &data)?
        } else {
            page_values(page, |need| data.get(need))
        };
        render_page(
            &mut surface, page, &values, &fonts, &theme, &mut assets,
        );
        if !push_enabled && notifier.visible() {
            let mut canvas = Canvas2D::new(surface.canvas(), &fonts);
            notifier.draw_held(&mut canvas, &theme, &mut assets);
        }
        let png = preview::encode_png(surface.image_snapshot());
        fs::write(&out, &png)?;
        println!("wrote {out} ({} bytes)", png.len());
        if push_enabled {
            let mut p = Push::new(&host);
            let ok = p.push_once(&mut surface);
            println!("push confirmed: {ok}");
        }
        return Ok(());
    }

    let preview = if preview_port > 0 {
        let addr = format!("{preview_bind}:{preview_port}");
        let state = preview::start(&addr, push_enabled, &layout)?;
        println!("preview: http://{addr}/preview.png");
        Some(state)
    } else {
        None
    };

    let encoder = preview.as_ref().cloned().map(preview::Encoder::new);
    let mut pusher = push_enabled.then(|| push::Worker::new(&host));
    if push_enabled {
        println!("push: enabled -> {host}");
    }
    println!(
        "renderer: layout={} fps={fps} push={push_enabled}",
        layout.active_page().map(|p| p.id.as_str()).unwrap_or("-")
    );

    // Host layout and screensaver state already arrive via a background poll.
    // Check its snapshot and refresh widget inputs without painting static pages.
    const CONTROL_POLL: Duration = Duration::from_millis(200);
    let frame_time = Duration::from_secs_f32(1.0 / fps.max(0.2));
    let mut next_control = Instant::now();
    let mut next_clock = next_control;
    let mut next_cache_sample = perf::start();
    let mut last_frame = None;
    let mut values = Vec::new();
    let mut layout_generation = 0;
    let mut saver_playing = false;
    let mut dirty = true;
    let mut active_preview_dirty = true;
    let mut preview_surface = None;

    loop {
        let started = Instant::now();
        let poll_control = started >= next_control;
        if poll_control {
            next_control = started + CONTROL_POLL;
            if next_cache_sample.is_some_and(|at| started >= at) {
                next_cache_sample = Some(started + Duration::from_secs(1));
                data.report_cache();
                if let Some(state) = &preview {
                    state.lock().unwrap().report_cache();
                }
            }
            if watch_layout {
                if let Some(value) = data.layout_snapshot().filter(|value| value != &last_layout) {
                    match serde_json::from_value::<Layout>(value.clone()) {
                        Ok(next) => {
                            if next.theme != layout.theme {
                                theme = Theme::from_config(&next.theme);
                            }
                            layout = next;
                            layout_generation += 1;
                            dirty = true;
                            if let Some(state) = &preview {
                                state.lock().unwrap().set_layout(&layout);
                            }
                        }
                        Err(e) => eprintln!("layout parse: {e}"),
                    }
                    last_layout = value;
                }
            }

            let playing = data.screensaver_playing();
            dirty |= playing != saver_playing;
            saver_playing = playing;
        }
        let data_updated = data.take_update();
        if poll_control || data_updated {
            if !saver_playing {
                let visible = notifier.visible();
                notifier.poll(&data.get(&notify::need()));
                dirty |= visible != notifier.visible();
            }
            let latest = page_values(layout.active_page(), |need| data.get(need));
            if latest != values {
                values = latest;
                dirty = true;
            }
        }

        let active = layout.active_page();
        let overlay = notifier.visible() && !saver_playing;
        let preview_live = preview.as_ref()
            .is_some_and(|state| state.lock().unwrap().active_live(started));
        let device_live = pusher.as_ref().is_some_and(push::Worker::available);
        let refresh = if overlay {
            Some(Refresh::Animation)
        } else if preview_live || device_live {
            page_refresh(active, &values)
        } else {
            None
        };
        let deadline = |last_frame: Option<Instant>, next_clock| match refresh {
            Some(Refresh::Animation) => last_frame.map(|at| at + frame_time),
            Some(Refresh::Second) => Some(next_clock),
            None => None,
        };
        let mut next_frame = deadline(last_frame, next_clock);
        let draw = dirty || next_frame.is_some_and(|at| started >= at);
        if draw {
            if refresh == Some(Refresh::Second) {
                let epoch = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default();
                next_clock = Instant::now() + Duration::from_nanos(1_000_000_000 - epoch.subsec_nanos() as u64);
            }
            render_page(&mut surface, active, &values, &fonts, &theme, &mut assets);
            if overlay {
                let mut canvas = Canvas2D::new(surface.canvas(), &fonts);
                notifier.draw(&mut canvas, &theme, &mut assets);
            }
            if let Some(worker) = &mut pusher {
                worker.publish(&mut surface, layout_generation);
            }
            dirty = false;
            active_preview_dirty = true;
            last_frame = Some(started);
            next_frame = deadline(last_frame, next_clock);
        }

        let preview_work = preview.as_ref().zip(encoder.as_ref()).filter(|(_, encoder)| encoder.idle());
        if let Some((state, encoder)) = preview_work {
            let refresh = if overlay {
                Duration::from_millis(100)
            } else {
                Duration::from_secs(1)
            };
            let (generation, active_due, requested) = {
                let mut state = state.lock().unwrap();
                (
                    state.generation(),
                    state.active_due(started, refresh, active_preview_dirty),
                    state.next_page(started),
                )
            };
            let active_image = active_due.then(|| surface.image_snapshot());
            let page_image = requested.and_then(|id| {
                let page = layout.pages.iter().find(|page| page.id == id)?;
                let values = page_values(Some(page), |need| data.get(need));
                let pv = preview_surface.get_or_insert_with(make_surface);
                render_page(pv, Some(page), &values, &fonts, &theme, &mut assets);
                Some((id, pv.image_snapshot()))
            });
            if active_image.is_some() || page_image.is_some() {
                encoder.submit(preview::EncodeBatch {
                    generation,
                    active: active_image,
                    page: page_image,
                });
                active_preview_dirty &= !active_due;
            }
        }
        if draw {
            perf::elapsed("frame", Some(started));
        }
        let wake = next_frame.map_or(next_control, |at| at.min(next_control));
        thread::park_timeout(wake.saturating_duration_since(Instant::now()));
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Refresh {
    Animation,
    Second,
}

fn page_refresh(page: Option<&LayoutPage>, values: &[Value]) -> Option<Refresh> {
    let page = page?;
    let has_widget = |kinds: &[&str]| page.widgets.iter().any(|w| kinds.contains(&w.kind.as_str()));
    let agent_pulse = page.widgets.iter().zip(values).any(|(widget, value)| {
        widget.kind == "agent" && value["items"].as_array().is_some_and(|items| {
            items.iter().any(|item| item["display"]["blink"].as_bool() == Some(true))
        })
    });
    if has_widget(&["runcat", "runcat_bar"]) || agent_pulse {
        Some(Refresh::Animation)
    } else if has_widget(&["clock", "clock_dial", "timer", "news", "stock"])
        || pages::rust_page(page).is_some()
    {
        Some(Refresh::Second)
    } else {
        None
    }
}

fn load_layout(store: &DataStore, path: Option<&PathBuf>) -> Result<(Layout, Value)> {
    let value = if let Some(path) = path {
        serde_json::from_str::<Value>(&fs::read_to_string(path)?)?
    } else {
        match store.layout() {
            Ok(v) => v,
            Err(e) => {
                eprintln!("layout from host failed ({e}); fallback to ~/.cs80_panel/layout.json");
                let home = env::var("HOME").unwrap_or_else(|_| "/root".into());
                serde_json::from_str::<Value>(&fs::read_to_string(format!("{home}/.cs80_panel/layout.json"))?)?
            }
        }
    };
    Ok((serde_json::from_value(value.clone())?, value))
}

fn make_surface() -> Surface {
    perf::buffer(push::WIDTH * push::HEIGHT * 4);
    surfaces::raster_n32_premul((push::WIDTH as i32, push::HEIGHT as i32)).expect("surface")
}

fn page_values(page: Option<&LayoutPage>, mut get: impl FnMut(&data::Need) -> Value) -> Vec<Value> {
    let mut last_value = |needs: Vec<data::Need>| {
        needs.iter().map(&mut get).last().unwrap_or(Value::Null)
    };

    match page {
        Some(page) if page.kind == "grid" => page.widgets.iter()
            .map(|widget| last_value(widgets::needs(widget)))
            .collect(),
        Some(page) => vec![last_value(pages::needs(page))],
        None => Vec::new(),
    }
}

fn wait_for_page_data(page: Option<&LayoutPage>, data: &DataStore) -> Result<Vec<Value>> {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        let mut pending = std::collections::BTreeSet::new();
        let values = page_values(page, |need| {
            let value = data.get(need);
            if value["loading"] == true {
                pending.insert(need.kind.clone());
            }
            value
        });
        if pending.is_empty() {
            return Ok(values);
        }
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            bail!("timed out waiting for page data: {pending:?}");
        }
        thread::park_timeout(remaining);
    }
}

fn render_page(
    surface: &mut Surface,
    page: Option<&LayoutPage>,
    values: &[Value],
    fonts: &Fonts,
    theme: &Theme,
    assets: &mut Assets,
) {
    let started = perf::start();
    let previous_pixels = started.and_then(|_| surface.peek_pixels().map(|pixels| pixels.addr()));
    {
        let canvas = surface.canvas();
        canvas.clear(theme.bg);
        let mut c = Canvas2D::new(canvas, fonts);
        if let Some(page) = page {
            if page.kind == "grid" {
                for (widget, value) in page.widgets.iter().zip(values) {
                    widgets::draw(widget, &mut c, value, theme, assets);
                }
            } else {
                pages::draw(page, &mut c, &values[0], 800.0, 1280.0, theme);
            }
        }
    }
    if let Some(previous_pixels) = previous_pixels {
        if surface.peek_pixels().is_some_and(|pixels| pixels.addr() != previous_pixels) {
            perf::buffer(push::WIDTH * push::HEIGHT * 4);
        }
    }
    perf::elapsed("render", started);
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn refresh_tracks_clock_ticks_and_agent_animation_without_redrawing_static_pages() {
        let page = |kind| serde_json::from_value::<LayoutPage>(json!({
            "id": "fixture", "type": "grid", "widgets": [
                {"id": "content", "type": kind, "cell": [0, 0, 1, 1]},
            ],
        })).unwrap();
        assert_eq!(page_refresh(Some(&page("note")), &[]), None);
        assert_eq!(
            page_refresh(Some(&page("clock")), &[]),
            Some(Refresh::Second),
        );
        let agent = page("agent");
        assert_eq!(page_refresh(Some(&agent), &[json!({"items": []})]), None);
        let running = [json!({"items": [{"display": {"blink": true}}]})];
        assert_eq!(page_refresh(Some(&agent), &running), Some(Refresh::Animation));
    }
}
