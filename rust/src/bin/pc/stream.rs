use super::*;
use std::{
    sync::{
        Condvar, Mutex,
        mpsc::{RecvTimeoutError, sync_channel},
    },
    time::Instant,
};
use windows_sys::Win32::System::Power::*;
struct Awake;
impl Drop for Awake {
    fn drop(&mut self) {
        unsafe {
            SetThreadExecutionState(ES_CONTINUOUS);
        }
    }
}
const ENCODER_STOP_BUDGET: Duration = Duration::from_millis(1500);
const ENCODER_STOP_POLL: Duration = Duration::from_millis(25);
const ENCODER_HEALTH_TIMEOUT: Duration = Duration::from_secs(4);
const ENCODER_STAGE_TIMEOUT_MS: u32 = 4000;
const WGC_STAGE_TIMEOUT_MS: u16 = 5000;
const WGC_RECOVERY_TIMEOUT_MS: u16 = 10000;
const WGC_TEARDOWN_TIMEOUT_MS: u16 = 5000;
const WGC_STARVED_TIMEOUT_MS: u16 = 1000;
const ENCODER_MAX_RECOVERY: u32 = 3;
const RESOURCE_EXIT_CODE: i32 = 41;
const MODE_EXIT_CODE: i32 = 42;
const ENCODER_STILL_RUNNING: &str = "The previous capture worker is still stopping. Wait and reconnect manually; if it stays stuck, restart Windows.";
// Held by the stream supervisor before attaching a virtual display until it
// is detached. An unconfirmed worker remains here across session attempts.
static ENCODER_SLOT: Mutex<Option<Child>> = Mutex::new(None);

fn encoder_ready<T>(slot: &mut Option<T>, mut exited: impl FnMut(&mut T) -> bool) -> bool {
    if let Some(worker) = slot.as_mut() {
        if !exited(worker) {
            return false;
        }
        *slot = None;
    }
    true
}

pub(super) fn wait_for_encoder_exit(
    mut exited: impl FnMut() -> bool,
    mut now: impl FnMut() -> Instant,
    mut pause: impl FnMut(Duration),
) -> bool {
    let deadline = now() + ENCODER_STOP_BUDGET;
    loop {
        if exited() {
            return true;
        }
        let remaining = deadline.saturating_duration_since(now());
        if remaining.is_zero() {
            return false;
        }
        pause(remaining.min(ENCODER_STOP_POLL));
    }
}

struct Encoder<'a> {
    child: Option<Child>,
    quarantine: &'a mut Option<Child>,
    state: &'a Signals,
}
impl Drop for Encoder<'_> {
    fn drop(&mut self) {
        let Some(mut child) = self.child.take() else {
            return;
        };
        if matches!(child.try_wait(), Ok(Some(_))) {
            return;
        }
        // Windows can accept termination while pending driver I/O still
        // prevents exit. Only a confirmed exit permits another capture worker.
        let _ = child.kill();
        if !wait_for_encoder_exit(
            || matches!(child.try_wait(), Ok(Some(_))),
            Instant::now,
            thread::sleep,
        ) {
            *self.quarantine = Some(child);
            self.state.no_retry.store(true, Ordering::Release);
            log(ENCODER_STILL_RUNNING);
        }
    }
}
struct Link(TcpStream);
impl Drop for Link {
    fn drop(&mut self) {
        let _ = self.0.shutdown(Shutdown::Both);
    }
}
pub fn helper() -> PathBuf {
    directory().join("deckdisplay-video.exe")
}
pub(super) fn packet_into(input: &mut impl Read, data: &mut Vec<u8>) -> io::Result<(u8, u32)> {
    let mut h = [0; 9];
    input.read_exact(&mut h)?;
    let n = le32(&h[5..]) as usize;
    if n > 8388592 || n == 0 || h[0] > 3 || h[0] == 3 && n != 32 {
        return Err(io::Error::other("invalid encoder packet"));
    }
    // Reserve room for both protocol headers. Send each video frame in one write.
    let prefix = if matches!(h[0], 1 | 2) { 24 } else { 0 };
    data.resize(n + prefix, 0);
    input.read_exact(&mut data[prefix..])?;
    Ok((h[0], le32(&h[1..])))
}

pub(super) fn packet(input: &mut impl Read) -> io::Result<(u8, u32, Vec<u8>)> {
    let mut data = Vec::new();
    let (kind, ts) = packet_into(input, &mut data)?;
    Ok((kind, ts, data))
}
pub fn selftest() -> Result<()> {
    let out = hidden(helper())
        .args([
            "test", "0", "320", "200", "30", "3000000", "1", "320", "200",
        ])
        .output()?;
    if !out.status.success() {
        return Err(String::from_utf8_lossy(&out.stderr).into_owned().into());
    }
    let mut buf = out.stdout.as_slice();
    if packet(&mut buf)?.0 != 0 || packet(&mut buf)?.0 != 2 {
        return Err("no H264 header or IDR".into());
    }
    for _ in 1..60 {
        packet(&mut buf)?;
    }
    if win::screens().is_empty() {
        return Err("no screen".into());
    }
    log_raw("RESULT PASS");
    Ok(())
}
const CANCEL_POLL: Duration = Duration::from_millis(200);
const CONNECT_TIMEOUT: Duration = Duration::from_secs(3);
const HELLO_TIMEOUT: Duration = Duration::from_secs(8);
const FIRST_FRAME_TIMEOUT: Duration = Duration::from_secs(8);
const RESUME_WINDOW: Duration = Duration::from_secs(6);

struct FirstFrame {
    deadline: Instant,
    sent: bool,
}
impl FirstFrame {
    fn new(now: Instant) -> Self {
        Self {
            deadline: now + FIRST_FRAME_TIMEOUT,
            sent: false,
        }
    }

    fn expired(&self, now: Instant) -> bool {
        !self.sent && now >= self.deadline
    }
}

#[derive(Clone, Copy, Debug, PartialEq)]
struct EncoderHealth {
    captured: u64,
    converted: u64,
    encoded: u64,
    stage: u8,
    stage_ms: u32,
    wgc_stage: u8,
    wgc_stage_ms: u16,
}
fn encoder_health(data: &[u8]) -> Option<EncoderHealth> {
    let word =
        |at| -> Option<u64> { Some(u64::from_le_bytes(data.get(at..at + 8)?.try_into().ok()?)) };
    (data.len() == 32).then(|| EncoderHealth {
        captured: word(0).unwrap_or(0),
        converted: word(8).unwrap_or(0),
        encoded: word(16).unwrap_or(0),
        stage: data[24],
        stage_ms: u32::from_le_bytes(data[28..32].try_into().unwrap()),
        wgc_stage: data[25],
        wgc_stage_ms: u16::from_le_bytes(data[26..28].try_into().unwrap()),
    })
}

fn wgc_stall_reason(health: EncoderHealth) -> Option<String> {
    let (name, limit) = match health.wgc_stage {
        1 => (
            "WGC frame acquisition or frame-pool recreation",
            WGC_STAGE_TIMEOUT_MS,
        ),
        2 => ("WGC CopyResource/readback stage", WGC_STAGE_TIMEOUT_MS),
        3 => (
            "WGC/D3D11 recovery produced no new frame",
            WGC_RECOVERY_TIMEOUT_MS,
        ),
        4 => ("WGC capture teardown", WGC_TEARDOWN_TIMEOUT_MS),
        5 => (
            "WGC starved frames while desktop pixels changed",
            WGC_STARVED_TIMEOUT_MS,
        ),
        _ => return None,
    };
    (health.wgc_stage_ms >= limit).then(|| {
        format!(
            "{name} exceeded {limit} ms (captured={}, converted={}, encoded={})",
            health.captured, health.converted, health.encoded
        )
    })
}

