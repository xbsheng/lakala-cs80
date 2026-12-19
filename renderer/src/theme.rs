use std::sync::OnceLock;

use serde_json::Value;
use skia_safe::Color;

#[derive(Clone, Copy)]
pub struct Theme {
    pub bg: Color,
    pub card: Color,
    pub card_hi: Color,
    pub fg: Color,
    pub fg2: Color,
    pub fg3: Color,
    pub fg4: Color,
    pub accent: Color,
    pub up: Color,
    pub down: Color,
}

impl Default for Theme {
    fn default() -> Self {
        Self::from_config(&Value::Null)
    }
}

impl Theme {
    pub fn from_config(config: &Value) -> Self {
        static PRESETS: OnceLock<Value> = OnceLock::new();
        let defaults = &PRESETS.get_or_init(|| {
            serde_json::from_str(include_str!("../../panel/web/themes.json"))
                .expect("invalid bundled theme presets")
        })["default"];
        let color = |key: &str| {
            parse_color(&config[key])
                .or_else(|| parse_color(&defaults[key]))
                .unwrap_or_else(|| panic!("missing default theme color {key}"))
        };
        Self {
            bg: color("bg"),
            card: color("card"),
            card_hi: color("cardHi"),
            fg: color("fg"),
            fg2: color("fg2"),
            fg3: color("fg3"),
            fg4: color("fg4"),
            accent: color("accent"),
            up: color("up"),
            down: color("down"),
        }
    }
}

fn parse_color(value: &Value) -> Option<Color> {
    let hex = value.as_str()?.strip_prefix('#')?;
    if hex.len() != 6 || !hex.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return None;
    }
    let rgb = u32::from_str_radix(hex, 16).ok()?;
    Some(Color::from_rgb((rgb >> 16) as u8, (rgb >> 8) as u8, rgb as u8))
}

pub const CARD_BORDER: Color = Color::from_argb(0x0f, 0xff, 0xff, 0xff);

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn partial_layout_theme_accepts_only_six_digit_rgb() {
        let theme = Theme::from_config(&json!({
            "bg": "#ABCdef", "card": "#+ab123", "cardHi": "#223344",
            "accent": "#é1234", "fg": "#010203\n", "up": 123,
        }));
        let default = Theme::default();
        assert_eq!(theme.bg, Color::from_rgb(0xab, 0xcd, 0xef));
        assert_eq!(theme.card, default.card);
        assert_eq!(theme.card_hi, Color::from_rgb(0x22, 0x33, 0x44));
        assert_eq!(theme.accent, default.accent);
        assert_eq!(theme.fg, default.fg);
        assert_eq!(theme.up, default.up);
        assert_eq!(Theme::from_config(&json!(["#abcdef"])).bg, default.bg);
    }
}
