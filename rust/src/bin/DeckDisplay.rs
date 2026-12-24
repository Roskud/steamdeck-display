#![windows_subsystem = "windows"]
use deckdisplay::*;
use serde_json::{Value, json};
use std::{
    fs,
    io::{self, Read, Write},
    net::{Shutdown, SocketAddr, TcpStream, UdpSocket},
    os::windows::process::CommandExt,
    path::PathBuf,
    process::{Child, Command, Stdio},
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    thread,
    time::Duration,
};
type Result<T> = std::result::Result<T, Box<dyn std::error::Error + Send + Sync>>;
fn hidden(path: impl AsRef<std::ffi::OsStr>) -> Command {
    let mut cmd = Command::new(path);
    cmd.creation_flags(0x08000000);
    cmd
}
fn sleep_ms(n: u64) {
    thread::sleep(Duration::from_millis(n))
}
fn directory() -> PathBuf {
    std::env::current_exe().unwrap().parent().unwrap().into()
}
fn config() -> PathBuf {
    std::env::var_os("DECKDISPLAY_CONFIG_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(std::env::var_os("APPDATA").unwrap()).join("DeckDisplay"))
}
fn logfile() -> PathBuf {
    arg("--log-file")
        .map(PathBuf::from)
        .unwrap_or_else(|| config().join("deckdisplay.log"))
}
fn local_timestamp() -> String {
    let mut t = windows_sys::Win32::Foundation::SYSTEMTIME::default();
    unsafe { windows_sys::Win32::System::SystemInformation::GetLocalTime(&mut t) };
    format!(
        "{:04}-{:02}-{:02} {:02}:{:02}:{:02}.{:03}",
        t.wYear, t.wMonth, t.wDay, t.wHour, t.wMinute, t.wSecond, t.wMilliseconds
    )
}
fn append_log_line(line: &str) {
    if let Ok(mut f) = fs::OpenOptions::new()
        .append(true)
        .create(true)
        .open(logfile())
    {
        let _ = writeln!(f, "{line}");
    }
}
/// Human-readable diagnostic log line with local PC timestamp for Event Viewer correlation.
fn log(msg: &str) {
    append_log_line(&format!("{} {msg}", local_timestamp()));
}
/// Machine-readable record written to --log-file without any prefix (contract parsed by tools/tests).
fn log_raw(msg: &str) {
    append_log_line(msg);
}
#[path = "pc/input.rs"]
mod input;
#[path = "pc/progress.rs"]
mod progress;
#[path = "pc/win.rs"]
mod win;
#[derive(Default)]
struct Signals {
    progress: std::sync::Mutex<progress::Progress>,
    live: AtomicBool,
    done: AtomicBool,
    retryable: AtomicBool,
    no_retry: AtomicBool,
    client_bye: AtomicBool,
    virtual_failure: AtomicBool,
    allow_resume: AtomicBool,
    lost_at: std::sync::OnceLock<std::time::Instant>,
    first_live_at: std::sync::OnceLock<std::time::Instant>,
    idr: AtomicBool,
    rtt: std::sync::atomic::AtomicU32,
}
#[path = "pc/gui.rs"]
mod gui;
#[path = "pc/meter.rs"]
mod meter;
#[path = "pc/ota.rs"]
mod ota;
#[path = "pc/stream.rs"]
mod stream;
#[path = "pc/tray.rs"]
mod tray;
fn apply_capture_recovery(cfg: &mut Value) -> bool {
    if cfg["capture_guard"] != true && cfg["virtual_session_open"] != true {
        return false;
    }
    cfg["capture_guard"] = true.into();
    cfg["auto_connect"] = false.into();
    cfg["virtual_display"] = false.into();
    cfg["display"] = "".into();
    true
}

fn settings() -> Value {
    let mut val: Value = fs::read(config().join("settings.json"))
        .ok()
        .and_then(|d| serde_json::from_slice::<Value>(&d).ok())
        .filter(Value::is_object)
        .unwrap_or(json!({}));
    apply_capture_recovery(&mut val);
    if let Some(l) = arg("--lang") {
        val["language"] = l.into()
    }
    for (name, k) in [("--fps", "fps"), ("--bitrate", "bitrate_mbps")] {
        if let Some(n) = arg(name).and_then(|t| t.parse::<u32>().ok()) {
            val[k] = n.into()
        }
    }
    if flag("--mirror") {
        val["virtual_display"] = false.into()
    }
    val
}
fn address(t: &str) -> Option<SocketAddr> {
    t.parse()
        .ok()
        .or_else(|| format!("{t}:{PORT}").parse().ok())
}
fn run() -> Result<()> {
    if flag("--display-worker") {
        return win::worker();
    }
    fs::create_dir_all(config())?;
    if flag("--install-virtual-display") || flag("--remove-virtual-display") {
        let status = win::setup(flag("--install-virtual-display"))?;
        log_raw(&format!("RESULT {status}"));
        return Ok(());
    }
    if flag("--park-fresh-lab-vdd") {
        return win::vdd::park_lab();
    }
    if flag("--lab-vdd-cycles") {
        return win::vdd::cycles();
    }
    if flag("--lab-vdd-network-recovery") {
        return win::vdd::network_recovery();
    }
    if flag("--lab-vdd-crash-parent") {
        return win::vdd::crash_parent();
    }
    if flag("--lab-vdd-crash-recovery") {
        return win::vdd::crash_recovery();
    }
    if flag("--lab-wgc") {
        return win::vdd::primary_probe();
    }
    if flag("--list-vdd") {
        return win::vdd::list();
    }
    if flag("--list-displays") {
        for (i, d) in win::screens().iter().enumerate() {
            log_raw(&format!(
                "{i}: {} {}x{} @ {},{}",
                d.name, d.w, d.h, d.x, d.y
            ))
        }
        return Ok(());
    }
    if !stream::helper().is_file() {
        return Err("deckdisplay-video.exe missing".into());
    }
    log(&format!(
        "DeckDisplay {VERSION} windows-media-foundation {}",
        stream::helper().display()
    ));
    unsafe {
        use windows_sys::Win32::UI::HiDpi::*;
        if GetAwarenessFromDpiAwarenessContext(GetThreadDpiAwarenessContext())
            == DPI_AWARENESS_PER_MONITOR_AWARE
        {
            log("DPI awareness: per-monitor")
        }
    }
    if flag("--selftest") {
        return stream::selftest();
    }
    let cfg = settings();
    if flag("--headless") {
        if cfg["capture_guard"] == true && !flag("--mirror") {
            return Err("Virtual capture recovery pending. Choose a screen mode in DeckDisplay, or explicitly pass --mirror.".into());
        }
        let addr = arg("--connect")
            .and_then(|s| address(&s))
            .ok_or("invalid IP")?;
        return stream::start(addr, cfg, Default::default());
    }
    gui::run(cfg)
}
fn main() {
    if let Err(err) = run() {
        log(&format!("Error: {err}"));
        std::process::exit(12)
    }
}

#[cfg(test)]
mod capture_recovery_tests {
    use super::*;

    #[test]
    fn legacy_pending_capture_and_guard_both_disable_automatic_and_virtual_capture() {
        for key in ["capture_guard", "virtual_session_open"] {
            let mut cfg =
                json!({"auto_connect": true, "virtual_display": true, "display": "old monitor"});
            cfg[key] = true.into();
            assert!(apply_capture_recovery(&mut cfg));
            assert_eq!(cfg["capture_guard"], true);
            assert_eq!(cfg["auto_connect"], false);
            assert_eq!(cfg["virtual_display"], false);
            assert_eq!(cfg["display"], "");
            assert!(apply_capture_recovery(&mut cfg)); // stable on subsequent reads
        }
    }

    #[test]
    fn clean_capture_configuration_is_not_modified() {
        let before =
            json!({"auto_connect": true, "virtual_display": true, "virtual_session_open": false});
        let mut cfg = before.clone();
        assert!(!apply_capture_recovery(&mut cfg));
        assert_eq!(cfg, before);
    }
}