fn recover_helper(state: &Signals, count: &mut u32, reason: &str) -> Result<()> {
    *count += 1;
    state.retryable.store(true, Ordering::Release);
    log(&format!(
        "Capture helper recovery {}/{}: {}",
        *count, ENCODER_MAX_RECOVERY, reason
    ));
    if *count > ENCODER_MAX_RECOVERY {
        state.no_retry.store(true, Ordering::Release);
        return Err("Capture helper repeatedly stopped; automatic recovery disabled".into());
    }
    thread::sleep(Duration::from_millis(250));
    Ok(())
}

fn resource_backoff_ms(count: u32) -> u64 {
    let shift = count.saturating_sub(1).min(4);
    (250u64 << shift).min(4000)
}

fn note_resource_recovery(state: &Signals, count: &mut u32, reason: &str) -> u64 {
    *count += 1;
    let delay = resource_backoff_ms(*count);
    state.retryable.store(true, Ordering::Release);
    log(&format!(
        "Capture resource recovery {}: {reason}; retrying in {delay} ms",
        *count
    ));
    delay
}

fn recover_resource_helper(state: &Signals, count: &mut u32, reason: &str) {
    let delay = note_resource_recovery(state, count, reason);
    thread::sleep(Duration::from_millis(delay));
}

fn child_exit_code(child: &mut Child) -> Option<i32> {
    for _ in 0..10 {
        match child.try_wait() {
            Ok(Some(status)) => return status.code(),
            Ok(None) => thread::sleep(Duration::from_millis(10)),
            Err(_) => return None,
        }
    }
    None
}

fn video_dimensions(screen: &win::Screen) -> (u16, u16) {
    let scale = (1280. / screen.w as f64).min(800. / screen.h as f64);
    (
        (screen.w as f64 * scale).round() as u16 & !1,
        (screen.h as f64 * scale).round() as u16 & !1,
    )
}

fn updated_mirror_screen(current: &win::Screen, screens: &[win::Screen]) -> Option<win::Screen> {
    screens
        .iter()
        .find(|screen| screen.name == current.name && !screen.virtual_deck)
        .filter(|screen| screen.w > 0 && screen.h > 0)
        .cloned()
}

pub(super) fn retry_bye(reason: &str) -> bool {
    !matches!(reason, "user" | "protocol")
}

fn canceled() -> io::Error {
    io::Error::other("connection canceled")
}

fn timeout(what: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::TimedOut, what)
}

fn soft_timeout(err: &io::Error) -> bool {
    matches!(
        err.kind(),
        io::ErrorKind::TimedOut | io::ErrorKind::WouldBlock
    )
}

fn connect_until(addr: SocketAddr, state: &Signals) -> io::Result<TcpStream> {
    if state.done.load(Ordering::Acquire) {
        return Err(canceled());
    }
    // A single attempt preserves the 3 s TCP deadline on routes with slow SYN delivery.
    TcpStream::connect_timeout(&addr, CONNECT_TIMEOUT)
}

fn read_until(
    stream: &mut TcpStream,
    mut buffer: &mut [u8],
    state: &Signals,
    deadline: Instant,
    resuming: bool,
) -> io::Result<()> {
    while !buffer.is_empty() {
        if state.done.load(Ordering::Acquire)
            || (resuming && !state.allow_resume.load(Ordering::Acquire))
        {
            return Err(canceled());
        }
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err(timeout("Deck greeting timed out"));
        }
        stream.set_read_timeout(Some(remaining.min(CANCEL_POLL)))?;
        match stream.read(buffer) {
            Ok(0) => return Err(io::ErrorKind::UnexpectedEof.into()),
            Ok(n) => buffer = &mut buffer[n..],
            Err(e) if soft_timeout(&e) || e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(e),
        }
    }
    Ok(())
}

fn read_greeting(
    s: &mut TcpStream,
    state: &Signals,
    deadline: Instant,
    resuming: bool,
) -> io::Result<(u8, Vec<u8>)> {
    let mut header = [0; DD_HEADER_SIZE];
    read_until(s, &mut header, state, deadline, resuming)?;
    let len = le32(&header) as usize;
    if !matches!(header[4], DD_MSG_HELLO | DD_MSG_BYE) || len > 8388608 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "invalid Deck greeting",
        ));
    }
    let mut body = vec![0; len];
    read_until(s, &mut body, state, deadline, resuming)?;
    Ok((header[4], body))
}

pub(super) fn record_link_loss(state: &Signals, error: &io::Error) {
    if state.done.load(Ordering::Acquire) || state.no_retry.load(Ordering::Acquire) {
        return;
    }
    if matches!(
        error.kind(),
        io::ErrorKind::UnexpectedEof
            | io::ErrorKind::ConnectionReset
            | io::ErrorKind::ConnectionAborted
            | io::ErrorKind::BrokenPipe
            | io::ErrorKind::NotConnected
            | io::ErrorKind::TimedOut
            | io::ErrorKind::WouldBlock
    ) {
        let _ = state.lost_at.set(Instant::now());
        state.retryable.store(true, Ordering::Release);
    }
}

fn transport<T>(state: &Signals, result: io::Result<T>) -> io::Result<T> {
    if let Err(e) = &result {
        record_link_loss(state, e);
    }
    result
}

fn finish_link(state: &Signals, result: Result<()>) -> Result<()> {
    // Once the input thread has decoded BYE, a racing video write may report a
    // socket-close error because the peer is shutting down. Mask only that
    // specific race: local capture/encoder failures and unexpected link losses
    // retain their original error and reconnect semantics.
    let socket_closed = result
        .as_ref()
        .err()
        .and_then(|error| error.downcast_ref::<io::Error>())
        .is_some_and(|error| {
            matches!(
                error.kind(),
                io::ErrorKind::UnexpectedEof
                    | io::ErrorKind::ConnectionReset
                    | io::ErrorKind::ConnectionAborted
                    | io::ErrorKind::BrokenPipe
                    | io::ErrorKind::NotConnected
            )
        });
    if socket_closed && state.client_bye.load(Ordering::Acquire) {
        Ok(())
    } else {
        result
    }
}

fn opening_transport<T>(state: &Signals, result: io::Result<T>) -> io::Result<T> {
    if let Err(error) = &result {
        if !state.done.load(Ordering::Acquire) && error.kind() != io::ErrorKind::InvalidData {
            state.retryable.store(true, Ordering::Release);
        }
    }
    result
}

fn resume_deadline(
    lost: Option<Instant>,
    established: bool,
    already_resumed: bool,
    opted_in: bool,
    blocked: bool,
    now: Instant,
) -> Option<Instant> {
    let deadline = lost? + RESUME_WINDOW;
    (established && !already_resumed && opted_in && !blocked && now < deadline).then_some(deadline)
}

