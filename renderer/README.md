# Rust + Skia 设备渲染器（实验分支）

> 状态：P0–P5 完成。Linux 设备端已切换到 `cs80-renderer`；`cs80-kiosk` 保留为回退。
> 分支：`feat/rust-skia-renderer`

## 本地启动与预览

在 macOS 或 Linux 的仓库根目录运行。启动后打开 `http://127.0.0.1:8787/`。

| 模式 | 命令 | 依赖和就绪条件 |
|---|---|---|
| 仅编辑 | `./cs80 start --no-device` | Python 3.8+。Host 返回 `no_device: true`，支持编辑和保存布局 |
| 编辑与 PNG 预览 | `./cs80 start --preview` | Python Host 和 Rust release 二进制。Host 就绪且 renderer 返回首张 PNG，`push_enabled: false` |
| Rust 设备推送 | `./cs80 start` | Python Host、Rust release 二进制和 `panel/qdc1`。缺少 sidecar 时用 macOS `clang` 或 Linux `cc` 编译。设备需单独确认在线和 ACK |
| 浏览器设备推送 | `./cs80 start --chrome` | macOS Chrome 或 Edge、Python Host 和 `panel/qdc1`。保持应用窗口打开 |

`--no-device --preview` 也可开启无 USB 预览。仅编辑模式下，内置组件用浏览器画布预览，Rust 自定义页需要切到预览模式。
构建 renderer 用 `cargo build --manifest-path renderer/Cargo.toml --locked --release --features skia-safe/webp`。WebP 功能用于 RunCat 资源。
`PORT` 和 `PREVIEW_PORT` 分别指定 Host 和预览端口，默认 8787 和 8788，配置会传给编辑器。启动器只监听 loopback。

- 用 `./cs80 status` 查看进程、HTTP 就绪、在线状态及最近完成序号。真机是否出画面还需查看屏幕。推送时在 `GET /api/push/status` 检查 `ready=true`、来源及 `completed`。
- 端口冲突会在启动时报告。用不同的 `PORT` / `PREVIEW_PORT`，或从服务原有的管理入口停止占用者。
- 模式切换用 `./cs80 restart --no-device` 或 `./cs80 restart --preview`。启动失败看 `./cs80 logs`，日志在 `~/.cs80_panel/log/`。首次升级前用旧 checkout 的 `./cs80 stop` 清理旧进程和 PID 文件。
- 独立运行 Python 编辑器可用 `python3 panel/host.py --no-device`。回退本地 Rust 推屏时可先执行 `./cs80 stop`，再用 `./cs80 start --chrome`。Linux 设备部署的 Chromium 回退见第 9 节。

### 预览 HTTP API

- `GET /health` 返回 `ok`、`frame`、`push_enabled` 和进程 `pid`。`frame: "pending"` 表示监听已建立，首张图仍在绘制。Host 健康检查路径为 `GET /api/health`。
- `GET /preview.png` 返回活动页 PNG。预览指定页面时同时传入 URL 编码的 `page` 和 `revision`，值来自 Host 的 `GET /api/layout` 中的页面 ID 和 `layoutRevision`。
- HTTP 200 返回 PNG，202 表示指定版本仍在同步或出图，404 表示当前版本没有该页。只提供一个参数会得到 400。按页请求核对 `X-CS80-Preview-Page` 和 `X-CS80-Layout-Revision`，防止切页时显示旧图。

### 跟 main 的固件差异

