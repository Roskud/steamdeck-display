use super::*;
#[path = "display_prefs.rs"]
pub mod display_prefs;
#[path = "vdd.rs"]
pub(super) mod vdd;
pub fn installed() -> bool {
    vdd::installed()
}
use std::{
    ptr::{null, null_mut},
    sync::{Mutex, atomic::AtomicU64},
    time::Instant,
};

static DISPLAY_GENERATION: AtomicU64 = AtomicU64::new(0);

pub(super) fn display_generation() -> u64 {
    DISPLAY_GENERATION.load(Ordering::Acquire)
}

pub(super) fn bump_display_generation() {
    DISPLAY_GENERATION.fetch_add(1, Ordering::AcqRel);
}
use windows_sys::Win32::{Foundation::*, Graphics::Gdi::*};
use winreg::{RegKey, enums::*};
#[derive(Clone, Debug, Default)]
pub struct Screen {
    pub id: usize,
    pub name: String,
    pub x: i32,
    pub y: i32,
    pub w: i32,
    pub h: i32,
    pub primary: bool,
    pub virtual_deck: bool,
}
pub fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain([0]).collect()
}
fn string(s: &[u16]) -> String {
    String::from_utf16_lossy(s.split(|v| *v == 0).next().unwrap())
}
pub fn screens() -> Vec<Screen> {
    unsafe extern "system" fn visit(m: HMONITOR, _: HDC, _: *mut RECT, ptr: isize) -> i32 {
        unsafe {
            let mut info = MONITORINFOEXW::default();
            info.monitorInfo.cbSize = size_of::<MONITORINFOEXW>() as u32;
            if GetMonitorInfoW(m, &mut info.monitorInfo) != 0 {
                let r = info.monitorInfo.rcMonitor;
                (*(ptr as *mut Vec<Screen>)).push(Screen {
                    id: m as usize,
                    name: string(&info.szDevice),
                    x: r.left,
                    y: r.top,
                    w: r.right - r.left,
                    h: r.bottom - r.top,
                    primary: info.monitorInfo.dwFlags & 1 != 0,
                    virtual_deck: false,
                });
            }
            1
        }
    }
    let mut v = vec![];
    unsafe {
        EnumDisplayMonitors(null_mut(), null(), Some(visit), &mut v as *mut _ as isize);
    }
    v
}
const DISPLAY_SETUP_TIMEOUT: Duration = Duration::from_secs(12);

pub(super) fn virtual_screen(
    before: &[Screen],
    display: &mut Display,
    state: &Signals,
) -> Result<Option<Screen>> {
    let deadline = Instant::now() + DISPLAY_SETUP_TIMEOUT;
    let mut reason = String::from("VDD activation timeout");
    while Instant::now() < deadline {
        if state.done.load(Ordering::Acquire) {
            return Ok(None);
        }
        display.progress()?;
        if display.activated.load(Ordering::Acquire) {
            match vdd::ready() {
                Ok(d) if !before.iter().any(|b| b.name == d.name) => return Ok(Some(d)),
                Ok(_) => reason = "VDD: existing source".into(),
                Err(e) => reason = e.to_string(),
            }
        }
        sleep_ms(100);
    }
    mark_virtual_failure(state);
    Err(reason.into())
}

pub fn worker() -> Result<()> {
    vdd::worker()
}
// The plug-in worker is only kept alive while its owning session advances.
const LEASE_TIMEOUT: Duration = Duration::from_secs(10);
const DISPLAY_STOP_BUDGET: Duration = Duration::from_secs(5);

enum Lease {
    Active(Instant),
    Expired,
    Closed,
}
impl Lease {
    fn alive(&mut self, now: Instant) -> bool {
        match self {
            Self::Active(last) if now.saturating_duration_since(*last) < LEASE_TIMEOUT => true,
            Self::Active(_) => {
                *self = Self::Expired;
                false
            }
            _ => false,
        }
    }

    fn refresh(&mut self, now: Instant) -> bool {
        if !self.alive(now) {
            return false;
        }
        *self = Self::Active(now);
        true
    }
}

fn mark_virtual_failure(state: &Signals) {
    state.virtual_failure.store(true, Ordering::Release);
    state.no_retry.store(true, Ordering::Release);
}

fn keep_display_alive(
    mut pipe: impl Write,
    lease: &Mutex<Lease>,
    state: &Signals,
    mut now: impl FnMut() -> Instant,
    mut pause: impl FnMut(),
) {
    loop {
        // Do not hold the lease mutex across potentially blocking pipe I/O.
        let alive = {
            let mut lease = lease.lock().unwrap();
            let alive = lease.alive(now());
            if matches!(*lease, Lease::Expired) {
                mark_virtual_failure(state);
            }
            alive
        };
        if !alive || pipe.write_all(&[1]).is_err() {
            break;
        }
        pause();
    }
    // EOF tells the helper to unplug, even if the session thread is stalled.
    drop(pipe);
}