fn same_deck(first: &str, second: &str) -> bool {
    // The TCP socket address is pinned by the caller. The application instance
    // and stable HELLO fields correlate that peer; they are not authentication.
    let instance = val(first, "instance");
    !instance.is_empty()
        && instance == val(second, "instance")
        && [
            "name", "version", "model", "width", "height", "refresh", "link",
        ]
        .into_iter()
        .all(|key| val(first, key) == val(second, key))
}

fn same_virtual_screen(old: &win::Screen, new: &win::Screen) -> bool {
    old.virtual_deck
        && new.virtual_deck
        && !old.primary
        && !new.primary
        && old.id != 0
        && old.id == new.id
        && old.name == new.name
        && (old.x, old.y, old.w, old.h) == (new.x, new.y, new.w, new.h)
}

fn resume_pending(state: &Signals, deadline: Instant) -> bool {
    !state.done.load(Ordering::Acquire)
        && state.allow_resume.load(Ordering::Acquire)
        && !state.no_retry.load(Ordering::Acquire)
        && Instant::now() < deadline
}

fn configure_link(
    connection: &mut Link,
    state: &Signals,
    deadline: Instant,
    resuming: bool,
) -> Result<Option<String>> {
    let s = &mut connection.0;
    s.set_nodelay(true)?;
    let remaining = deadline.saturating_duration_since(Instant::now());
    if remaining.is_zero() {
        return Err(timeout("Deck greeting timed out").into());
    }
    s.set_write_timeout(Some(remaining.min(Duration::from_secs(2))))?;
    opening_transport(
        state,
        send(
            s,
            DD_MSG_HELLO,
            0,
            format!(
                "proto=1\nrole=host\nname={}\nversion={VERSION}\n",
                text(&std::env::var("COMPUTERNAME").unwrap_or("PC".into()))
            )
            .as_bytes(),
        ),
    )?;
    let (kind, data) = opening_transport(state, read_greeting(s, state, deadline, resuming))?;
    let hello = String::from_utf8_lossy(&data);
    if kind == DD_MSG_BYE {
        let reason = hello.trim();
        if resuming {
            state.no_retry.store(true, Ordering::Release);
            return Ok(None);
        } else {
            state.retryable.store(retry_bye(reason), Ordering::Release);
        }
        return Err(format!("Deck declined the connection: {reason:?}").into());
    }
    if val(&hello, "role") != "client" || val(&hello, "proto") != "1" {
        return Err("incompatible Deck".into());
    }
    s.set_read_timeout(Some(Duration::from_secs(8)))?;
    s.set_write_timeout(Some(Duration::from_secs(2)))?;
    Ok(Some(hello.into_owned()))
}

fn resume_socket(
    address: SocketAddr,
    state: &Signals,
    deadline: Instant,
) -> io::Result<Option<Link>> {
    while resume_pending(state, deadline) {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            break;
        }
        match TcpStream::connect_timeout(&address, remaining.min(CANCEL_POLL)) {
            Ok(socket) => return Ok(Some(Link(socket))),
            Err(error)
                if matches!(
                    error.kind(),
                    io::ErrorKind::ConnectionRefused
                        | io::ErrorKind::ConnectionReset
                        | io::ErrorKind::ConnectionAborted
                        | io::ErrorKind::TimedOut
                        | io::ErrorKind::WouldBlock
                        | io::ErrorKind::NotConnected
                        | io::ErrorKind::AddrNotAvailable
                ) =>
            {
                let remaining = deadline.saturating_duration_since(Instant::now());
                thread::sleep(remaining.min(Duration::from_millis(100)));
            }
            Err(error) => return Err(error),
        }
    }
    Ok(None)
}

const INPUT_STOP_BUDGET: Duration = Duration::from_millis(500);

struct InputDone {
    finished: Mutex<bool>,
    signal: Condvar,
}
impl InputDone {
    fn new() -> Self {
        Self {
            finished: Mutex::new(false),
            signal: Condvar::new(),
        }
    }

    fn mark_finished(&self) {
        let mut done = self.finished.lock().unwrap_or_else(|e| e.into_inner());
        *done = true;
        self.signal.notify_all();
    }

    fn wait_timeout(&self, budget: Duration) -> bool {
        let done = self.finished.lock().unwrap_or_else(|e| e.into_inner());
        let (done, _) = self
            .signal
            .wait_timeout_while(done, budget, |finished| !*finished)
            .unwrap_or_else(|e| e.into_inner());
        *done
    }
}

struct InputReader {
    socket: TcpStream,
    worker: Option<thread::JoinHandle<()>>,
    done: Arc<InputDone>,
    state: Arc<Signals>,
}
impl Drop for InputReader {
    fn drop(&mut self) {
        self.state.done.store(true, Ordering::Release);
        let _ = self.socket.shutdown(Shutdown::Both);
        if let Some(worker) = self.worker.take() {
            if self.done.wait_timeout(INPUT_STOP_BUDGET) {
                let _ = worker.join();
            } else {
                log("Input worker did not exit within stop budget; detaching");
            }
        }
    }
}

fn negotiated_fps(settings: &Value, refresh: &str) -> u64 {
    // Older releases stored 0 for automatic; never clamp that sentinel to 15.
    let requested = settings["fps"]
        .as_u64()
        .filter(|&fps| fps != 0)
        .unwrap_or(60);
    let peer = refresh
        .parse::<u64>()
        .ok()
        .filter(|&hz| hz != 0)
        .unwrap_or(60);
    requested.clamp(15, 60).min(peer.clamp(15, 60))
}

