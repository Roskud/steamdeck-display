use super::*;
use std::{
    sync::{
        Mutex,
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

fn wait_for_encoder_exit(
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
fn packet(input: &mut impl Read) -> io::Result<(u8, u32, Vec<u8>)> {
    let mut h = [0; 9];
    input.read_exact(&mut h)?;
    let n = le32(&h[5..]) as usize;
    if n > 8388592 || n == 0 || h[0] > 2 {
        return Err(io::Error::other("invalid encoder packet"));
    }
    // Reserve room for both protocol headers. Send each video frame in one write.
    let prefix = if h[0] == 0 { 0 } else { 24 };
    let mut data = vec![0; n + prefix];
    input.read_exact(&mut data[prefix..])?;
    Ok((h[0], le32(&h[1..]), data))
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
    log("RESULT PASS");
    Ok(())
}
const CANCEL_POLL: Duration = Duration::from_millis(200);
const CONNECT_TIMEOUT: Duration = Duration::from_secs(3);
const HELLO_TIMEOUT: Duration = Duration::from_secs(8);
const FIRST_FRAME_TIMEOUT: Duration = Duration::from_secs(8);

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
) -> io::Result<()> {
    while !buffer.is_empty() {
        if state.done.load(Ordering::Acquire) {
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

fn read_greeting(s: &mut TcpStream, state: &Signals) -> io::Result<(u8, Vec<u8>)> {
    let deadline = Instant::now() + HELLO_TIMEOUT;
    let mut header = [0; DD_HEADER_SIZE];
    read_until(s, &mut header, state, deadline)?;
    let len = le32(&header) as usize;
    if !matches!(header[4], DD_MSG_HELLO | DD_MSG_BYE) || len > 8388608 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "invalid Deck greeting",
        ));
    }
    let mut body = vec![0; len];
    read_until(s, &mut body, state, deadline)?;
    Ok((header[4], body))
}

fn transport<T>(state: &Signals, result: io::Result<T>) -> io::Result<T> {
    if let Err(e) = &result {
        if !state.done.load(Ordering::Acquire) && e.kind() != io::ErrorKind::InvalidData {
            state.retryable.store(true, Ordering::Release);
        }
    }
    result
}

struct InputReader {
    socket: TcpStream,
    worker: Option<thread::JoinHandle<()>>,
    state: Arc<Signals>,
}
impl Drop for InputReader {
    fn drop(&mut self) {
        self.state.done.store(true, Ordering::Release);
        let _ = self.socket.shutdown(Shutdown::Both);
        if let Some(worker) = self.worker.take() {
            let _ = worker.join();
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
    let mut connection = match transport(&state, connect_until(address, &state)) {
        Ok(stream) => Link(stream),
        Err(_) if state.done.load(Ordering::Acquire) => return Ok(()),
        Err(e) => return Err(e.into()),
    };
    if state.done.load(Ordering::Acquire) {
        return Ok(());
    }
    let s = &mut connection.0;
    s.set_nodelay(true)?;
    s.set_write_timeout(Some(Duration::from_secs(2)))?;
    transport(
        &state,
        send(
            s,
            1,
            0,
            format!(
                "proto=1\nrole=host\nname={}\nversion={VERSION}\n",
                text(&std::env::var("COMPUTERNAME").unwrap_or("PC".into()))
            )
            .as_bytes(),
        ),
    )?;
    let (kind, data) = match transport(&state, read_greeting(s, &state)) {
        Ok(v) => v,
        Err(_) if state.done.load(Ordering::Acquire) => return Ok(()),
        Err(e) => return Err(e.into()),
    };
    if state.done.load(Ordering::Acquire) {
        return Ok(());
    }
    let hello = String::from_utf8_lossy(&data);
    if kind == DD_MSG_BYE {
        let reason = hello.trim();
        state.retryable.store(retry_bye(reason), Ordering::Release);
        return Err(format!("Deck declined the connection: {reason:?}").into());
    }
    if val(&hello, "role") != "client" || val(&hello, "proto") != "1" {
        return Err("incompatible Deck".into());
    }
    s.set_read_timeout(Some(Duration::from_secs(8)))?;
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
    let before = if pattern { vec![] } else { win::screens() };
    let mut display = None;
    let d = if pattern {
        win::Screen {
            w: 1280,
            h: 800,
            ..Default::default()
        }
    } else if settings["virtual_display"]
        .as_bool()
        .unwrap_or_else(win::installed)
    {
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
    let fps = negotiated_fps(&settings, val(&hello, "refresh"));
    let bitrate = settings["bitrate_mbps"].as_u64().unwrap_or(18).clamp(2, 80) * 1000000;
    let cursor = if settings["draw_cursor"] == false {
        "0"
    } else {
        "1"
    };
    let scale = (1280. / d.w as f64).min(800. / d.h as f64);
    let w = (d.w as f64 * scale).round() as u16 & !1;
    let h = (d.h as f64 * scale).round() as u16 & !1;
    let mut settings = settings;
    if pattern {
        settings["touch_mode"] = "off".into();
        settings["allow_input"] = false.into();
    }
    let reader = s.try_clone()?;
    let mut input_reader = InputReader {
        socket: s.try_clone()?,
        worker: None,
        state: state.clone(),
    };
    let signals = state.clone();
    let target = d.clone();
    input_reader.worker = Some(thread::spawn(move || {
        input::Input::run(reader, target, settings, signals)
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
    log(&format!(
        "Streaming {}x{} at {fps} fps from {:?} via {}",
        w,
        h,
        d,
        if pattern { "test pattern" } else { "WGC" }
    ));
    'restart: loop {
        if encoder_slot.is_some() {
            return Err(ENCODER_STILL_RUNNING.into());
        }
        if state.done.load(Ordering::Acquire) || state.no_retry.load(Ordering::Acquire) {
            break;
        }
        if let Some(driver) = display.as_mut() {
            driver.progress()?;
        }
        let mut worker = Encoder {
            child: Some(
                hidden(helper())
                    .args([
                        if pattern { "pattern" } else { "monitor" },
                        &d.id.to_string(),
                        &w.to_string(),
                        &h.to_string(),
                        &fps.to_string(),
                        &bitrate.to_string(),
                        cursor,
                        &d.w.to_string(),
                        &d.h.to_string(),
                    ])
                    .stdout(Stdio::piped())
                    .stderr(
                        fs::OpenOptions::new()
                            .append(true)
                            .create(true)
                            .open(logfile())?,
                    )
                    .spawn()?,
            ),
            quarantine: &mut encoder_slot,
            state: &state,
        };
        let child = worker.child.as_mut().unwrap();
        let mut first_frame = FirstFrame::new(Instant::now());
        let mut meter = meter::Meter::start(child);
        let mut stdout = child.stdout.take().unwrap();
        // rx is dropped before worker on every exit (reverse declaration order),
        // releasing a reader blocked in send. Do not join a reader in pipe I/O.
        let (tx, rx) = sync_channel(1);
        thread::spawn(move || {
            while let Ok(p) = packet(&mut stdout) {
                if tx.send(p).is_err() {
                    break;
                }
            }
        });
        loop {
            if state.done.load(Ordering::Acquire)
                || duration != 0 && us() - start >= duration * 1000000
            {
                break 'restart;
            }
            if first_frame.expired(Instant::now()) {
                state.no_retry.store(true, Ordering::Release);
                log("Stopping capture: no first video frame from WGC within 8 s");
                return Err(
                    "capture did not send its first video frame; automatic reconnect stopped"
                        .into(),
                );
            }
            if let Some(driver) = display.as_mut()
                && let Err(error) = driver.progress()
            {
                log(&format!(
                    "Stopping capture after display helper loss: {error}"
                ));
                break 'restart;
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
            meter.rtt = meter.rtt.max(rtt);
            meter.update(child);
            if ping == 0 || us() - ping >= 750000 {
                ping = us();
                let mut buf = vec![];
                buf.extend(index.to_le_bytes());
                buf.extend(rtt.to_le_bytes());
                buf.extend(ping.to_le_bytes());
                buf.extend([0; 8]);
                transport(&state, send(s, DD_MSG_PING, 0, &buf))?;
            }
            let (kind, ts, mut p) = match rx.recv_timeout(Duration::from_millis(40)) {
                Ok(p) => p,
                Err(RecvTimeoutError::Timeout) => continue,
                Err(_) => {
                    state.no_retry.store(true, Ordering::Release);
                    return Err("WGC encoder stopped".into());
                }
            };
            if kind == 0 {
                let name = b"Windows H.264";
                let mut cfg = vec![1, 0];
                cfg.extend(w.to_le_bytes());
                cfg.extend(h.to_le_bytes());
                cfg.extend((fps as u16).to_le_bytes());
                cfg.extend(((bitrate / 1000) as u32).to_le_bytes());
                cfg.extend(u16::try_from(p.len())?.to_le_bytes());
                cfg.extend((name.len() as u16).to_le_bytes());
                cfg.extend(p);
                cfg.extend(name);
                transport(&state, send(s, DD_MSG_VIDEO_CONFIG, 0, &cfg))?;
            } else {
                let t = us();
                let len = (p.len() - 8) as u32;
                p[..4].copy_from_slice(&len.to_le_bytes());
                p[4] = DD_MSG_VIDEO_FRAME;
                p[5] = (kind == 2) as u8;
                p[8..12].copy_from_slice(&index.to_le_bytes());
                p[12..16].copy_from_slice(&ts.to_le_bytes());
                p[16..24].copy_from_slice(&t.to_le_bytes());
                transport(&state, s.write_all(&p))?;
                meter.peak = meter.peak.max(us() - t);
                index = index.wrapping_add(1);
                first_frame.sent = true;
                state.live.store(true, Ordering::Release);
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
            assert!(!state.live.load(Ordering::Acquire));
        }
    }
}
