// MttVDD 26.12.3 has no per-output lifetime command. Lease a dedicated,
// explicitly selected, parked target. Never change the driver's global count.
use super::*;
use windows_sys::Win32::Devices::Display::*;
type PathInfo = DISPLAYCONFIG_PATH_INFO;
type Mode = DISPLAYCONFIG_MODE_INFO;
type Node = (i32, u32, u32);
fn node(a: LUID, id: u32) -> Node {
    (a.HighPart, a.LowPart, id)
}
fn source(p: &PathInfo) -> Node {
    node(p.sourceInfo.adapterId, p.sourceInfo.id)
}
fn target(p: &PathInfo) -> Node {
    node(p.targetInfo.adapterId, p.targetInfo.id)
}
fn active(p: &PathInfo) -> bool {
    p.flags & DISPLAYCONFIG_PATH_ACTIVE != 0
}
fn check(rc: i32, stage: &str) -> Result<()> {
    if rc != 0 {
        return Err(format!("VDD {stage}: {}", io::Error::from_raw_os_error(rc)).into());
    }
    Ok(())
}
fn topology() -> Result<(Vec<PathInfo>, Vec<Mode>)> {
    for _ in 0..4 {
        let (mut n, mut m) = (0, 0);
        check(
            unsafe { GetDisplayConfigBufferSizes(QDC_ALL_PATHS, &mut n, &mut m) } as i32,
            "discovery",
        )?;
        let mut paths = vec![PathInfo::default(); n as usize];
        let mut modes = vec![Mode::default(); m as usize];
        let rc = unsafe {
            QueryDisplayConfig(
                QDC_ALL_PATHS,
                &mut n,
                paths.as_mut_ptr(),
                &mut m,
                modes.as_mut_ptr(),
                null_mut(),
            )
        };
        if rc == ERROR_INSUFFICIENT_BUFFER {
            continue;
        }
        check(rc as i32, "discovery")?;
        paths.truncate(n as usize);
        modes.truncate(m as usize);
        return Ok((paths, modes));
    }
    Err("VDD discovery: unstable topology".into())
}
macro_rules! info {
    ($ty:ty,$kind:expr,$end:expr) => {{
        let mut v = <$ty>::default();
        v.header = DISPLAYCONFIG_DEVICE_INFO_HEADER {
            r#type: $kind,
            size: size_of::<$ty>() as u32,
            adapterId: $end.adapterId,
            id: $end.id,
        };
        check(
            unsafe { DisplayConfigGetDeviceInfo(&mut v.header) },
            "device identity",
        )?;
        v
    }};
}
fn identity(p: &PathInfo) -> Result<String> {
    let t = p.targetInfo;
    let a = info!(
        DISPLAYCONFIG_ADAPTER_NAME,
        DISPLAYCONFIG_DEVICE_INFO_GET_ADAPTER_NAME, t
    );
    let path = string(&a.adapterDevicePath).to_ascii_lowercase();
    let mut parts = path.strip_prefix(r"\\?\").ok_or("adapter path")?.split('#');
    let instance = parts.by_ref().take(3).collect::<Vec<_>>().join("\\");
    if !instance.starts_with("root\\") {
        return Err("not a root device".into());
    }
    let key = RegKey::predef(HKEY_LOCAL_MACHINE)
        .open_subkey(format!(r"SYSTEM\CurrentControlSet\Enum\{instance}"))?;
    let ids: Vec<String> = key.get_value("HardwareID")?;
    if !ids
        .iter()
        .any(|id| id.eq_ignore_ascii_case(r"Root\MttVDD") || id.eq_ignore_ascii_case("MttVDD"))
    {
        return Err("not MttVDD".into());
    }
    let driver: String = key.get_value("Driver")?;
    let class = RegKey::predef(HKEY_LOCAL_MACHINE)
        .open_subkey(format!(r"SYSTEM\CurrentControlSet\Control\Class\{driver}"))?;
    if class.get_value::<String, _>("DriverVersion")? != "26.12.3.103" {
        return Err("untested VDD version".into());
    }
    let name = info!(
        DISPLAYCONFIG_TARGET_DEVICE_NAME,
        DISPLAYCONFIG_DEVICE_INFO_GET_TARGET_NAME, t
    );
    let monitor = string(&name.monitorDevicePath);
    if monitor.is_empty() {
        return Err("missing monitor identity".into());
    }
    Ok(format!("{instance}|{}|{monitor}", name.connectorInstance))
}
pub(crate) fn list() -> Result<()> {
    for p in topology()?.0 {
        if let Ok(id) = identity(&p) {
            log(&format!(
                "DECKDISPLAY_VDD_TARGET={id} active={}",
                active(&p)
            ))
        }
    }
    Ok(())
}
fn selected(paths: &[PathInfo]) -> Result<PathInfo> {
    let requested = std::env::var("DECKDISPLAY_VDD_TARGET").ok();
    let mut found = paths.iter().filter(|p| {
        p.targetInfo.targetAvailable != 0
            && identity(p).is_ok_and(|id| requested.as_ref().is_none_or(|wanted| *wanted == id))
    });
    let p = *found.next().ok_or_else(|| {
        if requested.is_some() {
            "VDD discovery: selected monitor unavailable"
        } else {
            "VDD discovery: no compatible MttVDD 26.12.3.103 target"
        }
    })?;
    if found.next().is_some() || source(&p).0 != target(&p).0 || source(&p).1 != target(&p).1 {
        return Err("VDD discovery: multiple or ambiguous MttVDD targets".into());
    }
    Ok(p)
}
pub(super) fn installed() -> bool {
    topology().and_then(|(p, _)| selected(&p)).is_ok()
}
pub(super) fn any_device() -> Result<bool> {
    let lm = RegKey::predef(HKEY_LOCAL_MACHINE);
    let root = match lm.open_subkey(r"SYSTEM\CurrentControlSet\Enum\ROOT") {
        Ok(root) => root,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(false),
        Err(e) => return Err(e.into()),
    };
    for class in root.enum_keys() {
        let class = root.open_subkey(class?)?;
        for instance in class.enum_keys() {
            let device = class.open_subkey(instance?)?;
            let ids: Vec<String> = match device.get_value("HardwareID") {
                Ok(ids) => ids,
                Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
                Err(e) => return Err(e.into()),
            };
            if ids.iter().any(|id| {
                id.eq_ignore_ascii_case(r"Root\MttVDD") || id.eq_ignore_ascii_case("MttVDD")
            }) {
                return Ok(true);
            }
        }
    }
    Ok(false)
}
fn apply(paths: &[PathInfo], modes: &[Mode], stage: &str) -> Result<()> {
    if paths.is_empty() {
        return Err("VDD: refusing to remove last screen".into());
    }
    for action in [SDC_VALIDATE, SDC_APPLY] {
        check(
            unsafe {
                SetDisplayConfig(
                    paths.len() as _,
                    paths.as_ptr(),
                    modes.len() as _,
                    modes.as_ptr(),
                    SDC_USE_SUPPLIED_DISPLAY_CONFIG | action,
                )
            },
            stage,
        )?;
    }
    Ok(())
}
fn activate() -> Result<PathInfo> {
    let (mut paths, mut modes) = topology()?;
    let mut p = selected(&paths)?;
    paths.retain(active);
    if paths.is_empty()
        || paths
            .iter()
            .any(|a| target(a) == target(&p) || source(a) == source(&p))
    {
        return Err("VDD activation: target already in use or no primary".into());
    }
    let right = screens()
        .iter()
        .map(|d| d.x + d.w)
        .max()
        .filter(|x| *x > 0)
        .ok_or("VDD: no desktop")?;
    p.flags = DISPLAYCONFIG_PATH_ACTIVE;
    p.sourceInfo.Anonymous.modeInfoIdx = modes.len() as _;
    modes.push(Mode {
        infoType: DISPLAYCONFIG_MODE_INFO_TYPE_SOURCE,
        id: p.sourceInfo.id,
        adapterId: p.sourceInfo.adapterId,
        Anonymous: DISPLAYCONFIG_MODE_INFO_0 {
            sourceMode: DISPLAYCONFIG_SOURCE_MODE {
                width: 1280,
                height: 800,
                pixelFormat: DISPLAYCONFIG_PIXELFORMAT_32BPP,
                position: POINTL { x: right, y: 0 },
            },
        },
    });
    p.targetInfo.Anonymous.modeInfoIdx = u32::MAX;
    p.targetInfo.rotation = DISPLAYCONFIG_ROTATION_IDENTITY;
    p.targetInfo.scaling = DISPLAYCONFIG_SCALING_IDENTITY;
    p.targetInfo.refreshRate = DISPLAYCONFIG_RATIONAL {
        Numerator: 60,
        Denominator: 1,
    };
    p.targetInfo.scanLineOrdering = DISPLAYCONFIG_SCANLINE_ORDERING_PROGRESSIVE;
    paths.push(p);
    apply(&paths, &modes, "activation")?;
    Ok(p)
}
fn screen(p: &PathInfo) -> Result<Screen> {
    let name = info!(
        DISPLAYCONFIG_SOURCE_DEVICE_NAME,
        DISPLAYCONFIG_DEVICE_INFO_GET_SOURCE_NAME, p.sourceInfo
    );
    let device = string(&name.viewGdiDeviceName);
    screens()
        .into_iter()
        .find(|s| s.name == device && !s.primary && s.id != 0)
        .ok_or_else(|| "VDD: no secondary HMONITOR".into())
}
fn detach(owned: &PathInfo) -> Result<()> {
    let (mut paths, modes) = topology()?;
    let current = selected(&paths)?;
    if target(&current) != target(owned) || source(&current) != source(owned) {
        return Err("VDD cleanup: identity changed".into());
    }
    if !active(&current) {
        return Ok(());
    }
    screen(&current)?;
    paths.retain(|a| active(a) && target(a) != target(owned));
    apply(&paths, &modes, "cleanup")?;
    if active(&selected(&topology()?.0)?) {
        return Err("VDD cleanup: still active".into());
    }
    Ok(())
}
pub(crate) fn ready() -> Result<Screen> {
    let p = selected(&topology()?.0)?;
    if !active(&p) {
        return Err("VDD activation pending".into());
    }
    let color = info!(
        DISPLAYCONFIG_GET_ADVANCED_COLOR_INFO,
        DISPLAYCONFIG_DEVICE_INFO_GET_ADVANCED_COLOR_INFO, p.targetInfo
    );
    let mut d = screen(&p)?;
    let rate = p.targetInfo.refreshRate;
    if (d.w, d.h) != (1280, 800)
        || rate.Denominator == 0
        || rate.Denominator.checked_mul(60) != Some(rate.Numerator)
        || unsafe { color.Anonymous.value } & 2 != 0
    {
        return Err("VDD: expected 1280x800 60 Hz SDR".into());
    }
    d.virtual_deck = true;
    Ok(d)
}
pub(super) fn worker() -> Result<()> {
    use std::os::windows::io::{FromRawHandle, OwnedHandle};
    use windows_sys::Win32::System::Threading::CreateMutexW;
    let handle =
        unsafe { CreateMutexW(null(), 0, wide(r"Local\DeckDisplay.MttVDD.Lease").as_ptr()) };
    let error = unsafe { GetLastError() };
    if handle.is_null() {
        return Err(io::Error::from_raw_os_error(error as i32).into());
    }
    let _guard = unsafe { OwnedHandle::from_raw_handle(handle) };
    if error == ERROR_ALREADY_EXISTS {
        return Err("VDD: another lease is in progress".into());
    }
    let mut input = io::stdin().lock();
    let mut b = [0];
    input.read_exact(&mut b)?;
    if b != [1] {
        return Ok(());
    }
    let owned = activate()?;
    if io::stdout().write_all(b"1\n").is_ok() {
        while input.read_exact(&mut b).is_ok() && b == [1] {}
    }
    detach(&owned)
}

fn probe(d: &Screen) -> Result<()> {
    let mut child = hidden(stream::helper())
        .args([
            "monitor",
            &d.id.to_string(),
            "1280",
            "800",
            "60",
            "18000000",
            "1",
            &d.w.to_string(),
            &d.h.to_string(),
        ])
        .stdout(Stdio::piped())
        .spawn()?;
    let mut out = child.stdout.take().unwrap();
    let (tx, rx) = std::sync::mpsc::channel();
    thread::spawn(move || {
        if matches!(stream::packet(&mut out), Ok((0, _, _)))
            && matches!(stream::packet(&mut out), Ok((2, _, _)))
        {
            let _ = tx.send(());
        }
    });
    let result = rx.recv_timeout(Duration::from_secs(8));
    let _ = child.kill();
    if !stream::wait_for_encoder_exit(
        || matches!(child.try_wait(), Ok(Some(_))),
        Instant::now,
        thread::sleep,
    ) {
        return Err("WGC failed to exit".into());
    }
    result.map_err(|_| "WGC: no configuration and keyframe".into())
}
pub(crate) fn primary_probe() -> Result<()> {
    probe(
        &screens()
            .into_iter()
            .find(|d| d.primary)
            .ok_or("no primary")?,
    )
}
pub(crate) fn cycles() -> Result<()> {
    let paths = topology()?.0;
    let original = selected(&paths)?;
    if active(&original) {
        return Err("park the dedicated output first".into());
    }
    for i in 0..=30 {
        let before = screens();
        let state = Arc::new(Signals::default());
        let mut display = Display::start(state.clone())?;
        let d = virtual_screen(&before, &mut display, &state)?.ok_or("cancelled")?;
        if i > 0 {
            probe(&d)?
        }
        drop(display);
        let after = topology()?.0;
        if state.virtual_failure.load(Ordering::Acquire)
            || active(&selected(&after)?)
            || screens().len() != before.len()
        {
            return Err("VDD cleanup failed".into());
        }
        log(&format!("cycle {i} WGC={} cleanup verified", i > 0));
    }
    Ok(())
}

pub(crate) fn network_recovery() -> Result<()> {
    if std::env::var("RUNNER_ENVIRONMENT").as_deref() != Ok("github-hosted")
        || std::env::var("GITHUB_ACTIONS").as_deref() != Ok("true")
    {
        return Err("network recovery requires a hosted MttVDD lab".into());
    }
    let listener = std::net::TcpListener::bind("127.0.0.1:0")?;
    listener.set_nonblocking(true)?;
    let address = listener.local_addr()?;
    let state = Arc::new(Signals::default());
    state.allow_resume.store(true, Ordering::Release);
    let host_state = state.clone();
    let (done_tx, done_rx) = std::sync::mpsc::channel();
    thread::spawn(move || {
        let result = stream::start(
            address,
            json!({"virtual_display": true, "allow_input": false, "touch_mode": "off"}),
            host_state,
        );
        if let Err(error) = &result {
            log(&format!("network recovery host error: {error}"));
        }
        let _ = done_tx.send(result);
    });
    fn accept(listener: &std::net::TcpListener) -> Result<TcpStream> {
        let deadline = Instant::now() + Duration::from_secs(15);
        loop {
            match listener.accept() {
                Ok((socket, _)) => {
                    socket.set_nonblocking(false)?;
                    socket.set_read_timeout(Some(Duration::from_secs(15)))?;
                    socket.set_write_timeout(Some(Duration::from_secs(3)))?;
                    return Ok(socket);
                }
                Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                    if Instant::now() >= deadline {
                        return Err("timed out waiting for the host connection".into());
                    }
                    thread::sleep(Duration::from_millis(50));
                }
                Err(error) => return Err(error.into()),
            }
        }
    }
    fn greet_instance(socket: &mut TcpStream, instance: &str) -> Result<()> {
        let (kind, _, _) = recv(socket)?;
        if kind != DD_MSG_HELLO {
            return Err("missing host HELLO".into());
        }
        let hello = format!(
            "proto=1\nrole=client\nname=LabDeck\nversion={VERSION}\nmodel=Steam Deck\nwidth=1280\nheight=800\nrefresh=60\nlink=lab\ninstance={instance}\n"
        );
        send(socket, DD_MSG_HELLO, 0, hello.as_bytes())?;
        Ok(())
    }
    fn greet(socket: &mut TcpStream) -> Result<()> {
        greet_instance(socket, "vdd-network-recovery")
    }
    fn keyframe(socket: &mut TcpStream) -> Result<()> {
        for _ in 0..8 {
            let (kind, flags, _) = recv(socket)?;
            if kind == DD_MSG_VIDEO_FRAME && flags & 1 != 0 {
                return Ok(());
            }
        }
        Err("no keyframe after connection".into())
    }
    fn stop(socket: &mut TcpStream) -> Result<()> {
        send(socket, DD_MSG_BYE, 0, b"user")?;
        Ok(())
    }

    let mut first = accept(&listener)?;
    greet(&mut first).map_err(|error| format!("initial network greeting: {error}"))?;
    keyframe(&mut first).map_err(|error| format!("initial VDD keyframe: {error}"))?;
    drop(first);
    log("network link dropped after the first VDD keyframe");
    let mut resumed = accept(&listener)?;
    greet(&mut resumed).map_err(|error| format!("resumed network greeting: {error}"))?;
    keyframe(&mut resumed).map_err(|error| format!("resumed VDD keyframe: {error}"))?;
    stop(&mut resumed)?;
    drop(resumed);
    match done_rx.recv_timeout(Duration::from_secs(20)) {
        // Explicit Deck disconnect is expected; retry and cleanup state are not.
        Ok(result) => result?,
        Err(_) => return Err("host did not stop after network recovery".into()),
    }
    if state.retryable.load(Ordering::Acquire)
        || !state.no_retry.load(Ordering::Acquire)
        || state.virtual_failure.load(Ordering::Acquire)
        || active(&selected(&topology()?.0)?)
    {
        return Err("network recovery left a retry or active VDD target".into());
    }
    log("network reconnect keyframe and VDD cleanup verified");

    // Restart as soon as the prior host has confirmed cleanup. No arbitrary
    // settling delay: encoder and display ownership must already be released.
    let restarted_state = Arc::new(Signals::default());
    let host_state = restarted_state.clone();
    let (restarted_tx, restarted_rx) = std::sync::mpsc::channel();
    thread::spawn(move || {
        let result = stream::start(
            address,
            json!({"virtual_display": true, "allow_input": false, "touch_mode": "off"}),
            host_state,
        );
        if let Err(error) = &result {
            log(&format!("rapid restart host error: {error}"));
        }
        let _ = restarted_tx.send(result);
    });
    let mut restarted = accept(&listener)?;
    greet(&mut restarted).map_err(|error| format!("rapid restart greeting: {error}"))?;
    keyframe(&mut restarted).map_err(|error| format!("rapid restart VDD keyframe: {error}"))?;
    stop(&mut restarted)?;
    drop(restarted);
    match restarted_rx.recv_timeout(Duration::from_secs(20)) {
        Ok(result) => result?,
        Err(_) => return Err("host did not stop after rapid restart".into()),
    }
    if restarted_state.retryable.load(Ordering::Acquire)
        || !restarted_state.no_retry.load(Ordering::Acquire)
        || restarted_state.virtual_failure.load(Ordering::Acquire)
        || active(&selected(&topology()?.0)?)
    {
        return Err("rapid restart left a retry or active VDD target".into());
    }
    log("network reconnect, rapid restart and VDD cleanup verified");

    // A retained desktop belongs only to the original Deck instance. A new
    // instance must fence reconnects and still release the dedicated target.
    let identity_state = Arc::new(Signals::default());
    identity_state.allow_resume.store(true, Ordering::Release);
    let host_state = identity_state.clone();
    let (identity_tx, identity_rx) = std::sync::mpsc::channel();
    thread::spawn(move || {
        let result = stream::start(
            address,
            json!({"virtual_display": true, "allow_input": false, "touch_mode": "off"}),
            host_state,
        );
        let _ = identity_tx.send(result);
    });
    let mut identity_first = accept(&listener)?;
    greet(&mut identity_first).map_err(|error| format!("identity session greeting: {error}"))?;
    keyframe(&mut identity_first)
        .map_err(|error| format!("identity session VDD keyframe: {error}"))?;
    drop(identity_first);
    let mut changed = accept(&listener)?;
    greet_instance(&mut changed, "vdd-different-deck")
        .map_err(|error| format!("changed Deck greeting: {error}"))?;
    match identity_rx.recv_timeout(Duration::from_secs(20)) {
        Ok(result) => result?,
        Err(_) => return Err("host did not reject the changed Deck identity".into()),
    }
    drop(changed);
    if !identity_state.retryable.load(Ordering::Acquire)
        || !identity_state.no_retry.load(Ordering::Acquire)
        || identity_state.virtual_failure.load(Ordering::Acquire)
        || active(&selected(&topology()?.0)?)
    {
        return Err(
            "changed Deck identity left an invalid retry state or active VDD target".into(),
        );
    }
    log("changed Deck identity rejected and VDD cleanup verified");

    // Expire the retained-display window with no listener to reconnect to.
    // EOF may use the ordinary clean-shutdown path; display ownership must
    // still be released and the lost link must remain visible in the state.
    let expired_state = Arc::new(Signals::default());
    expired_state.allow_resume.store(true, Ordering::Release);
    let host_state = expired_state.clone();
    let (expired_tx, expired_rx) = std::sync::mpsc::channel();
    thread::spawn(move || {
        let result = stream::start(
            address,
            json!({"virtual_display": true, "allow_input": false, "touch_mode": "off"}),
            host_state,
        );
        let _ = expired_tx.send(result);
    });
    let mut expired = accept(&listener)?;
    greet(&mut expired).map_err(|error| format!("expiring session greeting: {error}"))?;
    keyframe(&mut expired).map_err(|error| format!("expiring session VDD keyframe: {error}"))?;
    drop(expired);
    drop(listener);
    match expired_rx.recv_timeout(Duration::from_secs(20)) {
        Ok(result) => {
            if let Err(error) = result {
                log(&format!(
                    "expired network session transport result: {error}"
                ));
            }
        }
        Err(_) => return Err("host did not stop after the reconnect window expired".into()),
    }
    if !expired_state.retryable.load(Ordering::Acquire)
        || expired_state.no_retry.load(Ordering::Acquire)
        || expired_state.virtual_failure.load(Ordering::Acquire)
        || active(&selected(&topology()?.0)?)
    {
        return Err("expired reconnect left an invalid retry state or active VDD target".into());
    }
    log("expired reconnect window and VDD cleanup verified");
    Ok(())
}

