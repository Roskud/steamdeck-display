use super::*;
#[path = "vdd.rs"]
pub(super) mod vdd;
pub(super) fn rollback() -> bool {
    std::env::var("DECKDISPLAY_DRIVER").as_deref() == Ok("parsec")
}
pub fn installed() -> bool {
    if rollback() {
        parsec_installed()
    } else {
        vdd::installed()
    }
}
use sha2::{Digest, Sha256};
use std::{
    collections::HashSet,
    ptr::{null, null_mut},
    sync::Mutex,
    time::Instant,
};
use windows_sys::{
    Win32::{
        Devices::DeviceAndDriverInstallation::*, Foundation::*, Graphics::Gdi::*,
        Storage::FileSystem::*, System::IO::*,
    },
    core::GUID,
};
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
                let mut d = DISPLAY_DEVICEW::default();
                d.cb = size_of::<DISPLAY_DEVICEW>() as u32;
                let mut parsec = false;
                for index in 0..64 {
                    if EnumDisplayDevicesW(null(), index, &mut d, 0) == 0 {
                        break;
                    }
                    if string(&d.DeviceName) == string(&info.szDevice) {
                        parsec = string(&d.DeviceString).to_lowercase().contains("parsec");
                        break;
                    }
                }
                if EnumDisplayDevicesW(info.szDevice.as_ptr(), 0, &mut d, 0) != 0 {
                    parsec |= string(&d.DeviceString).to_lowercase().contains("parsec")
                }
                (*(ptr as *mut Vec<Screen>)).push(Screen {
                    id: m as usize,
                    name: string(&info.szDevice),
                    x: r.left,
                    y: r.top,
                    w: r.right - r.left,
                    h: r.bottom - r.top,
                    primary: info.monitorInfo.dwFlags & 1 != 0,
                    virtual_deck: parsec,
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
    if !rollback() {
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
        return Err(reason.into());
    }
    let mut attempted = HashSet::new();
    while Instant::now() < deadline {
        if state.done.load(Ordering::Acquire) {
            return Ok(None);
        }
        display.progress()?;
        if let Some(d) = screens()
            .into_iter()
            .find(|d| d.virtual_deck && !d.primary && !before.iter().any(|b| b.name == d.name))
        {
            if state.done.load(Ordering::Acquire) {
                return Ok(None);
            }
            display.progress()?;
            let name = wide(&d.name);
            let mut m = DEVMODEW::default();
            m.dmSize = size_of::<DEVMODEW>() as u16;
            if unsafe { EnumDisplaySettingsW(name.as_ptr(), ENUM_CURRENT_SETTINGS, &mut m) } != 0 {
                if state.done.load(Ordering::Acquire) {
                    return Ok(None);
                }
                display.progress()?;
                if (m.dmPelsWidth, m.dmPelsHeight, m.dmDisplayFrequency) == (1280, 800, 60) {
                    sleep_ms(350);
                    if state.done.load(Ordering::Acquire) {
                        return Ok(None);
                    }
                    display.progress()?;
                    if let Some(new) = screens()
                        .into_iter()
                        .find(|s| s.name == d.name && s.w == 1280 && s.h == 800)
                    {
                        if state.done.load(Ordering::Acquire) {
                            return Ok(None);
                        }
                        display.progress()?;
                        return Ok(Some(new));
                    }
                } else if attempted.insert(d.name) {
                    m.dmFields = DM_PELSWIDTH | DM_PELSHEIGHT | DM_DISPLAYFREQUENCY;
                    m.dmPelsWidth = 1280;
                    m.dmPelsHeight = 800;
                    m.dmDisplayFrequency = 60;
                    let result = unsafe {
                        ChangeDisplaySettingsExW(name.as_ptr(), &m, null_mut(), 0, null())
                    };
                    if result != 0 {
                        log(&format!("mode change: {result}"));
                        mark_virtual_failure(state);
                        return Err("Parsec rejected the 1280x800 display mode".into());
                    }
                    sleep_ms(350);
                }
            }
        }
        sleep_ms(150);
    }
    mark_virtual_failure(state);
    Err("Parsec 1280x800 unavailable".into())
}

fn adapter() -> Result<HANDLE> {
    unsafe {
        let guid = GUID::from_u128(0x00b41627_04c4_429e_a26e_0265cf50c8fa);
        let set = SetupDiGetClassDevsW(
            &guid,
            null(),
            null_mut(),
            DIGCF_PRESENT | DIGCF_DEVICEINTERFACE,
        );
        if set as isize == -1 {
            return Err(io::Error::last_os_error().into());
        }
        let mut data = SP_DEVICE_INTERFACE_DATA::default();
        data.cbSize = size_of::<SP_DEVICE_INTERFACE_DATA>() as u32;
        let mut found = INVALID_HANDLE_VALUE;
        for i in 0..32 {
            if SetupDiEnumDeviceInterfaces(set, null(), &guid, i, &mut data) == 0 {
                break;
            }
            let mut buf = [0u32; 1024];
            buf[0] = size_of::<SP_DEVICE_INTERFACE_DETAIL_DATA_W>() as u32;
            if SetupDiGetDeviceInterfaceDetailW(
                set,
                &data,
                buf.as_mut_ptr().cast(),
                4096,
                null_mut(),
                null_mut(),
            ) == 0
            {
                continue;
            }
            found = CreateFileW(
                buf.as_ptr().add(1).cast(),
                GENERIC_READ | GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                null(),
                OPEN_EXISTING,
                FILE_ATTRIBUTE_NORMAL,
                null_mut(),
            );
            if found != INVALID_HANDLE_VALUE {
                break;
            }
        }
        SetupDiDestroyDeviceInfoList(set);
        if found == INVALID_HANDLE_VALUE {
            return Err("Parsec driver unavailable".into());
        }
        Ok(found)
    }
}
pub fn worker() -> Result<()> {
    if !rollback() {
        return vdd::worker();
    }
    let h = adapter()?;
    let ctl = |code: u32, index: u16| -> io::Result<u32> {
        let mut data = [0u8; 32];
        data[..2].copy_from_slice(&index.to_be_bytes());
        let mut out = 0u32;
        let mut len = 0;
        if unsafe {
            DeviceIoControl(
                h,
                code,
                data.as_ptr().cast(),
                32,
                (&mut out as *mut u32).cast(),
                4,
                &mut len,
                null_mut(),
            )
        } == 0
        {
            return Err(io::Error::last_os_error());
        }
        Ok(out)
    };
    let index = u16::try_from(ctl(0x22e004, 0)?)?;
    let mut b = [0];
    let mut stdin = io::stdin().lock();
    // Consume a lease byte before touching the adapter. On EOF the owner is
    // already stopping; do not let an extra periodic heartbeat delay unplug.
    while stdin.read_exact(&mut b).is_ok() && b[0] == 1 && ctl(0x22a00c, 0).is_ok() {}
    let stopped = Instant::now();
    log("Parsec display worker: unplug requested");
    let unplug = ctl(0x22a008, index);
    log(&format!(
        "Parsec display worker: unplug returned after {} ms ({})",
        stopped.elapsed().as_millis(),
        if unplug.is_ok() { "ok" } else { "failed" }
    ));
    if unplug.is_ok() {
        // Preserve the driver's existing post-remove update; it is distinct
        // from the periodic heartbeat stopped by closing the lease.
        log("Parsec display worker: post-unplug update requested");
        let update = ctl(0x22a00c, 0);
        log(&format!(
            "Parsec display worker: post-unplug update returned after {} ms ({})",
            stopped.elapsed().as_millis(),
            if update.is_ok() { "ok" } else { "failed" }
        ));
    }
    let close_result = unsafe { CloseHandle(h) };
    log(&format!(
        "Parsec display worker: adapter handle closed after {} ms ({})",
        stopped.elapsed().as_millis(),
        if close_result != 0 { "ok" } else { "failed" }
    ));
    unplug?;
    if close_result == 0 {
        return Err("Parsec adapter handle did not close cleanly".into());
    }
    Ok(())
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

pub(super) struct Display {
    activated: Arc<AtomicBool>,
    child: Child,
    lease: Arc<Mutex<Lease>>,
    state: Arc<Signals>,
}
impl Display {
    pub(super) fn start(state: Arc<Signals>) -> Result<Self> {
        let mut child = hidden(std::env::current_exe()?)
            .arg("--display-worker")
            .stdout(Stdio::piped())
            .stdin(Stdio::piped())
            .spawn()
            .inspect_err(|_| mark_virtual_failure(&state))?;
        let activated = Arc::new(AtomicBool::new(false));
        if !rollback() {
            let signal = activated.clone();
            let mut out = child.stdout.take().unwrap();
            thread::spawn(move || {
                let mut msg = [0; 2];
                if out.read_exact(&mut msg).is_ok() && msg == *b"1\n" {
                    signal.store(true, Ordering::Release)
                }
            });
        }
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
                }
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
        // Windows might not complete a process termination until pending driver I/O
        // returns. Never wait indefinitely for that on the stream supervisor.
    }
}

fn checked(name: &str, digest: &str, args: &[&str]) -> Result<()> {
    let exe = directory().join("drivers").join(name);
    if format!("{:X}", Sha256::digest(std::fs::read(&exe)?)) != digest {
        return Err("driver hash mismatch".into());
    }
    if !matches!(hidden(exe).args(args).status()?.code(), Some(0 | 3010)) {
        return Err("driver installer failed".into());
    }
    Ok(())
}
pub fn parsec_installed() -> bool {
    let lm = RegKey::predef(HKEY_LOCAL_MACHINE);
    [KEY_WOW64_32KEY, KEY_WOW64_64KEY].iter().any(|f| {
        lm.open_subkey_with_flags(
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\ParsecVDD",
            KEY_READ | f,
        )
        .is_ok()
    })
}
pub fn setup(install: bool) -> Result<&'static str> {
    let (key, _) = RegKey::predef(HKEY_LOCAL_MACHINE).create_subkey(r"SOFTWARE\DeckDisplay")?;
    let has = |s: &str| key.get_value::<u32, _>(s).unwrap_or_default() != 0;
    if !rollback() && !(install && flag("--parsec-rollback")) {
        return if install {
            Err("VDD requires explicit lab provisioning".into())
        } else {
            Ok("preserved")
        };
    }
    let k = "ParsecVirtualDisplay";
    if install {
        if parsec_installed() {
            return Ok("present");
        }
        checked(
            "parsec-vdd-0.45.0.0.exe",
            "E23332448FDAF5AA017CB308DB5EF6855FAC526A7DED05D80C039404126D5362",
            &["/S"],
        )?;
        if !parsec_installed() {
            return Err("Parsec installation failed".into());
        }
        log("Verified pinned package signed by Parsec Cloud");
        key.set_value(k, &1u32)?;
        Ok("installed")
    } else {
        if !has(k) {
            return Ok("not_ours");
        }
        if parsec_installed() {
            let path = PathBuf::from(std::env::var_os("ProgramFiles").ok_or("ProgramFiles")?)
                .join(r"Parsec Virtual Display Driver\uninstall.exe");
            hidden(path).arg("/S").status()?;
            for _ in 0..100 {
                if !parsec_installed() {
                    break;
                }
                sleep_ms(200)
            }
            if parsec_installed() {
                return Err("Parsec uninstall failed".into());
            }
        }
        key.delete_value(k)?;
        Ok("removed")
    }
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
}
