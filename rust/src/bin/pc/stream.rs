use super::*;
use std::sync::mpsc::{RecvTimeoutError, sync_channel};
use windows_sys::Win32::System::Power::*;
struct Awake;
impl Drop for Awake {
    fn drop(&mut self) {
        unsafe {
            SetThreadExecutionState(ES_CONTINUOUS);
        }
    }
}
struct Encoder(Child);
impl Drop for Encoder {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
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
pub fn start(address: SocketAddr, settings: Value, state: Arc<Signals>) -> Result<()> {
    let mut connection = Link(TcpStream::connect_timeout(
        &address,
        Duration::from_secs(3),
    )?);
    let s = &mut connection.0;
    s.set_nodelay(true)?;
    s.set_read_timeout(Some(Duration::from_secs(8)))?;
    s.set_write_timeout(Some(Duration::from_secs(2)))?;
    send(
        s,
        1,
        0,
        format!(
            "proto=1\nrole=host\nname={}\nversion={VERSION}\n",
            text(&std::env::var("COMPUTERNAME").unwrap_or("PC".into()))
        )
        .as_bytes(),
    )?;
    let (kind, _, data) = recv(s)?;
    let hello = String::from_utf8_lossy(&data);
    if kind != 1 || val(&hello, "role") != "client" || val(&hello, "proto") != "1" {
        return Err("incompatible Deck".into());
    }
    if state.done.load(Ordering::Acquire) {
        return Ok(());
    }
    let pattern = flag("--test-pattern");
    if pattern && !address.ip().is_loopback() {
        return Err("only loopback".into());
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
        display = Some(win::Display::start()?);
        let d = win::virtual_screen(&before)?;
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
    let mut fps = settings["fps"].as_u64().unwrap_or(60).clamp(15, 60);
    if let Ok(hz) = val(&hello, "refresh").parse::<u64>() {
        fps = fps.min(hz.clamp(15, 60))
    }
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
    let signals = state.clone();
    let target = d.clone();
    thread::spawn(move || input::Input::run(reader, target, settings, signals));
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
        let mut worker = Encoder(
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
        );
        let mut meter = meter::Meter::start(&worker.0);
        let mut stdout = worker.0.stdout.take().unwrap();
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
            if let Some(proc) = display.as_mut() {
                if proc.0.try_wait()?.is_some() {
                    log("Stopping capture after display helper loss");
                    break 'restart;
                }
            }
            if state.idr.swap(false, Ordering::AcqRel) && us() - restarted >= 1500000 {
                restarted = us();
                continue 'restart;
            }
            let rtt = state.rtt.load(Ordering::Relaxed);
            meter.rtt = meter.rtt.max(rtt);
            meter.update(&worker.0);
            if ping == 0 || us() - ping >= 750000 {
                ping = us();
                let mut buf = vec![];
                buf.extend(index.to_le_bytes());
                buf.extend(rtt.to_le_bytes());
                buf.extend(ping.to_le_bytes());
                buf.extend([0; 8]);
                send(s, DD_MSG_PING, 0, &buf)?;
            }
            let (kind, ts, mut p) = match rx.recv_timeout(Duration::from_millis(40)) {
                Ok(p) => p,
                Err(RecvTimeoutError::Timeout) => continue,
                Err(_) => return Err("WGC encoder stopped".into()),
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
                send(s, DD_MSG_VIDEO_CONFIG, 0, &cfg)?;
            } else {
                let t = us();
                let len = (p.len() - 8) as u32;
                p[..4].copy_from_slice(&len.to_le_bytes());
                p[4] = DD_MSG_VIDEO_FRAME;
                p[5] = (kind == 2) as u8;
                p[8..12].copy_from_slice(&index.to_le_bytes());
                p[12..16].copy_from_slice(&ts.to_le_bytes());
                p[16..24].copy_from_slice(&t.to_le_bytes());
                s.write_all(&p)?;
                meter.peak = meter.peak.max(us() - t);
                index = index.wrapping_add(1);
                state.live.store(true, Ordering::Release);
            }
        }
    }
    log(&format!("Stopping capture after {index} frames"));
    let _ = send(s, 7, 0, b"disconnect");
    Ok(())
}