pub(crate) fn crash_parent() -> Result<()> {
    if std::env::var("RUNNER_ENVIRONMENT").as_deref() != Ok("github-hosted")
        || std::env::var("GITHUB_ACTIONS").as_deref() != Ok("true")
    {
        return Err("crash parent requires a hosted MttVDD lab".into());
    }
    let before = screens();
    let state = Arc::new(Signals::default());
    let mut display = Display::start(state.clone())?;
    let screen = virtual_screen(&before, &mut display, &state)?.ok_or("cancelled")?;
    ready()?;
    log(&format!("crash parent activated HMONITOR {}", screen.id));
    let mut out = io::stdout().lock();
    out.write_all(b"ready\n")?;
    out.flush()?;
    thread::sleep(Duration::from_secs(120));
    Ok(())
}

pub(crate) fn crash_recovery() -> Result<()> {
    if std::env::var("RUNNER_ENVIRONMENT").as_deref() != Ok("github-hosted")
        || std::env::var("GITHUB_ACTIONS").as_deref() != Ok("true")
    {
        return Err("crash recovery requires a hosted MttVDD lab".into());
    }
    let original = selected(&topology()?.0)?;
    if active(&original) {
        return Err("park the dedicated output first".into());
    }
    for attempt in 1..=3 {
        let before = screens();
        let mut child = hidden(std::env::current_exe()?)
            .arg("--lab-vdd-crash-parent")
            .stdout(Stdio::piped())
            .spawn()?;
        let mut out = child.stdout.take().unwrap();
        let (tx, rx) = std::sync::mpsc::channel();
        thread::spawn(move || {
            use io::BufRead;
            let mut line = String::new();
            if io::BufReader::new(&mut out).read_line(&mut line).is_ok() {
                let _ = tx.send(line);
            }
        });
        match rx.recv_timeout(Duration::from_secs(15)) {
            Ok(line) if line == "ready\n" => (),
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!("crash parent did not activate on attempt {attempt}").into());
            }
        }
        if !active(&selected(&topology()?.0)?) {
            let _ = child.kill();
            let _ = child.wait();
            return Err("crash parent did not own an active target".into());
        }
        child.kill()?;
        child.wait()?;
        let mut cleaned = false;
        for _ in 0..100 {
            if !active(&selected(&topology()?.0)?) {
                cleaned = true;
                break;
            }
            thread::sleep(Duration::from_millis(50));
        }
        if !cleaned || screens().len() != before.len() {
            return Err(format!("VDD crash cleanup failed on attempt {attempt}").into());
        }
        log(&format!("crash cleanup attempt {attempt} verified"));
    }
    Ok(())
}

pub(super) fn park() -> Result<()> {
    let p = selected(&topology()?.0)?;
    if active(&p) {
        detach(&p)?;
    }
    Ok(())
}

// Called exclusively by the disposable lab workflow after fresh provisioning.
pub(crate) fn park_lab() -> Result<()> {
    if std::env::var("RUNNER_ENVIRONMENT").as_deref() != Ok("github-hosted")
        || std::env::var("GITHUB_ACTIONS").as_deref() != Ok("true")
    {
        return Err("initial parking requires a hosted lab".into());
    }
    park()
}