pub fn start(address: SocketAddr, settings: Value, state: Arc<Signals>) -> Result<()> {
    let mut connection = match opening_transport(&state, connect_until(address, &state)) {
        Ok(stream) => Link(stream),
        Err(_) if state.done.load(Ordering::Acquire) => return Ok(()),
        Err(e) => return Err(e.into()),
    };
    if state.done.load(Ordering::Acquire) {
        return Ok(());
    }
    let hello = match configure_link(
        &mut connection,
        &state,
        Instant::now() + HELLO_TIMEOUT,
        false,
    ) {
        Ok(Some(hello)) => hello,
        Ok(None) => return Ok(()),
        Err(_) if state.done.load(Ordering::Acquire) => return Ok(()),
        Err(error) => return Err(error),
    };
    if state.done.load(Ordering::Acquire) {
        return Ok(());
    }
    let pattern = flag("--test-pattern");
    if pattern && !address.ip().is_loopback() {
        return Err("only loopback".into());
    }
    let mut encoder_slot = ENCODER_SLOT.try_lock().map_err(|_| {
        state.no_retry.store(true, Ordering::Release);
        io::Error::other("Another capture session is still stopping. Wait and reconnect manually.")
    })?;
    if !encoder_ready(&mut *encoder_slot, |child| {
        matches!(child.try_wait(), Ok(Some(_)))
    }) {
        state.no_retry.store(true, Ordering::Release);
        return Err(ENCODER_STILL_RUNNING.into());
    }
    state.progress.lock().unwrap().preparing();
    let before = if pattern { vec![] } else { win::screens() };
    let mut display = None;
    let d = if pattern {
        win::Screen {
            w: 1280,
            h: 800,
            ..Default::default()
        }
    } else if settings["virtual_display"].as_bool().unwrap_or(false) {
        let mut driver = win::Display::start(state.clone())?;
        let Some(d) = win::virtual_screen(&before, &mut driver, &state)? else {
            return Ok(());
        };
        display = Some(driver);
        log("Virtual display plugged in");
        d
    } else {
        before
            .iter()
            .find(|d| Some(d.name.as_str()) == settings["display"].as_str())
            .or_else(|| before.iter().find(|d| d.primary))
            .ok_or("no display")?
            .clone()
    };
    // One supervisor owns the original monitor and any still-unconfirmed quarantine
    // across both links. Quarantined leases close only after confirmed worker exit.
    let mut resumed_at_deadline = None;
    loop {
        let attempt = Arc::new(Signals::default());
        let result = finish_link(
            &attempt,
            run_link(
                connection,
                &hello,
                &settings,
                &d,
                pattern,
                &mut display,
                &mut encoder_slot,
                &state,
                &attempt,
                resumed_at_deadline,
            ),
        );
        let blocked = state.done.load(Ordering::Acquire)
            || state.no_retry.load(Ordering::Acquire)
            || attempt.no_retry.load(Ordering::Acquire)
            || encoder_slot.is_some();
        if encoder_slot.is_some() {
            // Never detach MttVDD via SetDisplayConfig under a live unconfirmed WGC worker.
            // Keep its lease owner alive, then close the lease and park in a supervised thread.
            if let (Some(driver), Some(encoder)) = (display.take(), encoder_slot.take()) {
                driver.quarantine_until_exit(encoder);
            }
            state.virtual_failure.store(true, Ordering::Release);
            state.no_retry.store(true, Ordering::Release);
        }
        if attempt.no_retry.load(Ordering::Acquire) || encoder_slot.is_some() {
            state.no_retry.store(true, Ordering::Release);
        }
        if attempt.retryable.load(Ordering::Acquire) && !blocked {
            state.retryable.store(true, Ordering::Release);
        }
        let deadline = resume_deadline(
            attempt.lost_at.get().copied(),
            attempt.live.load(Ordering::Acquire),
            resumed_at_deadline.is_some(),
            state.allow_resume.load(Ordering::Acquire),
            blocked,
            Instant::now(),
        );
        let (Some(deadline), Some(driver)) = (deadline, display.as_mut()) else {
            return result;
        };
        if val(&hello, "instance").is_empty() {
            return result;
        }
        state.live.store(false, Ordering::Release);
        *state.progress.lock().unwrap() = progress::Progress::default();
        state.rtt.store(0, Ordering::Relaxed);
        driver.progress()?;
        let Some(mut next) = resume_socket(address, &state, deadline)? else {
            return result;
        };
        if !resume_pending(&state, deadline) {
            return result;
        }
        let successor = match configure_link(&mut next, &state, deadline, true) {
            Ok(Some(hello)) => hello,
            Ok(None) => return Ok(()), // Explicit Deck BYE: clean teardown, no retry.
            Err(_) if !resume_pending(&state, deadline) => return result,
            Err(error) => {
                drop(next);
                return Err(error);
            }
        };
        if !resume_pending(&state, deadline) {
            return result;
        }
        if !same_deck(&hello, &successor) {
            state.no_retry.store(true, Ordering::Release);
            log("Retained virtual desktop: Deck identity changed");
            return Ok(());
        }
        driver.progress()?;
        if !resume_pending(&state, deadline) {
            return result;
        }
        // The socket has been revalidated and the previous workers are gone.
        // Another loss gets normal teardown, not another retained reconnect.
        resumed_at_deadline = Some(deadline);
        state.retryable.store(false, Ordering::Release);
        connection = next;
        log("Resuming existing virtual display after TCP loss");
    }
}