[Issue #4](https://github.com/xbsheng/lakala-cs80/issues/4) 记录将 `dsi_pclk_rate` 从 100 提到 200 后中间灰闪改善。
`main` 的一键刷机默认在内存中打 200 补丁，`--pclk 100` 关闭。指纹匹配的派生镜像也可应用，包括更换过等待页的镜像。
[main 固件说明](https://github.com/xbsheng/lakala-cs80/blob/b5d91f021c313241be85b77566daaa53199b333b/docs/firmware.md#L269-L313)

Rust/Skia 分支的一键刷机仍使用仓库内的 0.3.0 APP，默认时钟字节为 100。阶段 5 的启动与服务改动保留该流程、固件二进制和 QDC1 协议。灰闪、长时可靠性与实机链路留待设备验收。

## Host 服务迁移

| 部件 | 职责与兼容契约 |
|---|---|
| Python Host | 提供编辑器静态文件、`GET/PUT /api/layout`、`/api/data/*`、设备状态和控制。保存布局，缓存数据，持有 sidecar，处理屏保、音频、亮度及推屏仲裁 |
| Rust renderer | 读取布局、缓存数据并用 Skia 出图。通过 `/api/push/claim` 取得会话和租约，使用 `/api/frame` 和 `/api/patch` 提交。支持条件 ACK 等待和旧 Host 的轮询回退。预览走独立 HTTP 端口 |
| C `qdc1` | 以 stdin 接收 Host 命令，通过 stdout 返回事件和 ACK。负责 QDC1 设备 I/O，协议定义见 [protocol.md](../docs/protocol.md) |
| Rust `cs80-web-build` | 可选静态资源版本计算，接收一个资源目录路径，向 stdout 输出最新文件 mtime 的舍入毫秒值。Host 继续管理两秒缓存，在 `/api/status` 的 `build` 和 HTML、JS 资源查询参数 `?v=` 中复用该值 |

先验证无设备启动，再用同一组 HTTP 用例对照静态资源版本后端。版本扫描沿用文件链接、忽略目录链接和失效链接的规则，也保留空目录版本 `0`。布局版本继续由 `layoutRevision` 标识。后续迁移可先选择独立只读接口，对齐现有契约后再考虑布局写入或推屏仲裁。

在本地构建并试用 Rust 版本扫描：

```sh
mkdir -p renderer/target
rustc --edition=2021 -O -C strip=symbols panel/web_build.rs -o renderer/target/cs80-web-build
CS80_WEB_BUILD_TOOL="$PWD/renderer/target/cs80-web-build" ./cs80 restart --no-device
python3 renderer/tests/web_build_http.py
```

Rust helper 只依赖标准库。它在版本缓存到期并收到请求时按需执行，无常驻进程或监听端口。若执行失败、输出无效或超过 500 ms，Host 记录一条日志并立即用 Python 扫描，直到下次重启。主动回退用 `env -u CS80_WEB_BUILD_TOOL ./cs80 restart --no-device`，原本使用预览或推屏时用对应模式保存本地用法。

macOS arm64 的小型离线文件树契约测试中，Python 的 Host 启动加首轮 HTTP 校验为 211 ms，采样 RSS 41.9 MiB。Rust helper 约 368 KiB，对应 217 ms 和 42.0 MiB。两项均为单次采样，耗时包括 Python 启动和请求，RSS 为 Host 进程采样。Rust 在缓存未命中时多启动一个短进程，默认继续使用 Python。

## 1. 目标与非目标

**目标**

- 用 `skia-safe` 在 Rust 里直接渲染 800×1280 的 BGR565 设备帧，经 host 的
  `/api/frame` / `/api/patch` 推到 `qdc1`，彻底去掉设备端的 Chromium。
- 预期内存：当前 renderer 约 894 MB RSS / 834 MB PSS → **40–80 MB**；
  CPU 不再有浏览器 compositor/network service；没有 2 MB `/tmp` shm fd 泄漏。
- 启动快、无 Chromium 版本升级/GPU/字体子系统差异；systemd 管一个二进制。

**非目标（第一阶段）**

- 不改 `host.py` / `qdc1` / USB 协议。
- 不改编辑器交互（gridstack、属性面板仍用浏览器）。
- 不追求一次移植全部 17 个组件；先做纵切验证。

## 2. 必须先拍板的三个问题

### 2.1 两套绘制代码怎么维护？

设备端 Rust 重写后，编辑器里的 `panel/web/widgets.js` 仍是 JS。每个组件的视觉改动
要改两次，且有漂移风险。三种做法：

| 方案 | 说明 | 代价 |
|---|---|---|
| A. 接受双份 + golden test | JS 编辑器、Rust 设备各一份；CI 对每个组件做 Chrome vs Rust 截图 diff | 每个组件双改；长期维护成本高 |
| B. 编辑器预览也走 Rust | Rust renderer 提供 `/preview.png`（或帧流），编辑器只做拖拽/属性面板 | 需要预览服务；交互预览延迟；但视觉单一来源 |
| C. Rust 变成唯一实现 | 逐步废弃 JS `widgets.js`，编辑器只显示 Rust 渲染图 | 最大改造；自定义页面受影响 |

**建议：先按 A 做纵切验证；如果视觉/维护成本可接受，再决定是否转 B。**

### 2.2 自定义页面：已决定用 Rust 实现

不再保留 `panel/web/pages/*.js` 这种 ES module 页面。自定义页面改为 Rust `Page` trait +
registry，编译进 renderer：

```rust
pub trait Page {
    fn needs(&self, cfg: &Value) -> Vec<Need>;
    fn draw(&self, c: &mut Canvas2D, size: Size, cfg: &Value, data: &Value, t: &Theme);
}
```

- 现有 `pages/stock.js` → `src/pages/stock.rs`，作为第一个 Rust 自定义页面。
- layout schema 从 `{type:"custom", module:"pages/stock.js"}` 迁移到
  `{type:"rust", page:"stock", config:{...}}`；`host.py`/编辑器要兼容旧 schema（P4）。
- 编辑器不再执行自定义页面 JS；自定义页面 tab 显示 Rust renderer 的
  `GET /preview.png?page=stockpage&revision=…` 预览图，并编辑 config JSON。
- 页面注册表是静态的（编译期），不是运行时用户上传代码；以后要动态加载，
  再考虑 `.so`/WASM 插件 ABI。

> 已否决：QuickJS/Boa + Canvas shim。自定义页面确定用 Rust，不再保留 JS 页面运行时；
> 这样可以少一个 JS 引擎/FFI/异步桥。内置组件的编辑器预览仍是 JS（见 2.1）。

### 2.3 编辑器与屏上一致性

- 必须做 **golden image 测试**：同一份 layout/data，在 Chromium 和 Rust 各渲染一次，
  比较 pixel diff/SSIM。
- 字体必须统一：建议 bundle `Inter` + `Noto Sans SC` + `JetBrains Mono`，
  浏览器用 `@font-face`，Rust 用 `Typeface::from_data`。这会改变当前 DejaVu/文泉驿的观感。
- SVG logo 预栅格化成 2x/3x PNG；`⚡` 等 emoji 换成路径/PNG；
  `roundRect` 用 `arcTo` 自绘，避免退化成方角。
- `measureText` 的度量差异会移动 `fitFont`/省略号；golden test 必须覆盖长中文/英文/数字。

## 3. 架构

```text
~/.cs80_panel/layout.json
        │  poll /api/layout (2s)
        ▼
cs80-renderer (Rust + skia-safe)
  ├─ layout model (serde)
  ├─ data scheduler  ── GET /api/data/<kind>?… ──► host.py
  ├─ widgets/* (Rust)
  ├─ Skia raster surface 800×1280 (N32 premul)
  ├─ BGRA → BGR565, 32×16 tile diff
  ├─ POST /api/frame (RGB888, 首次/布局变)
  └─ POST /api/patch (二进制 tile, 后续)
        │
        ▼
host.py ── stdin ──► qdc1 ──► CS80 屏
```

**保持不变的边界**：host 继续独占 USB、做数据缓存、屏保、音频、亮度；
Rust renderer 只是一个“画帧并提交”的客户端，和现在的 kiosk 页面同级。

**屏保**：renderer 轮询 `/api/status`，`saver.active` / `screen` 进入屏保时暂停推送，
否则会盖掉 host 直接推的屏保帧。

## 4. Crate 结构（计划）

```text
renderer/
  Cargo.toml
  src/
    main.rs          # 参数、循环、layout/status 轮询、退出/暂停
    layout.rs        # serde: Layout/Page/Widget/Cell/Config
    data.rs          # host API、TTL 调度、JSON 缓存、失败保留旧值
    push.rs          # BGR565、整帧/局部、HTTP keep-alive、重试
    canvas.rs        # Skia Surface + Canvas2D 薄封装（fillText/measureText/path/rrect…）
    theme.rs         # THEME 颜色/字体
    notify.rs        # 顶部通知横幅（Agent 任务结束触发）
    assets.rs        # 字体、PNG、SVG→PNG、RunCat、agent logo
    lunar.rs         # lunar.js 1900–2100 表移植
    widgets/
      mod.rs         # Widget trait + registry
      clock.rs clock_dial.rs weather.rs stock.rs kline.rs crypto.rs
      github.rs music.rs timer.rs note.rs news.rs holiday.rs
      ha.rs agent.rs system.rs runcat.rs runcat_bar.rs
    pages/
      mod.rs         # Page trait + registry
      stock.rs       # 原 pages/stock.js
```

**Widget trait 草案**

```rust
pub trait Widget {
    fn needs(&self, cfg: &serde_json::Value) -> Vec<Need>;
    fn draw(&self, c: &mut Canvas2D, r: Rect, cfg: &Value, data: &Value, t: &Theme);
}
```

`Need` 对应现在 `widgets.js` 的 `needs: { kind, ttl, query }`；`data` 是 host 返回的 JSON。
配置用 `serde_json::Value` 透传，各 widget 自己反序列化，避免为一个组件改全局 schema。

## 5. 渲染循环

- **含动画组件的页面 10 Hz**（`clock_dial` / `clock` / `runcat` / `runcat_bar` / `agent`）；
  纯静态页自动回落到 1 Hz。`--fps` 是上限，服务里默认 10。
- `clock_dial` 的秒针**按整秒跳**（用户偏好）；10 Hz 刷新主要给 RunCat/Agent 和交互用。
  面板/固件的单次 `submit_frame` 约 98 ms，约 10 Hz 是这套硬件的上限。
- 预览 PNG 最多 1 Hz 编码一次；设备推帧不受影响。
- 首次、layout 变化、patch 失败：整帧（`POST /api/frame`，RGB888 一次性 3 MB）。
- 其余：复用两块 `Vec<u16>`（prev/cur），按 32×16 tile diff，`POST /api/patch`。
- 每次只分配必要缓冲；避免像浏览器 pusher 那样每 tick `getImageData`/`toBgr565` 新分配。
- HTTP 用 keep-alive，patch 很小；不再有 Chromium 网络服务的 2 MB shm。
- **数据拉取全部后台化**：`DataStore::get()` 只读缓存，TTL 到期时起后台线程刷新，
  渲染循环从不等待 `/api/data/*`；layout / screensaver 也由后台线程 2s 轮询。
  股票/资讯接口偶发 3–10s 时只显示旧值或“更新失败”，不会把动画冻住。
- 后台数据请求和浏览器 `core.js` 对齐：外部源（portfolio/news/weather/crypto/github/kline）
  串行拉取，避免并发被行情/热榜接口限流；超时 30s（浏览器没有 fetch 超时）；
  host 返回 `stale` 按 TTL 重试，只有请求失败才 15s 快速重试。
  失败/过期会在 journal 打 `data stale:` / `data error:` 便于定位。
- 股票时段：A 股 **09:15–15:00**（09:15 集合竞价开始展示）；**11:30–13:00 午休不轮询**，
  屏上保留上午数据，13:00 恢复。
- 股票组件右上角：轮询中显示 `5s前更新`，午休/停盘显示 `10:28更新`。

## 6. 迁移阶段

| 阶段 | 内容 | 验收 |
|---|---|---|
| P0 | ✅ 已完成：Rust + skia-safe 最小 800×1280 面；card + 中文 + 渐变 + 圆角 + measureText | 单帧 PNG 正常；release 3.7 MB / 13 MB RSS |
| P1 | ✅ 已完成：layout + data + push + `clock_dial` + `ha` + `/preview.png` | 真机 full/patch 均 `ok=true`；1 Hz 下 RSS 16.7 MB / CPU 3.8%；截图与 Chrome 基本一致 |
| P2 | ✅ 完成：clock/weather/crypto/github/music/timer/note/holiday | 已出图验证 |
| P3 | ✅ 完成：stock/kline/news/agent/runcat/runcat_bar/system | 已出图验证；kline/crypto 数据源依赖 host |
| P4 | ✅ 完成：Page trait/registry、`stock.rs`、编辑器 `/preview.png`、浏览器推帧让位 | Rust 自定义页面可用 |
| P5 | ✅ 完成：`deploy/cs80-renderer.service`、切换/回退、文档 | 已在本机切换；kiosk 可回退 |

## 7. 风险

- `skia-safe` 首次构建/下载较重；交叉编译到 ARM 需要预编译或源码构建。
- 字体/emoji/SVG/`measureText` 的观感差异；必须 golden test。
- 双份绘制代码的长期维护成本（见 2.1）。
- 自定义页面改为 Rust 后，layout schema/编辑器预览要迁移；旧 JS 页面不再执行。
- 17 个组件 + 自定义页 + lunar/交易时段/时区，不是一次小改动；粗估 4–8 周。

## 8. 构建环境与本机实测

本机已装好：

- `rustc 1.100.0` / `cargo 1.100.0`（rustup minimal，`RUSTUP_HOME=/root/.rustup`、`CARGO_HOME=/root/.cargo`）
- `clang 18.1.3`、`libclang-dev`、`ninja 1.12.1`、`libfreetype-dev`、`libfontconfig1-dev`、`pkg-config`、`python3`
- `skia-safe 0.157.0` + `skia-bindings 0.157.0`：本机没有命中预编译 binary cache，
  走的是源码构建；首次构建较慢，`target/` 约 1 GB。
- 构建需要代理时用 `https_proxy=http://127.0.0.1:7890`（本机 mihomo）；仓库里不提交代理配置。

```bash
cd renderer
export PATH=/root/.cargo/bin:/usr/local/bin:$PATH
cargo build --release
./target/release/cs80-renderer
```

P1 纵切使用本地布局或 `/api/layout`，按 `needs` 拉取 `/api/data/*`，渲染 `clock_dial` 和 `ha`，生成预览并验证推帧。

### P0 实测

| 项目 | 结果 |
|---|---|
| 面 | 800×1280 N32 premul，PNG 输出正常 |
| 中文 | 系统 WQY ZenHei，`室内温度`/`17.4°C` 正常 |
| 圆角/渐变 | `RRect` + `Gradient` 正常 |
| release 二进制 | 3.7 MB（动态链接 fontconfig/freetype） |
| release 运行 | 约 0.04 s，max RSS **13.2 MB** |
| debug 二进制 | 23 MB，max RSS 14.5 MB |
| 构建 | release 在已有 Skia 构建后约 4 分钟；`target/` 约 1 GB |

### P1 实测（clock_dial + HA 纵切）

```bash
cd renderer
# 单帧 PNG
cargo run --release -- --layout test-layout.json --once --out /tmp/cs80-rust-p1.png
# 预览服务
cargo run --release -- --layout test-layout.json --preview-port 8788 --fps 1
# 真机推送（先停 cs80-kiosk，避免双端抢帧）
cargo run --release -- --layout test-layout.json --push --preview-port 0 --fps 1
```

| 项目 | 结果 |
|---|---|
| 测试布局 | `renderer/test-layout.json`：3×2 表盘 + 5×2 HA，其余留空 |
| 数据 | host `/api/data/weather`、`/api/data/ha`；TTL 缓存 |
| 预览 | `GET http://127.0.0.1:8788/preview.png`，约 60 KB |
| 真机 full frame | host `/api/frame` 返回 `ok=true` |
| 真机 patch | 后续 1 Hz 帧 `/api/patch` 连续 `ok=true`，`session` 保持 1 |
| release 二进制 | 7.2 MB |
| 运行占用（2 个组件，1 Hz） | max RSS **16.7 MB**，CPU **3.8% 单核** |
| 与 Chrome 对比 | 表盘/HA 布局基本一致；差异主要是字体（WQY vs 浏览器 fallback）、HA `⚡` 图标未画 |

## 9. P2–P5 结果与切换

**组件覆盖**

- 17 个内置组件全部移植：`clock` / `clock_dial` / `weather` / `stock` / `kline` /
  `crypto` / `github` / `music` / `timer` / `note` / `news` / `holiday` / `agent` /
  `system` / `runcat` / `runcat_bar` / `ha`
- 自定义页面 `stockpage` → `src/pages/stock.rs`（Rust `RustPage` registry）
- 测试布局：`renderer/test-layout.json`、`test-p2.json`、`test-p3.json`、`test-page.json`、`test-runcat-bar.json`

**本机实测（live layout，10 Hz 动画页）**

| 项目 | 结果 |
|---|---|
| 进程 | `/root/lakala-cs80/renderer/target/release/cs80-renderer` |
| RSS | 约 **38 MB** |
| CPU | 约 **8–10% 单核**（整页含 news/stock/HA/runCat，10 Hz） |
| 设备链路 | `/api/frame` 首次、`/api/patch` **10 Hz**；`session=1`、`last=patch`、`ok=1` |
| 卡顿验证 | 连续 3 分钟采样，patch 最大间隔 **0.41 s**，无 >1.2 s 的冻结 |
| 预览 | `http://<host>:8788/preview.png` |
| 浏览器 | 本机记录中 `cs80-kiosk` 已停用 |

**编辑器**

- grid 组件仍是浏览器 JS 预览 + 属性面板；设备端 Rust。
- 自定义页面通过 Rust `/preview.png?page=…&revision=…` 预览。
- 设备模式下 Host 用 `/api/push/claim` 仲裁推屏来源，Rust 优先于浏览器，屏保按租约接管。
- `pages/stock.js` 只保留给旧 Chromium kiosk 回退；Rust 设备用 `pages/stock.rs`。

**切换/回退**

```bash
# 切到 Rust renderer（当前状态）
sudo systemctl disable --now cs80-kiosk
sudo systemctl enable --now cs80-renderer
journalctl -u cs80-renderer -f

# 回退 Chromium
sudo systemctl disable --now cs80-renderer
sudo systemctl enable --now cs80-kiosk
```

服务文件：`deploy/cs80-renderer.service`；二进制：`renderer/target/release/cs80-renderer`。
屏保期间 renderer 轮询 `/api/screensaver`，`saver.playing` 时暂停推帧，结束后整帧恢复。

## 9. 回退

- 新 renderer 作为独立 systemd 服务，不删除 `cs80-kiosk.service`；
- 通过启用/停用服务切换；layout/host/qdc1 不变；
- 如果 parity/内存不达标，直接停用新服务，回退 Chromium。

## 10. macOS

macOS（arm64）上已实测：构建、单帧出图、`/preview.png`、live host 取数、
**真机推帧**（`device=up`、`patch ok=1`、`wire` 约 2–5 KB/帧、`wait_ms` 2–3）全部跑通。

**构建前置**（Homebrew）：

```bash
brew install ninja llvm      # skia m157 要 C++20 <ranges>，Xcode 14 的 clang 14 编不过
export PATH=/opt/homebrew/opt/llvm/bin:$PATH
export CC=clang CXX=clang++
export CFLAGS="-isysroot $(xcrun --show-sdk-path)"
export CXXFLAGS="$CFLAGS -stdlib=libc++"
cargo build --release        # 首次走 skia 源码构建，约 10 分钟
```

`skia-safe 0.157` 在 `aarch64-apple-darwin` 上没有预编译包（`binary-cache` 也只会 404），
所以必须源码构建；Xcode 16+ 自带的 clang 应该可以直接编，Xcode 14 不行。

**字体**（`src/canvas.rs`）：先试 Linux 字体文件，找不到再按家族名找系统字体 ——
中文 `PingFang SC` / `Hiragino Sans GB`，等宽 `Menlo`；Linux 设备仍用 wqy-zenhei + DejaVu Sans Mono。
`measureText` 度量会随字体变，Mac 上中文字宽和 Linux 略不同（换行/省略号位置可能差 1–2 px）。

**独立运行**（预览可搭配 `python3 panel/host.py --no-device`，设备推送需设备模式 Host 和 macOS 版 `panel/qdc1`）：

```bash
cd renderer
./target/release/cs80-renderer --preview-bind 127.0.0.1 --preview-port 8788 --notify-sound off --fps 10
./target/release/cs80-renderer --push --preview-port 0 --fps 10        # 推真机
./target/release/cs80-renderer --layout test-p3.json --once --out /tmp/x.png
```

macOS 没有 systemd：日常用仓库根目录的 `./cs80 start|stop|status|logs`（后台 pid + 日志在
`~/.cs80_panel/`），要开机自启再自己写 `launchd`；`deploy/cs80-renderer.service` 不要直接抄到 Mac。

**实测（MacBook arm64，M 芯片，live layout，10 Hz）**

| 项目 | 结果 |
|---|---|
| release 二进制 | 19.6 MB（动态链接系统 libc++/CoreText/CoreGraphics） |
| 预览模式 RSS | **42 MB**，CPU 4% 单核 |
| `--push` 模式 RSS | **52–79 MB**（稳定不涨），CPU 5–9% |
| 真机链路 | `device=up`、`last=patch`、`ok=1`、`session=1`；`wire` 2–5 KB、`wait_ms` 2–3 |
| 对比 | 同机 Chromium kiosk 约 894 MB RSS |

`--push` 每帧原本要新分配 4 MB 像素 + 2 MB BGR565，macOS 的 malloc 不还给系统，
RSS 会爬到 146 MB；`push.rs` 现在复用 `scratch`/`rgba` 缓冲（prev/scratch 互换），降回 79 MB。

## 11. 顶部消息弹窗（`src/notify.rs`）

Agent 任务结束时在屏幕上方弹一条 iOS 风格通知，叠在**任何页面**之上（grid 页和 Rust 自定义页都有）：

| 阶段 | 时长 | 动效 |
|---|---|---|
| 进入 | 380 ms | 从屏幕外落下到 y=26，`easeOutBack` 末端轻微回弹；同时 0→100% 淡入 |
| 停留 | 5 s | 静止 |
| 退出 | 560 ms | 上移 44 px + `easeInOut` 淡出 |

- 触发：`/api/data/agents` 里同一会话 `running`/`waiting` → `done`/`error` 的跳变（冷启动不补弹历史），
  所以只在 renderer 里做，不需要 host 改协议；最多排队 3 条，依次播放。
- 内容：App 图标（`panel/web/logos/*.svg`）+ App 名 + `刚刚` / 会话标题（Pi 扩展写的 `project · 摘要`）/ 正文
  （`任务完成 · 用时 3m`、`本轮异常结束`）。
- 动画期间渲染循环自动升到 `--fps`（10 Hz，硬件上限），预览 PNG 也跟到 10 Hz；
  屏保播放时弹窗跟着暂停，不抢屏保帧。
- 提示音：弹窗出现时渲染线程另起一个线程 `POST /api/audio`（先 `volume` 再 `play`），
  默认播 `docs/assets/audio/计时器结束提示音.mp3`、音量 20。
  `--notify-sound <file|off>` / `--notify-volume 0-100` 可改；文件不存在会打一行提示并自动静音。
  音量是设备全局的，设成 20 之后会一直保持。
- 调试：`CS80_NOTIFY_DEMO=1 ./target/release/cs80-renderer --preview-port 8789` 启动即弹一条，方便看动效。
- 浏览器编辑器里的 grid 预览仍是 JS，看不到这个弹窗（设备端和 `/preview.png` 才有）。

## 12. 无设备回归与截图比对

在仓库根目录运行。需要 Rust/Cargo、Node.js 22+ 和 Python 3.11+。Linux 上如有缺失的浏览器系统库，先安装 Playwright 的 Chromium 运行依赖。

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install -r renderer/tests/requirements-screenshots.txt
export PLAYWRIGHT_BROWSERS_PATH="$PWD/.venv/browsers"
.venv/bin/python -m playwright install chromium --only-shell
mkdir -p cs80_display/fixtures
curl -fL https://raw.githubusercontent.com/notofonts/noto-cjk/523d033d6cb47f4a80c58a35753646f5c3608a78/Sans/OTF/SimplifiedChinese/NotoSansCJKsc-Regular.otf \
  -o cs80_display/fixtures/NotoSansCJKsc-Regular.otf
.venv/bin/python renderer/tests/no_device.py \
  --font cs80_display/fixtures/NotoSansCJKsc-Regular.otf \
  --out cs80_display/no-device
```

入口构建并运行 Rust、Python Host、Node 编辑器及预览 HTTP 回归。macOS 与 Linux 还运行命令行冒烟和静态资源版本契约。模拟用例覆盖断线后重建整帧、屏保退出推屏归属与布局往返。截图使用 loopback 临时端口、固定合成行情及资讯、固定上海时间，以及同一份经 SHA-256 校验的 [Noto CJK 字体](https://github.com/notofonts/noto-cjk/releases/tag/Sans2.004)。Chromium 等待字体与数据缓存就绪，调用编辑器绘制和 `Pusher.compose`。股票页使用旧版 Canvas 自定义页与对应 Rust 页。Skia 请求页面数据的期间，测试服务器会暂扣响应，以验证冷启动等待。

`--once --wait-data` 最多等待 10 秒，让活动页的初次取数结束后再写 PNG。已返回的空数据或错误会按组件规则绘制，仍加载超时则退出失败。`--at` 接受 RFC 3339 时间，`TZ` 决定本地时间显示。`--font-file` 为单帧截图指定两个字体角色使用的同一文件。这三个选项限定于无推屏的 `--once` 模式。`CS80_NOTIFY_DEMO=1` 在无推屏的单帧截图中取通知的静止停留帧。

输出包含各引擎的 800×1280 PNG、放大四倍的 RGB 绝对差异图和 `report.json`。逐区域检测平均绝对 RGB 误差和任一通道差值超过 24 的像素占比。1.5 px 模糊降低抗锯齿差异。固定字体下，Skia 的 34 px 便签正文比 Canvas 低 10 px，正文区域以这个固定偏移量比较，原始差异图保留偏移。内容区域检查前景笔画，空白区域检查漏绘到边界之外的像素。Canvas 与 Skia 比对通知下方的页面，通知本身用 Skia 的有、无横幅截图验证覆盖范围和文字。容差超限使入口退出失败。

主题回归比较旧布局、松林预设和包含缺失或无效字段的部分配置。测试用固定的本地运行时长数据检查双端的画布、卡片与强调色。在临时 HOME 启动 Host 和无推屏 renderer，用隔离 Chromium 会话验证主题预览、保存、重启和还原，并操作组件库搜索、预览、添加、配置和按需刷新。输出目录保留 `editor-*.png` 供查看。

真实 USB 重连、物理屏保交接、屏幕上字体观感和通知提示音仍需实机验证。