fn supervise_quarantine(
    mut exited: impl FnMut() -> Option<bool>,
    mut pause: impl FnMut(),
    cleanup: impl FnOnce(),
) {
    loop {
        match exited() {
            Some(true) => break,
            Some(false) | None => pause(),
        }
    }
    cleanup();
}

pub(super) struct Display {
    activated: Arc<AtomicBool>,
    child: Child,
    lease: Arc<Mutex<Lease>>,
    state: Arc<Signals>,
}
impl Display {
    pub(super) fn quarantine_until_exit(self, mut encoder: Child) {
        log("Keeping virtual display and lease alive until quarantined capture exits");
        thread::spawn(move || {
            supervise_quarantine(
                || match encoder.try_wait() {
                    Ok(Some(_)) => Some(true),
                    Ok(None) => Some(false),
                    Err(error) => {
                        log(&format!(
                            "Cannot poll quarantined capture ({error}); keeping virtual display and lease alive"
                        ));
                        None
                    }
                },
                || thread::sleep(Duration::from_secs(1)),
                || {
                    drop(self);
                    if let Err(error) = vdd::park_if_orphaned("quarantined worker exit") {
                        log(&format!(
                            "VDD cleanup after quarantined capture exited failed: {error}"
                        ));
                    }
                },
            );
        });
    }

    pub(super) fn start(state: Arc<Signals>) -> Result<Self> {
        display_prefs::begin_activation_guard();
        let mut child = hidden(std::env::current_exe()?)
            .arg("--display-worker")
            .stdout(Stdio::piped())
            .stdin(Stdio::piped())
            .spawn()
            .inspect_err(|_| {
                display_prefs::end_activation_guard();
                mark_virtual_failure(&state);
            })?;
        let activated = Arc::new(AtomicBool::new(false));
        let signal = activated.clone();
        let mut out = child.stdout.take().unwrap();
        thread::spawn(move || {
            let mut msg = [0; 2];
            if out.read_exact(&mut msg).is_ok() && (msg == *b"1\n" || msg == *b"F\n") {
                display_prefs::note_activation_complete(msg == *b"F\n");
                signal.store(true, Ordering::Release)
            }
        });
        let pipe = child.stdin.take().unwrap();
        let lease = Arc::new(Mutex::new(Lease::Active(Instant::now())));
        let heartbeat = lease.clone();
        let signals = state.clone();
        thread::spawn(move || {
            keep_display_alive(pipe, &heartbeat, &signals, Instant::now, || sleep_ms(80));
        });
        Ok(Self {
            activated,
            child,
            lease,
            state,
        })
    }

    pub(super) fn progress(&mut self) -> Result<()> {
        if !self.lease.lock().unwrap().refresh(Instant::now()) {
            mark_virtual_failure(&self.state);
            return Err("Display lease expired; automatic reconnect stopped".into());
        }
        match self.child.try_wait() {
            Ok(None) => Ok(()),
            status => {
                mark_virtual_failure(&self.state);
                status?;
                Err("Display helper stopped; automatic reconnect stopped".into())
            }
        }
    }
}
impl Drop for Display {
    fn drop(&mut self) {
        {
            let mut lease = self.lease.lock().unwrap();
            lease.alive(Instant::now());
            if matches!(*lease, Lease::Expired) {
                mark_virtual_failure(&self.state);
            } else {
                *lease = Lease::Closed;
            }
        }
        let stopping = Instant::now();
        loop {
            if let Ok(Some(status)) = self.child.try_wait() {
                if !status.success() {
                    mark_virtual_failure(&self.state);
                    log("Display helper could not confirm a clean stop");
                    // Attempt orphan cleanup even if `activated` wasn't signaled yet
                    // (worker could exit after SetDisplayConfig but before writing its ack).
                    if let Err(error) = vdd::park_if_orphaned("helper loss") {
                        log(&format!("VDD cleanup after helper loss failed: {error}"));
                    }
                }
                display_prefs::end_activation_guard();
                return;
            }
            let time_left = DISPLAY_STOP_BUDGET.saturating_sub(stopping.elapsed());
            if time_left.is_zero() {
                break;
            }
            thread::sleep(time_left.min(Duration::from_millis(50)));
        }
        mark_virtual_failure(&self.state);
        log(&format!(
            "Display helper did not exit after {} ms; forcing stop and disabling automatic reconnect",
            DISPLAY_STOP_BUDGET.as_millis()
        ));
        let _ = self.child.kill();
        if let Err(error) = vdd::park_if_orphaned("forced helper stop") {
            log(&format!(
                "VDD cleanup after forced helper stop failed: {error}"
            ));
        }
        display_prefs::end_activation_guard();
        // Windows might not complete a process termination until pending driver I/O
        // returns. Never wait indefinitely for that on the stream supervisor.
    }
}