fn run_link(
    mut connection: Link,
    hello: &str,
    settings: &Value,
    d: &win::Screen,
    pattern: bool,
    display: &mut Option<win::Display>,
    encoder_slot: &mut Option<Child>,
    owner: &Signals,
    state: &Arc<Signals>,
    mut resume_before: Option<Instant>,
) -> Result<()> {
    if owner.done.load(Ordering::Acquire)
        || owner.no_retry.load(Ordering::Acquire)
        || (resume_before.is_some() && !owner.allow_resume.load(Ordering::Acquire))
    {
        return Ok(());
    }
    let s = &mut connection.0;
    let fps = if display.is_some() {
        60
    } else {
        negotiated_fps(settings, val(hello, "refresh"))
    };
    let bitrate = settings["bitrate_mbps"].as_u64().unwrap_or(18).clamp(2, 80) * 1000000;
    let cursor = if settings["draw_cursor"] == false {
        "0"
    } else {
        "1"
    };
    let (w, h) = video_dimensions(d);
    let mut settings = settings.clone();
    if pattern {
        settings["touch_mode"] = "off".into();
        settings["allow_input"] = false.into();
    }
    let reader = s.try_clone()?;
    let input_done = Arc::new(InputDone::new());
    let mut input_reader = InputReader {
        socket: s.try_clone()?,
        worker: None,
        done: input_done.clone(),
        state: state.clone(),
    };
    let signals = state.clone();
    let target = d.clone();
    input_reader.worker = Some(thread::spawn(move || {
        struct DoneGuard(Arc<InputDone>);
        impl Drop for DoneGuard {
            fn drop(&mut self) {
                self.0.mark_finished();
            }
        }
        let _done = DoneGuard(input_done);
        input::Input::run(reader, target, settings, signals);
    }));
    let _awake = Awake;
    if !pattern
        && unsafe {
            SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)
        } != 0
    {
        log("PC kept awake")
    }
    let duration = arg("--duration")
        .and_then(|v| v.parse::<u64>().ok())
        .unwrap_or(0);
    let start = us();
    let mut ping = 0;
    let mut index = 0u32;
    let mut restarted = 0;
    let mut helper_recoveries = 0u32;
    let mut resource_recoveries = 0u32;
    let mut test_fault_pending = pattern && flag("--test-encoder-stall");
    let mut test_supply_fault_pending = pattern && flag("--test-supply-stall");
    let mut test_oom_remaining = if pattern && flag("--test-oom-recovery") {
        4
    } else {
        0
    };
    let mut test_stall_storm_remaining = if pattern && flag("--test-stall-storm") {
        4
    } else {
        0
    };
    log(&format!(
        "Streaming {}x{} at {fps} fps from {:?} via {}",
        w,
        h,
        d,
        if pattern { "test pattern" } else { "WGC" }
    ));
    let mut capture_screen = d.clone();
    let mut active_size = (w, h);
    'restart: loop {
        if encoder_slot.is_some() {
            return Err(ENCODER_STILL_RUNNING.into());
        }
        if state.done.load(Ordering::Acquire)
            || owner.done.load(Ordering::Acquire)
            || state.no_retry.load(Ordering::Acquire)
            || owner.no_retry.load(Ordering::Acquire)
        {
            break;
        }
        if let Some(driver) = display.as_mut() {
            driver.progress()?;
        }
        if display.is_some() && !win::vdd::ready().is_ok_and(|new| same_virtual_screen(d, &new)) {
            owner.virtual_failure.store(true, Ordering::Release);
            owner.no_retry.store(true, Ordering::Release);
            return Err("VDD identity or mode changed before WGC".into());
        }
        active_size = video_dimensions(&capture_screen);
        log(&format!(
            "Starting capture helper: source {}x{} handle {} video {}x{}",
            capture_screen.w, capture_screen.h, capture_screen.id, active_size.0, active_size.1
        ));
        owner
            .progress
            .lock()
            .unwrap()
            .capturing(active_size.0, active_size.1, us());
        let mut command = hidden(helper());
        command
            .args([
                if pattern { "pattern" } else { "monitor" },
                &capture_screen.id.to_string(),
                &active_size.0.to_string(),
                &active_size.1.to_string(),
                &fps.to_string(),
                &bitrate.to_string(),
                cursor,
                &capture_screen.w.to_string(),
                &capture_screen.h.to_string(),
            ])
            .stdout(Stdio::piped())
            .stderr(
                fs::OpenOptions::new()
                    .append(true)
                    .create(true)
                    .open(logfile())?,
            );
        if std::mem::take(&mut test_fault_pending) {
            command.env("DECKDISPLAY_TEST_STALL_AFTER", "90");
            command.env("DECKDISPLAY_TEST_STALL_MS", "30000");
        }
        if std::mem::take(&mut test_supply_fault_pending) {
            command.env("DECKDISPLAY_TEST_SUPPLY_STALL_AFTER", "90");
            command.env("DECKDISPLAY_TEST_SUPPLY_STALL_MS", "30000");
        }
        if test_oom_remaining > 0 {
            test_oom_remaining -= 1;
            command.env("DECKDISPLAY_TEST_OOM_AFTER", "60");
        }
        if test_stall_storm_remaining > 0 {
            test_stall_storm_remaining -= 1;
            command.env("DECKDISPLAY_TEST_SUPPLY_STALL_AFTER", "30");
            command.env("DECKDISPLAY_TEST_SUPPLY_STALL_MS", "30000");
        }
        let mut worker = Encoder {
            child: Some(command.spawn()?),
            quarantine: encoder_slot,
            state,
        };
        let child = worker.child.as_mut().unwrap();
        let mut first_frame = FirstFrame::new(Instant::now());
        let mut has_video_config = false;
        let mut meter = meter::Meter::start(child);
        let mut stdout = child.stdout.take().unwrap();
        // rx is dropped before worker on every exit (reverse declaration order),
        // releasing a reader blocked in send. Do not join a reader in pipe I/O.
        let (tx, rx) = sync_channel(1);
        let (reuse_tx, reuse_rx) = sync_channel::<Vec<u8>>(2);
        let worker_started = Instant::now();
        let mut health_at = worker_started;
        let mut health = EncoderHealth {
            captured: 0,
            converted: 0,
            encoded: 0,
            stage: 0,
            stage_ms: 0,
            wgc_stage: 0,
            wgc_stage_ms: 0,
        };
        thread::spawn(move || {
            loop {
                let mut buf = reuse_rx.try_recv().unwrap_or_default();
                let Ok((kind, ts)) = packet_into(&mut stdout, &mut buf) else {
                    break;
                };
                if tx.send((kind, ts, buf)).is_err() {
                    break;
                }
            }
        });
        loop {
            if state.done.load(Ordering::Acquire)
                || owner.done.load(Ordering::Acquire)
                || owner.no_retry.load(Ordering::Acquire)
                || (resume_before.is_some() && !owner.allow_resume.load(Ordering::Acquire))
                || duration != 0 && us() - start >= duration * 1000000
            {
                break 'restart;
            }
            if worker_started.elapsed() >= Duration::from_secs(30) {
                helper_recoveries = 0;
                resource_recoveries = 0;
            }
            if health_at.elapsed() >= ENCODER_HEALTH_TIMEOUT {
                recover_resource_helper(
                    state,
                    &mut resource_recoveries,
                    "encoder heartbeat timed out",
                );
                continue 'restart;
            }
            if !first_frame.sent
                && let Some(deadline) = resume_before
            {
                let left = deadline.saturating_duration_since(Instant::now());
                if left.is_zero() {
                    state.no_retry.store(true, Ordering::Release);
                    return Err("Retained virtual desktop: no keyframe within resume window".into());
                }
                s.set_write_timeout(Some(left.min(Duration::from_secs(2))))?;
            }
            if first_frame.expired(Instant::now()) {
                recover_resource_helper(
                    state,
                    &mut resource_recoveries,
                    "no first video frame within 8 seconds",
                );
                continue 'restart;
            }
            if let Some(driver) = display.as_mut()
                && let Err(error) = driver.progress()
            {
                log(&format!(
                    "Stopping capture after display helper loss: {error}"
                ));
                // A lost CCD owner cannot attest that it parked the output.
                return Err(error);
            }
            // A new helper will start with an IDR. Repeated IDR requests
            // must not keep restarting a worker that has never sent a frame.
            if state.idr.swap(false, Ordering::AcqRel)
                && first_frame.sent
                && us() - restarted >= 1500000
            {
                restarted = us();
                continue 'restart;
            }
            let rtt = state.rtt.load(Ordering::Relaxed);
            owner.rtt.store(rtt, Ordering::Relaxed);
            meter.rtt = meter.rtt.max(rtt);
            meter.update(child);
            if ping == 0 || us() - ping >= 750000 {
                ping = us();
                let mut buf = [0u8; 24];
                buf[0..4].copy_from_slice(&index.to_le_bytes());
                buf[4..8].copy_from_slice(&rtt.to_le_bytes());
                buf[8..16].copy_from_slice(&ping.to_le_bytes());
                transport(state, send(s, DD_MSG_PING, 0, &buf))?;
            }
            let (kind, ts, mut p) = match rx.recv_timeout(Duration::from_millis(40)) {
                Ok(p) => p,
                Err(RecvTimeoutError::Timeout) => continue,
                Err(_) => {
                    let exit_code = child_exit_code(child);
                    if exit_code == Some(RESOURCE_EXIT_CODE) {
                        recover_resource_helper(
                            state,
                            &mut resource_recoveries,
                            "Media Foundation reported E_OUTOFMEMORY",
                        );
                    } else if exit_code == Some(MODE_EXIT_CODE) {
                        if display.is_none()
                            && !pattern
                            && let Some(next) =
                                updated_mirror_screen(&capture_screen, &win::screens())
                        {
                            log(&format!(
                                "Display mode changed from {}x{} to {}x{}; restarting capture with current geometry",
                                capture_screen.w, capture_screen.h, next.w, next.h
                            ));
                            capture_screen = next;
                            continue 'restart;
                        }
                        recover_resource_helper(
                            state,
                            &mut resource_recoveries,
                            "capture geometry changed and is being re-measured",
                        );
                    } else {
                        recover_helper(
                            state,
                            &mut helper_recoveries,
                            "encoder process or stdout channel stopped",
                        )?;
                    }
                    continue 'restart;
                }
            };
            if kind == 3 {
                health_at = Instant::now();
                health = encoder_health(&p)
                    .ok_or_else(|| io::Error::other("invalid encoder health packet"))?;
                if let Some(reason) = wgc_stall_reason(health) {
                    recover_resource_helper(state, &mut resource_recoveries, &reason);
                    continue 'restart;
                }
                if (1..=3).contains(&health.stage) && health.stage_ms >= ENCODER_STAGE_TIMEOUT_MS {
                    let name = match health.stage {
                        1 => "Media Foundation ProcessInput",
                        2 => "Media Foundation ProcessOutput",
                        _ => "encoder stdout write",
                    };
                    recover_resource_helper(
                        state,
                        &mut resource_recoveries,
                        &format!(
                            "{name} blocked for {} ms (captured={}, converted={}, encoded={})",
                            health.stage_ms, health.captured, health.converted, health.encoded
                        ),
                    );
                    continue 'restart;
                }
                continue;
            }
            if kind == 0 {
                let name = b"Windows H.264";
                let mut cfg = Vec::with_capacity(14 + p.len() + name.len());
                cfg.extend_from_slice(&[1, 0]);
                cfg.extend_from_slice(&active_size.0.to_le_bytes());
                cfg.extend_from_slice(&active_size.1.to_le_bytes());
                cfg.extend_from_slice(&(fps as u16).to_le_bytes());
                cfg.extend_from_slice(&((bitrate / 1000) as u32).to_le_bytes());
                cfg.extend_from_slice(&u16::try_from(p.len())?.to_le_bytes());
                cfg.extend_from_slice(&(name.len() as u16).to_le_bytes());
                cfg.extend_from_slice(&p);
                cfg.extend_from_slice(name);
                let _ = reuse_tx.try_send(p);
                transport(state, send(s, DD_MSG_VIDEO_CONFIG, 0, &cfg))?;
                has_video_config = true;
            } else {
                if resume_before.is_some() && !first_frame.sent && (!has_video_config || kind != 2)
                {
                    state.no_retry.store(true, Ordering::Release);
                    return Err(
                        "Retained virtual desktop: expected codec setup and keyframe".into(),
                    );
                }
                let t = us();
                let len = (p.len() - 8) as u32;
                p[..4].copy_from_slice(&len.to_le_bytes());
                p[4] = DD_MSG_VIDEO_FRAME;
                p[5] = (kind == 2) as u8;
                p[6] = 0;
                p[7] = 0;
                p[8..12].copy_from_slice(&index.to_le_bytes());
                p[12..16].copy_from_slice(&ts.to_le_bytes());
                p[16..24].copy_from_slice(&t.to_le_bytes());
                let write_res = s.write_all(&p);
                let _ = reuse_tx.try_send(p);
                transport(state, write_res)?;
                let sent = us();
                meter.peak = meter.peak.max(sent - t);
                owner.progress.lock().unwrap().sent(sent);
                index = index.wrapping_add(1);
                if !first_frame.sent && resume_before.take().is_some() {
                    // Future IDR-driven encoder restarts are normal; the
                    // bounded retained-resume window has been satisfied.
                    s.set_write_timeout(Some(Duration::from_secs(2)))?;
                }
                first_frame.sent = true;
                state.live.store(true, Ordering::Release);
                owner.live.store(true, Ordering::Release);
                owner.first_live_at.get_or_init(Instant::now);
            }
        }
    }
    log(&format!("Stopping capture after {index} frames"));
    let _ = send(s, 7, 0, b"disconnect");
    if encoder_slot.is_some() {
        return Err(ENCODER_STILL_RUNNING.into());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{net::TcpListener, sync::mpsc::channel};

    #[test]
    fn retention_requires_an_established_opted_in_link_and_expires_once() {
        let start = Instant::now();
        assert_eq!(
            resume_deadline(Some(start), true, false, true, false, start),
            Some(start + RESUME_WINDOW)
        );
        assert_eq!(resume_deadline(None, true, false, true, false, start), None);
        for (live, resumed, opted_in, blocked) in [
            (false, false, true, false),
            (true, true, true, false),
            (true, false, false, false),
            (true, false, true, true),
        ] {
            assert_eq!(
                resume_deadline(Some(start), live, resumed, opted_in, blocked, start),
                None
            );
        }
        assert_eq!(
            resume_deadline(Some(start), true, false, true, false, start + RESUME_WINDOW),
            None
        );
    }

    #[test]
    fn retained_display_requires_exact_instance_and_topology() {
        let hello = "name=deck\ninstance=a11\nrefresh=60\nlink=usb\n";
        assert!(same_deck(hello, hello));
        assert!(!same_deck("", hello));
        for other in [
            hello.replace("a11", "b22"),
            hello.replace("60", "90"),
            hello.replace("usb", "wifi"),
        ] {
            assert!(!same_deck(hello, &other));
        }
        let current = win::Screen {
            id: 8,
            name: "Deck".into(),
            w: 1280,
            h: 800,
            virtual_deck: true,
            ..Default::default()
        };
        assert!(same_virtual_screen(&current, &current));
        for next in [
            win::Screen {
                primary: true,
                ..current.clone()
            },
            win::Screen {
                virtual_deck: false,
                ..current.clone()
            },
            win::Screen {
                id: 12,
                ..current.clone()
            },
            win::Screen {
                x: 16,
                ..current.clone()
            },
        ] {
            assert!(!same_virtual_screen(&current, &next));
        }
    }

    #[test]
    fn input_eof_and_explicit_disconnect_are_distinct_and_link_local() {
        let owner = Signals::default();
        owner.allow_resume.store(true, Ordering::Release);
        let first = Signals::default();
        let other = Signals::default();
        record_link_loss(&first, &io::ErrorKind::UnexpectedEof.into());
        assert!(first.lost_at.get().is_some());
        assert!(first.retryable.load(Ordering::Acquire));
        assert!(owner.lost_at.get().is_none());
        assert!(other.lost_at.get().is_none());
        other.no_retry.store(true, Ordering::Release);
        record_link_loss(&other, &io::ErrorKind::UnexpectedEof.into());
        assert!(other.lost_at.get().is_none());
        assert!(!other.retryable.load(Ordering::Acquire));
        assert!(resume_pending(&owner, Instant::now() + RESUME_WINDOW));
        owner.done.store(true, Ordering::Release);
        assert!(!resume_pending(&owner, Instant::now() + RESUME_WINDOW));
    }

    #[test]
    fn explicit_bye_makes_a_racing_socket_abort_clean_without_hiding_real_losses() {
        let state = Signals::default();
        let aborted: Result<()> = Err(io::Error::from(io::ErrorKind::ConnectionAborted).into());
        assert!(finish_link(&state, aborted).is_err());

        state.client_bye.store(true, Ordering::Release);
        let aborted: Result<()> = Err(io::Error::from(io::ErrorKind::ConnectionAborted).into());
        assert!(finish_link(&state, aborted).is_ok());

        let local_failure: Result<()> = Err("capture failed".into());
        // Even an explicit BYE must not hide a local capture/encoder failure.
        assert!(finish_link(&state, local_failure).is_err());
    }

    #[test]
    fn explicit_bye_during_retained_handshake_fences_another_retry() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let peer = thread::spawn(move || {
            let (mut socket, _) = listener.accept().unwrap();
            assert_eq!(recv(&mut socket).unwrap().0, DD_MSG_HELLO);
            send(&mut socket, DD_MSG_BYE, 0, b"user").unwrap();
        });
        let owner = Signals::default();
        owner.allow_resume.store(true, Ordering::Release);
        let deadline = Instant::now() + RESUME_WINDOW;
        let mut conn = resume_socket(addr, &owner, deadline).unwrap().unwrap();
        assert_eq!(conn.0.peer_addr().unwrap(), addr);
        assert!(
            configure_link(&mut conn, &owner, deadline, true)
                .unwrap()
                .is_none()
        );
        assert!(owner.no_retry.load(Ordering::Acquire));
        assert!(!resume_pending(&owner, deadline));
        peer.join().unwrap();
    }

    #[test]
    fn manual_cancel_interrupts_partial_retained_greeting() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let owner = Arc::new(Signals::default());
        owner.allow_resume.store(true, Ordering::Release);
        let other_owner = owner.clone();
        let deadline = Instant::now() + RESUME_WINDOW;
        let (tx, rx) = channel();
        let worker = thread::spawn(move || {
            let mut conn = resume_socket(addr, &other_owner, deadline)
                .unwrap()
                .unwrap();
            tx.send(configure_link(&mut conn, &other_owner, deadline, true))
                .unwrap();
        });
        let (mut peer, _) = listener.accept().unwrap();
        assert_eq!(recv(&mut peer).unwrap().0, DD_MSG_HELLO);
        peer.write_all(&[10, 0, 0]).unwrap();
        owner.done.store(true, Ordering::Release);
        assert!(rx.recv_timeout(Duration::from_secs(1)).unwrap().is_err());
        assert!(!owner.retryable.load(Ordering::Acquire));
        worker.join().unwrap();
    }

    #[test]
    fn encoder_exit_wait_is_bounded_even_when_exit_cannot_be_confirmed() {
        use std::cell::Cell;
        let start = Instant::now();
        let now = Cell::new(start);
        let probes = Cell::new(0);
        assert!(!wait_for_encoder_exit(
            || {
                probes.set(probes.get() + 1);
                false
            },
            || now.get(),
            |pause| now.set(now.get() + pause),
        ));
        assert_eq!(now.get() - start, ENCODER_STOP_BUDGET);
        assert_eq!(probes.get(), 61);
    }

    #[test]
    fn encoder_exit_wait_stops_on_confirmation_without_using_full_budget() {
        use std::cell::Cell;
        let start = Instant::now();
        let now = Cell::new(start);
        assert!(wait_for_encoder_exit(
            || now.get() - start >= ENCODER_STOP_POLL * 2,
            || now.get(),
            |pause| now.set(now.get() + pause),
        ));
        assert_eq!(now.get() - start, ENCODER_STOP_POLL * 2);
    }

    #[test]
    fn encoder_quarantine_blocks_next_session_until_exit_is_confirmed() {
        let mut slot = Some("old child");
        assert!(!encoder_ready(&mut slot, |_| false));
        assert_eq!(slot, Some("old child"));
        assert!(encoder_ready(&mut slot, |_| true));
        assert!(slot.is_none());
        assert!(encoder_ready(&mut slot, |_| panic!("no child to probe")));
    }

    #[test]
    fn upgrade_preserves_automatic_and_explicit_capture_rates() {
        assert_eq!(negotiated_fps(&json!({"fps": 0}), "60"), 60);
        assert_eq!(negotiated_fps(&json!({"fps": 0}), "40"), 40);
        assert_eq!(negotiated_fps(&json!({"fps": 30}), "60"), 30);
        assert_eq!(negotiated_fps(&json!({}), "0"), 60);
    }

    #[test]
    fn first_frame_deadline_does_not_limit_a_healthy_idle_capture() {
        let started = Instant::now();
        let mut first = FirstFrame::new(started);
        assert!(!first.expired(started + FIRST_FRAME_TIMEOUT - Duration::from_millis(1)));
        assert!(first.expired(started + FIRST_FRAME_TIMEOUT));
        first.sent = true;
        assert!(!first.expired(started + Duration::from_secs(600)));
        // A newly spawned capture worker must send its own first frame.
        let restarted = started + Duration::from_secs(10);
        let next = FirstFrame::new(restarted);
        assert!(next.expired(restarted + FIRST_FRAME_TIMEOUT));
    }

    #[test]
    fn stop_interrupts_partial_hello_without_starting_capture() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let state = Arc::new(Signals::default());
        let client_state = state.clone();
        let (tx, rx) = channel();
        let worker = thread::spawn(move || {
            let _ = tx.send(start(addr, json!({}), client_state));
        });
        let (mut peer, _) = listener.accept().unwrap();
        peer.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
        assert_eq!(recv(&mut peer).unwrap().0, DD_MSG_HELLO);
        peer.write_all(&[10, 0, 0]).unwrap();
        state.done.store(true, Ordering::Release);
        let stopped = rx.recv_timeout(Duration::from_secs(1));
        drop(peer);
        worker.join().unwrap();
        assert!(stopped.expect("Stop waited on incomplete HELLO").is_ok());
        assert!(!state.live.load(Ordering::Acquire));
    }

    #[test]
    fn fragmented_busy_greeting_survives_read_timeouts_and_retries() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let state = Arc::new(Signals::default());
        let client_state = state.clone();
        let worker = thread::spawn(move || start(addr, json!({}), client_state));
        let (mut peer, _) = listener.accept().unwrap();
        peer.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
        assert_eq!(recv(&mut peer).unwrap().0, DD_MSG_HELLO);
        peer.write_all(&[4, 0, 0]).unwrap();
        thread::sleep(CANCEL_POLL + Duration::from_millis(50));
        peer.write_all(&[0, DD_MSG_BYE, 0, 0, 0, b'b', b'u'])
            .unwrap();
        thread::sleep(CANCEL_POLL + Duration::from_millis(50));
        peer.write_all(b"sy").unwrap();
        let message = worker.join().unwrap().unwrap_err().to_string();
        assert!(message.contains("busy"));
        assert!(state.retryable.load(Ordering::Acquire));
        assert!(!state.live.load(Ordering::Acquire));
    }

    #[test]
    fn protocol_bye_does_not_retry() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let state = Arc::new(Signals::default());
        let client_state = state.clone();
        let worker = thread::spawn(move || start(addr, json!({}), client_state));
        let (mut peer, _) = listener.accept().unwrap();
        peer.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
        assert_eq!(recv(&mut peer).unwrap().0, DD_MSG_HELLO);
        send(&mut peer, DD_MSG_BYE, 0, b"protocol").unwrap();
        assert!(worker.join().unwrap().is_err());
        assert!(!state.retryable.load(Ordering::Acquire));
        assert!(!state.live.load(Ordering::Acquire));
    }

    #[test]
    fn eof_retries_but_explicit_deck_disconnect_does_not() {
        for explicit in [false, true] {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let peer = TcpStream::connect(listener.local_addr().unwrap()).unwrap();
            let (socket, _) = listener.accept().unwrap();
            let state = Arc::new(Signals::default());
            let client_state = state.clone();
            let worker = thread::spawn(move || {
                input::Input::run(
                    socket,
                    win::Screen::default(),
                    json!({"touch_mode": "off", "allow_input": false}),
                    client_state,
                );
            });
            let mut peer = peer;
            if explicit {
                send(&mut peer, DD_MSG_BYE, 0, b"user").unwrap();
            }
            drop(peer);
            worker.join().unwrap();
            assert!(state.done.load(Ordering::Acquire));
            assert_eq!(state.no_retry.load(Ordering::Acquire), explicit);
            assert_eq!(state.client_bye.load(Ordering::Acquire), explicit);
            assert!(!state.live.load(Ordering::Acquire));
        }
    }

    #[test]
    fn input_done_wait_is_bounded_and_wakes_immediately() {
        let stuck = InputDone::new();
        assert!(!stuck.wait_timeout(Duration::from_millis(20)));
        let ready = Arc::new(InputDone::new());
        let notifier = ready.clone();
        let handle = thread::spawn(move || {
            notifier.mark_finished();
        });
        assert!(ready.wait_timeout(Duration::from_secs(1)));
        handle.join().unwrap();
    }

    #[test]
    fn packet_into_reuses_buffer_allocation_and_preserves_prefix() {
        let mut raw = Vec::new();
        // Packet 0 (SPS/PPS, kind=0, ts=10, len=3)
        raw.push(0);
        raw.extend_from_slice(&10u32.to_le_bytes());
        raw.extend_from_slice(&3u32.to_le_bytes());
        raw.extend_from_slice(&[0xAA, 0xBB, 0xCC]);
        // Packet 1 (IDR, kind=2, ts=20, len=4)
        raw.push(2);
        raw.extend_from_slice(&20u32.to_le_bytes());
        raw.extend_from_slice(&4u32.to_le_bytes());
        raw.extend_from_slice(&[1, 2, 3, 4]);

        let mut cursor = io::Cursor::new(raw);
        let mut buf = Vec::with_capacity(64);
        let cap = buf.capacity();
        let ptr = buf.as_ptr();

        assert_eq!(packet_into(&mut cursor, &mut buf).unwrap(), (0, 10));
        assert_eq!(&buf, &[0xAA, 0xBB, 0xCC]);
        assert_eq!(buf.capacity(), cap);
        assert_eq!(buf.as_ptr(), ptr);

        assert_eq!(packet_into(&mut cursor, &mut buf).unwrap(), (2, 20));
        assert_eq!(buf.len(), 24 + 4);
        assert_eq!(&buf[24..], &[1, 2, 3, 4]);
        assert_eq!(buf.capacity(), cap);
        assert_eq!(buf.as_ptr(), ptr);
    }

    #[test]
    fn health_packets_are_internal_and_report_the_blocked_stage() {
        let mut raw = vec![3];
        raw.extend_from_slice(&0u32.to_le_bytes());
        raw.extend_from_slice(&32u32.to_le_bytes());
        let mut status = [0u8; 32];
        status[..8].copy_from_slice(&7u64.to_le_bytes());
        status[8..16].copy_from_slice(&6u64.to_le_bytes());
        status[16..24].copy_from_slice(&5u64.to_le_bytes());
        status[24] = 1;
        status[28..32].copy_from_slice(&4000u32.to_le_bytes());
        raw.extend_from_slice(&status);
        let mut data = Vec::new();
        assert_eq!(
            packet_into(&mut io::Cursor::new(raw), &mut data).unwrap(),
            (3, 0)
        );
        assert_eq!(data, status);
        assert_eq!(
            encoder_health(&data),
            Some(EncoderHealth {
                captured: 7,
                converted: 6,
                encoded: 5,
                stage: 1,
                stage_ms: 4000,
                wgc_stage: 0,
                wgc_stage_ms: 0,
            })
        );
    }

    #[test]
    fn wgc_stage_watchdog_distinguishes_idle_desktop_and_blocked_capture() {
        let base = EncoderHealth {
            captured: 20,
            converted: 20,
            encoded: 20,
            stage: 0,
            stage_ms: 0,
            wgc_stage: 0,
            wgc_stage_ms: 0,
        };
        assert_eq!(wgc_stall_reason(base), None);
        let mut acquire = EncoderHealth {
            wgc_stage: 1,
            ..base
        };
        acquire.wgc_stage_ms = WGC_STAGE_TIMEOUT_MS - 1;
        assert_eq!(wgc_stall_reason(acquire), None);
        acquire.wgc_stage_ms = WGC_STAGE_TIMEOUT_MS;
        assert!(
            wgc_stall_reason(acquire)
                .unwrap()
                .contains("frame acquisition")
        );
        let recovery = EncoderHealth {
            wgc_stage: 3,
            wgc_stage_ms: WGC_RECOVERY_TIMEOUT_MS,
            ..base
        };
        assert!(
            wgc_stall_reason(recovery)
                .unwrap()
                .contains("produced no new frame")
        );
        let mut teardown = EncoderHealth {
            wgc_stage: 4,
            wgc_stage_ms: WGC_TEARDOWN_TIMEOUT_MS - 1,
            ..base
        };
        assert_eq!(wgc_stall_reason(teardown), None);
        teardown.wgc_stage_ms = WGC_TEARDOWN_TIMEOUT_MS;
        assert!(wgc_stall_reason(teardown).unwrap().contains("teardown"));
        let starved = EncoderHealth {
            wgc_stage: 5,
            wgc_stage_ms: WGC_STARVED_TIMEOUT_MS,
            ..base
        };
        assert!(wgc_stall_reason(starved).unwrap().contains("starved"));
    }

    #[test]
    fn resource_and_stall_recovery_never_disables_retry() {
        let state = Signals::default();
        let mut count = 0;
        let mut last = 0;
        for attempt in 1..=12 {
            let delay = note_resource_recovery(&state, &mut count, "gpu memory pressure");
            assert!(delay >= last && delay <= resource_backoff_ms(5));
            assert_eq!(delay, resource_backoff_ms(attempt));
            assert!(!state.no_retry.load(Ordering::Acquire));
            assert!(state.retryable.load(Ordering::Acquire));
            last = delay;
        }
        assert_eq!(count, 12);
        assert_eq!(resource_backoff_ms(1), 250);
        assert_eq!(resource_backoff_ms(5), 4000);
        assert_eq!(resource_backoff_ms(12), 4000);
    }

    #[test]
    fn mirror_mode_change_uses_updated_physical_geometry_only() {
        let current = win::Screen {
            name: "Display1".into(),
            w: 1920,
            h: 1080,
            ..Default::default()
        };
        let changed = win::Screen {
            w: 1600,
            h: 900,
            ..current.clone()
        };
        let wrong_virtual = win::Screen {
            name: current.name.clone(),
            virtual_deck: true,
            ..changed.clone()
        };
        assert!(updated_mirror_screen(&current, &[wrong_virtual]).is_none());
        let found = updated_mirror_screen(&current, &[changed]).unwrap();
        assert_eq!((found.w, found.h), (1600, 900));
        assert_eq!(video_dimensions(&found), (1280, 720));
    }

    #[test]
    fn resource_pressure_backoff_is_bounded_without_terminal_no_retry() {
        assert_eq!(resource_backoff_ms(1), 250);
        assert_eq!(resource_backoff_ms(2), 500);
        assert_eq!(resource_backoff_ms(3), 1000);
        assert_eq!(resource_backoff_ms(4), 2000);
        assert_eq!(resource_backoff_ms(5), 4000);
        assert_eq!(resource_backoff_ms(100), 4000);
        assert_eq!(resource_backoff_ms(12), 4000);
    }

    #[test]
    fn helper_recovery_is_bounded_and_marks_transport_retryable() {
        let state = Signals::default();
        let mut count = 0;
        for _ in 0..ENCODER_MAX_RECOVERY {
            recover_helper(&state, &mut count, "test").unwrap();
            assert!(!state.no_retry.load(Ordering::Acquire));
        }
        assert!(recover_helper(&state, &mut count, "test").is_err());
        assert!(state.retryable.load(Ordering::Acquire));
        assert!(state.no_retry.load(Ordering::Acquire));
    }
}
