use std::collections::{HashMap, HashSet};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{json, Value};

const MAX_ENTRIES: usize = 128;
const UNUSED_TTL: Duration = Duration::from_secs(12);
const RETRY: Duration = Duration::from_secs(15);

#[derive(Clone, Debug, Hash, PartialEq, Eq)]
pub struct Need {
    pub kind: String,
    pub query: Vec<(String, String)>,
    pub ttl: Duration,
}

impl Need {
    pub fn new(kind: impl Into<String>, query: Vec<(String, String)>, ttl: Duration) -> Self {
        Self {
            kind: kind.into(),
            query,
            ttl,
        }
    }
}

struct Entry {
    seen: Instant,
    next_try: Instant,
    value: Value,
    pending: Option<Instant>,
    ttl: Duration,
}

#[derive(Default)]
struct Requests {
    entries: HashMap<String, Entry>,
    running: HashSet<String>,
    stopped: bool,
}

#[derive(Default)]
struct Control {
    layout: Option<Value>,
    saver_playing: bool,
}

type FetchQueue = (Mutex<Requests>, Condvar);

pub struct DataStore {
    host: String,
    requests: Arc<FetchQueue>,
    control: Arc<Mutex<Control>>,
    updated: Arc<AtomicBool>,
}

impl DataStore {
    pub fn new(host: impl Into<String>) -> Self {
        Self::with_timeout(host.into(), Duration::from_secs(30))
    }

    fn with_timeout(host: String, timeout: Duration) -> Self {
        let host = host.trim_end_matches('/').to_string();
        let requests = Arc::new(FetchQueue::default());
        let control = Arc::new(Mutex::new(Control::default()));
        let updated = Arc::new(AtomicBool::new(false));

        // layout / screensaver 也放到后台轮询：它们绝不能卡住渲染循环。
        {
            let host = host.clone();
            let control = Arc::downgrade(&control);
            thread::spawn(move || {
                let agent = ureq::AgentBuilder::new()
                    .timeout(Duration::from_secs(2))
                    .build();
                while control.strong_count() > 0 {
                    if let Ok(resp) = agent.get(&format!("{host}/api/layout")).call() {
                        if let Ok(v) = resp.into_json::<Value>() {
                            if let Some(control) = control.upgrade() {
                                let mut c = control.lock().unwrap();
                                c.layout = Some(v);
                            }
                        }
                    }
                    if let Ok(resp) = agent.get(&format!("{host}/api/screensaver")).call() {
                        if let Ok(v) = resp.into_json::<Value>() {
                            let playing = v
                                .get("saver")
                                .and_then(|s| s.get("playing"))
                                .and_then(Value::as_bool)
                                .unwrap_or(false);
                            if let Some(control) = control.upgrade() {
                                let mut c = control.lock().unwrap();
                                c.saver_playing = playing;
                            }
                        }
                    }
                    thread::sleep(Duration::from_secs(2));
                }
            });
        }

        // 外部源串行，Host 本地接口有两条独立的取数线程。
        for external in [true, false, false] {
            let host = host.clone();
            let requests = requests.clone();
            let updated = updated.clone();
            let renderer = thread::current();
            thread::spawn(move || {
                fetch_worker(&host, &requests, external, timeout, &updated, &renderer);
            });
        }

        Self {
            host,
            requests,
            control,
            updated,
        }
    }

    pub fn take_update(&self) -> bool {
        self.updated.swap(false, Ordering::Relaxed)
    }

    pub fn report_cache(&self) {
        let entries = self.requests.0.lock().unwrap().entries.len();
        crate::perf::count("data_cache_entries", entries);
    }

    /// 只在启动时阻塞一次；运行中轮询走 `layout_snapshot`。
    pub fn layout(&self) -> anyhow::Result<Value> {
        let agent = ureq::AgentBuilder::new()
            .timeout(Duration::from_secs(5))
            .build();
        let v = agent
            .get(&format!("{}/api/layout", self.host))
            .call()?
            .into_json::<Value>()?;
        Ok(v)
    }

