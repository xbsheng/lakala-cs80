pub mod stock;

use serde_json::Value;
use skia_safe::Rect;

use crate::canvas::Canvas2D;
use crate::data::Need;
use crate::layout::Page as LayoutPage;
use crate::theme::Theme;

pub fn rust_page(page: &LayoutPage) -> Option<&'static dyn RustPage> {
    match page.kind.as_str() {
        "rust" if page.page.as_deref() == Some("stock") => Some(&stock::STOCK),
        "custom" => {
            let module = page.module.as_deref().filter(|module| !module.is_empty());
            match module {
                None | Some("pages/stock.js" | "./pages/stock.js" | "/pages/stock.js") => {
                    Some(&stock::STOCK)
                }
                _ => None,
            }
        }
        _ => None,
    }
}

pub trait RustPage {
    fn needs(&self, cfg: &Value) -> Vec<Need>;
    fn draw(&self, c: &mut Canvas2D, size: (f32, f32), data: &Value, cfg: &Value, t: &Theme);
}

pub fn needs(page: &LayoutPage) -> Vec<Need> {
    rust_page(page).map(|p| p.needs(&page.config)).unwrap_or_default()
}

pub fn draw(page: &LayoutPage, c: &mut Canvas2D, data: &Value, w: f32, h: f32, t: &Theme) {
    match rust_page(page) {
        Some(p) => p.draw(c, (w, h), data, &page.config, t),
        None => {
            c.set_fill(t.bg);
            c.fill_rect(Rect::from_xywh(0.0, 0.0, w, h));
            c.set_fill(t.fg4);
            c.set_font(24.0, 400, false);
            c.set_align(crate::canvas::Align::Center);
            c.set_baseline(crate::canvas::Baseline::Middle);
            let message = match page.kind.as_str() {
                "custom" => "Custom module is unavailable in the Rust renderer",
                "rust" => "Rust page is unavailable in this renderer",
                _ => "Unsupported page type",
            };
            c.fill_text(message, w / 2.0, h / 2.0);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn resolves_module_pages_by_their_schema() {
        let known = [
            json!({"id": "stocks", "type": "rust", "page": "stock"}),
            json!({"id": "legacy", "type": "custom", "module": "pages/stock.js"}),
            json!({"id": "legacy", "type": "custom", "module": "./pages/stock.js"}),
            json!({"id": "legacy", "type": "custom"}),
        ];
        for value in known {
            let page: LayoutPage = serde_json::from_value(value).unwrap();
            assert!(rust_page(&page).is_some(), "{page:?}");
        }

        let unsupported = [
            json!({"id": "stockpage", "type": "rust", "page": "future", "module": "pages/stock.js"}),
            json!({"id": "stockpage", "type": "rust"}),
            json!({"id": "stockpage", "type": "custom", "module": "pages/other-stock.js", "page": "stock"}),
            json!({"id": "stockpage", "type": "grid", "page": "stock"}),
        ];
        for value in unsupported {
            let page: LayoutPage = serde_json::from_value(value).unwrap();
            assert!(rust_page(&page).is_none(), "{page:?}");
            assert!(needs(&page).is_empty());
        }
    }
}