pub fn setup(install: bool) -> Result<&'static str> {
    let (key, _) = RegKey::predef(HKEY_LOCAL_MACHINE).create_subkey(r"SOFTWARE\DeckDisplay")?;
    const OWNER: &str = "MttVDDDevice";
    if install {
        if vdd::installed() {
            return Ok("present");
        }
        if vdd::any_device()? {
            return Err("An existing MttVDD device is not the single supported 26.12.3.103 target; leaving it unchanged".into());
        }
        let package = directory().join("drivers").join("vdd");
        let installed = vdd_setup::install_package(&package, false)?;
        key.set_value(OWNER, &installed.instance_id)?;
        for _ in 0..300 {
            if vdd::installed() {
                vdd::park()?;
                log(
                    "Verified pinned MttVDD package and SignPath Foundation Authenticode signatures",
                );
                return Ok(if installed.reboot {
                    "reboot"
                } else {
                    "installed"
                });
            }
            sleep_ms(100);
        }
        return Err(
            "MttVDD was installed but its dedicated target did not become available".into(),
        );
    }
    let Ok(instance) = key.get_value::<String, _>(OWNER) else {
        return Ok("not_ours");
    };
    vdd_setup::remove_device(&instance)?;
    vdd_setup::remove_owned_files(&directory().join("drivers").join("vdd"));
    key.delete_value(OWNER)?;
    Ok("removed")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn expired_display_lease_cannot_be_revived() {
        let start = Instant::now();
        let mut lease = Lease::Active(start);
        assert!(lease.alive(start + LEASE_TIMEOUT - Duration::from_millis(1)));
        assert!(!lease.alive(start + LEASE_TIMEOUT));
        assert!(!lease.refresh(start + LEASE_TIMEOUT + Duration::from_secs(1)));
        assert!(matches!(lease, Lease::Expired));
    }

    #[test]
    fn healthy_idle_loop_progress_keeps_display_lease_open() {
        let start = Instant::now();
        let mut lease = Lease::Active(start);
        for tick in 1..=60 {
            let now = start + Duration::from_secs(tick);
            assert!(lease.refresh(now));
            assert!(lease.alive(now));
        }
        lease = Lease::Closed;
        assert!(!lease.refresh(start + Duration::from_secs(61)));
    }

    #[test]
    fn stalled_owner_stops_keepalives_and_closes_pipe_without_retry() {
        struct TestPipe<'a> {
            writes: &'a std::cell::Cell<u32>,
            closed: &'a std::cell::Cell<bool>,
        }
        impl Write for TestPipe<'_> {
            fn write(&mut self, data: &[u8]) -> io::Result<usize> {
                assert_eq!(data, [1]);
                self.writes.set(self.writes.get() + 1);
                Ok(data.len())
            }
            fn flush(&mut self) -> io::Result<()> {
                Ok(())
            }
        }
        impl Drop for TestPipe<'_> {
            fn drop(&mut self) {
                self.closed.set(true);
            }
        }
        let start = Instant::now();
        let clock = std::cell::Cell::new(start);
        let writes = std::cell::Cell::new(0);
        let closed = std::cell::Cell::new(false);
        let lease = Mutex::new(Lease::Active(start));
        let state = Signals::default();
        keep_display_alive(
            TestPipe {
                writes: &writes,
                closed: &closed,
            },
            &lease,
            &state,
            || clock.get(),
            || clock.set(clock.get() + Duration::from_secs(2)),
        );
        assert_eq!(writes.get(), 5);
        assert!(closed.get());
        assert!(state.no_retry.load(Ordering::Acquire));
    }

    #[test]
    fn quarantine_cleanup_runs_only_after_confirmed_encoder_exit() {
        use std::cell::Cell;
        let probes = Cell::new(0);
        let pauses = Cell::new(0);
        let cleanups = Cell::new(0);
        supervise_quarantine(
            || {
                probes.set(probes.get() + 1);
                match probes.get() {
                    1 | 2 => Some(false),
                    3 => None,
                    _ => Some(true),
                }
            },
            || pauses.set(pauses.get() + 1),
            || cleanups.set(cleanups.get() + 1),
        );
        assert_eq!(probes.get(), 4);
        assert_eq!(pauses.get(), 3);
        assert_eq!(cleanups.get(), 1);
    }
}