    pub fn layout_snapshot(&self) -> Option<Value> {
        self.control.lock().ok().and_then(|c| c.layout.clone())
    }

    pub fn screensaver_playing(&self) -> bool {
        self.control
            .lock()
            .map(|c| c.saver_playing)
            .unwrap_or(false)
    }

    /// 有缓存立即返回；过期时由固定线程刷新，渲染继续用旧值。
    pub fn get(&self, need: &Need) -> Value {
        let path = path_for(need);
        let now = Instant::now();
        let (lock, ready) = &*self.requests;
        let mut requests = lock.lock().unwrap();
        if !requests.entries.contains_key(&path) && requests.entries.len() == MAX_ENTRIES {
            if let Some(oldest) = requests.entries.iter().min_by_key(|(_, entry)| entry.seen) {
                let key = oldest.0.clone();
                requests.entries.remove(&key);
            }
        }

        let running = requests.running.contains(&path);
        let entry = requests.entries.entry(path).or_insert_with(|| Entry {
            seen: now,
            next_try: now,
            value: json!({"loading": true}),
            pending: None,
            ttl: need.ttl,
        });
        entry.seen = now;
        if !running && now >= entry.next_try && entry.pending.is_none() {
            entry.pending = Some(now);
            entry.ttl = need.ttl;
            ready.notify_all();
        }
        entry.value.clone()
    }
}

impl Drop for DataStore {
    fn drop(&mut self) {
        let (lock, ready) = &*self.requests;
        lock.lock().unwrap().stopped = true;
        ready.notify_all();
    }
}

fn path_for(need: &Need) -> String {
    let mut query = need.query.clone();
    query.sort_by(|a, b| a.0.cmp(&b.0));
    let mut path = format!("/api/data/{}", need.kind);
    for (i, (key, value)) in query.iter().enumerate() {
        path.push(if i == 0 { '?' } else { '&' });
        path.push_str(&urlencoding::encode(key));
        path.push('=');
        path.push_str(&urlencoding::encode(value));
    }
    path
}

fn kind(path: &str) -> &str {
    path.trim_start_matches("/api/data/").split('?').next().unwrap()
}

fn is_external(path: &str) -> bool {
    matches!(
        kind(path),
        "portfolio" | "news" | "weather" | "stock" | "minute" | "crypto" | "github" | "kline"
            | "holiday"
    )
}

fn fetch_worker(
    host: &str,
    queue: &FetchQueue,
    external: bool,
    timeout: Duration,
    updated: &AtomicBool,
    renderer: &thread::Thread,
) {
    let agent = ureq::AgentBuilder::new().timeout(timeout).build();
    let (lock, ready) = queue;
    loop {
        let (path, ttl) = {
            let mut requests = lock.lock().unwrap();
            loop {
                if requests.stopped {
                    return;
                }
                let now = Instant::now();
                requests
                    .entries
                    .retain(|_, entry| now.duration_since(entry.seen) < UNUSED_TTL);
                let job = requests
                    .entries
                    .iter()
                    .filter(|(path, _)| is_external(path) == external)
                    .filter_map(|(path, entry)| Some((entry.pending?, path, entry.ttl)))
                    .min_by_key(|(queued, _, _)| *queued);
                if let Some((_, path, ttl)) = job {
                    let path = path.clone();
                    requests.entries.get_mut(&path).unwrap().pending = None;
                    requests.running.insert(path.clone());
                    break (path, ttl);
                }
                requests = ready
                    .wait_timeout(requests, Duration::from_secs(1))
                    .unwrap()
                    .0;
            }
        };

        let started = Instant::now();
        let result = agent
            .get(&format!("{host}{path}"))
            .call()
            .map_err(|err| err.to_string())
            .and_then(|resp| resp.into_json::<Value>().map_err(|err| err.to_string()));
        let kind = kind(&path);
        match &result {
            Ok(value) if value["stale"] == true => {
                eprintln!("data stale: {kind} ({} ms)", started.elapsed().as_millis());
            }
            Err(err) => {
                eprintln!("data error: {kind} after {} ms: {err}", started.elapsed().as_millis());
            }
            _ => {}
        }
        let mut requests = lock.lock().unwrap();
        requests.running.remove(&path);
        if let Some(entry) = requests.entries.get_mut(&path) {
            update_entry(entry, result, kind, ttl);
            drop(requests);
            updated.store(true, Ordering::Relaxed);
            renderer.unpark();
        }
    }
}

fn update_entry(entry: &mut Entry, result: Result<Value, String>, kind: &str, ttl: Duration) {
    let retry = if kind == "portfolio" && ttl > Duration::from_secs(60) {
        ttl
    } else {
        RETRY
    };
    let delay = match result {
        Ok(mut value) => {
            let stale = value["stale"] == true;
            if stale {
                if value.get("fetchedAt").is_none() && entry.value.get("fetchedAt").is_some() {
                    value = entry.value.clone();
                    value["stale"] = json!(true);
                }
            } else if let Some(obj) = value.as_object_mut() {
                obj.entry("fetchedAt").or_insert_with(|| json!(now_ms()));
            }

            let delay = if stale {
                ttl.min(retry)
            } else if kind == "agents" && value["running"].as_i64().unwrap_or(0) > 0 {
                Duration::from_secs(1)
            } else {
                ttl
            };
            entry.value = value;
            delay
        }
        Err(err) => {
            if entry.value.get("fetchedAt").is_some() {
                entry.value["stale"] = json!(true);
            } else {
                entry.value = json!({"error": err, "stale": true});
            }
            retry
        }
    };
    entry.next_try = Instant::now() + delay;
}

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering::SeqCst};
    use std::sync::mpsc;
    use tiny_http::{Response, Server};

    fn wait_for(mut ready: impl FnMut() -> bool) {
        let start = Instant::now();
        while !ready() {
            assert!(start.elapsed() < Duration::from_secs(5), "timed out waiting for fetch");
            thread::sleep(Duration::from_millis(5));
        }
    }

    #[test]
    fn slow_requests_share_workers_and_bound_pending_and_cached_keys() {
        let server = Arc::new(Server::http("127.0.0.1:0").unwrap());
        let host = format!("http://{}", server.server_addr());
        let (seen, recv) = mpsc::channel();
        let gate = Arc::new((Mutex::new(false), Condvar::new()));
        let peak = Arc::new(AtomicUsize::new(0));
        let serving = {
            let server = server.clone();
            let gate = gate.clone();
            let peak = peak.clone();
            thread::spawn(move || {
                let active = Arc::new(AtomicUsize::new(0));
                for req in server.incoming_requests() {
                    if !req.url().starts_with("/api/data/") {
                        let _ = req.respond(Response::from_string("{}"));
                        continue;
                    }
                    let seen = seen.clone();
                    let gate = gate.clone();
                    let active = active.clone();
                    let peak = peak.clone();
                    thread::spawn(move || {
                        peak.fetch_max(active.fetch_add(1, SeqCst) + 1, SeqCst);
                        let _ = seen.send(req.url().to_owned());
                        let guard = gate.0.lock().unwrap();
                        let _ = gate.1.wait_timeout_while(guard, Duration::from_secs(6), |open| !*open).unwrap();
                        active.fetch_sub(1, SeqCst);
                        let _ = req.respond(Response::from_string(r#"{"fetchedAt":1234}"#));
                    });
                }
            })
        };
        let data = DataStore::with_timeout(host, Duration::from_secs(5));
        let weather = |city: &str| Need::new("weather", vec![("city".into(), city.into())], Duration::from_secs(60));
        let old = weather("slow");
        let system = Need::new("system", vec![], Duration::from_secs(60));
        let agents = Need::new("agents", vec![], Duration::from_secs(60));
        for need in [&old, &system, &agents] {
            data.get(need);
        }
        let mut paths = (0..3).map(|_| recv.recv_timeout(Duration::from_secs(3)).unwrap()).collect::<Vec<_>>();
        paths.sort();
        assert_eq!(paths, ["/api/data/agents", "/api/data/system", "/api/data/weather?city=slow"]);
        for i in 0..300 {
            data.get(&weather(&i.to_string()));
            data.get(&old);
        }
        assert!(recv.try_recv().is_err());
        let last = weather("299");
        {
            let mut state = data.requests.0.lock().unwrap();
            assert_eq!(state.entries.len(), MAX_ENTRIES);
            assert_eq!(state.running.len(), 3);
            // 模拟旧参数和停用页面已过使用期限。
            for (path, entry) in &mut state.entries {
                if path != &path_for(&last) && path != &path_for(&old) {
                    entry.seen -= UNUSED_TTL;
                }
            }
        }
        *gate.0.lock().unwrap() = true;
        gate.1.notify_all();
        assert_eq!(recv.recv_timeout(Duration::from_secs(3)).unwrap(), "/api/data/weather?city=299");
        wait_for(|| data.get(&last)["fetchedAt"] == 1234);
        wait_for(|| data.requests.0.lock().unwrap().entries.len() == 2);
        assert_eq!(data.get(&old)["fetchedAt"], 1234);
        assert!(recv.try_recv().is_err());
        assert_eq!(peak.load(SeqCst), 3);
        drop(data);
        server.unblock();
        serving.join().unwrap();
    }

    #[test]
    fn timeout_keeps_host_stamp_and_retries_after_backoff() {
        let server = Arc::new(Server::http("127.0.0.1:0").unwrap());
        let host = format!("http://{}", server.server_addr());
        let calls = Arc::new(AtomicUsize::new(0));
        let serving = {
            let server = server.clone();
            let calls = calls.clone();
            thread::spawn(move || {
                for req in server.incoming_requests() {
                    if req.url() != "/api/data/system" {
                        let _ = req.respond(Response::from_string("{}"));
                        continue;
                    }
                    let attempt = calls.fetch_add(1, SeqCst);
                    if attempt == 1 {
                        thread::spawn(move || {
                            thread::sleep(Duration::from_millis(650));
                            let _ = req.respond(Response::from_string("{}"));
                        });
                    } else {
                        let stamp = if attempt == 0 { 1234 } else { 5678 };
                        let _ = req.respond(Response::from_string(format!(r#"{{"fetchedAt":{stamp}}}"#)));
                    }
                }
            })
        };
        let data = DataStore::with_timeout(host, Duration::from_millis(250));
        let need = Need::new("system", vec![], Duration::from_secs(30));
        let make_due = || {
            data.requests.0.lock().unwrap().entries.get_mut(&path_for(&need)).unwrap().next_try = Instant::now();
        };
        wait_for(|| data.get(&need)["fetchedAt"] == 1234);
        make_due();
        wait_for(|| data.get(&need)["stale"] == true);
        for _ in 0..20 {
            assert_eq!(data.get(&need)["fetchedAt"], 1234);
        }
        assert_eq!(calls.load(SeqCst), 2);
        assert!(data.requests.0.lock().unwrap().entries[&path_for(&need)].next_try > Instant::now());
        make_due();
        wait_for(|| data.get(&need)["fetchedAt"] == 5678);
        assert_eq!(calls.load(SeqCst), 3);
        drop(data);
        server.unblock();
        serving.join().unwrap();
    }

    #[test]
    fn request_keys_canonicalize_order_and_escape_delimiters() {
        let need = |query| Need::new("weather", query, Duration::ZERO);
        let a = ("a".into(), "x".into());
        let b = ("b".into(), "y".into());
        assert_eq!(path_for(&need(vec![b.clone(), a.clone()])), path_for(&need(vec![a, b])));
        assert_eq!(path_for(&need(vec![("a".into(), "x&b=y".into())])), "/api/data/weather?a=x%26b%3Dy");
    }
}
