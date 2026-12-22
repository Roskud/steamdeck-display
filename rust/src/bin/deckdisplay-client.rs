#[path = "deck/tx.rs"]
mod tx;

use deckdisplay::{ui::*, *};
use openh264::{decoder::Decoder, formats::YUVSource};
use sdl2::{
    controller::Button, event::Event, keyboard::Scancode as Key, pixels::PixelFormatEnum,
    rect::Rect,
};
use std::{
    io,
    net::{Shutdown, TcpListener, TcpStream, UdpSocket},
    sync::{
        Arc, Condvar, Mutex,
        atomic::{AtomicBool, AtomicU64, Ordering},
        mpsc::{SyncSender, sync_channel},
    },
    thread,
    time::Duration,
};

#[derive(Default)]
struct Wake {
    serial: AtomicU64,
    lock: Mutex<()>,
    ready: Condvar,
}
impl Wake {
    fn current(&self) -> u64 {
        self.serial.load(Ordering::Acquire)
    }
    fn notify(&self) {
        // Use the same mutex as the waiter. Otherwise a notification between
        // the serial check and Condvar::wait_timeout would be lost.
        let _guard = self.lock.lock().unwrap();
        self.serial.fetch_add(1, Ordering::AcqRel);
        self.ready.notify_all();
    }
    fn wait(&self, seen: u64, timeout: Duration) {
        let guard = self.lock.lock().unwrap();
        if self.current() == seen {
            let _ = self.ready.wait_timeout(guard, timeout).unwrap();
        }
    }
}
struct Frame {
    w: u32,
    h: u32,
    p: [Vec<u8>; 3],
    stride: (usize, usize, usize),
}
#[derive(Default)]
struct PictureCache(Option<Frame>);
impl PictureCache {
    fn upload(&mut self, fresh: Option<Frame>, restore: bool) -> (Option<&Frame>, Option<Frame>) {
        if let Some(frame) = fresh {
            let old = self.0.replace(frame);
            (self.0.as_ref(), old)
        } else if restore {
            (self.0.as_ref(), None)
        } else {
            (None, None)
        }
    }

    fn clear(&mut self) {
        self.0 = None;
    }
}

#[derive(Default)]
struct State {
    wake: Arc<Wake>,
    frame: Option<Frame>,
    spare: Option<Frame>,
    tx: Option<tx::Tx>,
    input_ready: bool,
    held: Vec<(u8, u8, i32)>,
    retry: tx::IdrRetry,
    count: u64,
    drop: u64,
    bytes: u64,
    decode: u64,
    host: String,
    transport: &'static str,
    serial: u64,
    rtt: u32,
}
type Shared = Arc<Mutex<State>>;
impl State {
    fn input(&mut self, kind: u8, id: u8, down: bool, x: i32, y: i32) {
        if !self.input_ready || self.tx.is_none() {
            return;
        }
        if matches!(kind, DD_IN_KEY | DD_IN_MOUSE_BUTTON) {
            let key = (kind, id, x);
            match (down, self.held.iter().position(|k| *k == key)) {
                (true, None) => self.held.push(key),
                (false, Some(index)) => {
                    self.held.remove(index);
                }
                _ => return,
            }
        }
        self.write(DD_MSG_INPUT, &input_packet(kind, id, down, x, y));
    }

    fn interrupt(&mut self, fingers: &mut TouchContacts) {
        if fingers.cancel() && fingers.epoch == (self.serial, true) {
            self.write(
                DD_MSG_INPUT,
                &input_packet(DD_IN_TOUCH_CANCEL, 0, false, 0, 0),
            );
        }
        while let Some((kind, id, x)) = self.held.pop() {
            self.write(DD_MSG_INPUT, &input_packet(kind, id, false, x, 0));
        }
    }

    fn write(&self, kind: u8, p: &[u8]) {
        if matches!(kind, DD_MSG_INPUT | DD_MSG_STATS) && !self.input_ready {
            return;
        }
        if let Some(tx) = &self.tx {
            tx.enqueue(kind, p);
        }
    }
    fn publish_picture(&mut self, frame: Frame) -> bool {
        // The socket reader can finish decoding a frame while the UI sends BYE.
        if self.tx.is_none() {
            return false;
        }
        if let Some(old) = self.frame.replace(frame) {
            self.spare = Some(old);
            self.drop += 1;
        }
        self.retry = tx::IdrRetry::default();
        self.wake.notify();
        true
    }
    fn take_picture(&mut self) -> Option<Frame> {
        let frame = self.frame.take();
        if self.tx.is_some() { frame } else { None }
    }
    fn bye(&mut self, reason: &str) -> Option<thread::JoinHandle<()>> {
        self.held.clear();
        self.input_ready = false;
        self.frame = None;
        let writer = self.tx.take().and_then(|tx| tx.finish(reason));
        self.wake.notify();
        writer
    }
}
fn session(mut stream: TcpStream, shared: &Shared, info: &str) -> io::Result<()> {
    stream.set_nodelay(true)?;
    stream.set_read_timeout(Some(Duration::from_secs(8)))?;
    stream.set_write_timeout(Some(Duration::from_millis(250)))?;
    let (kind, _, data) = recv(&mut stream)?;
    let msg = String::from_utf8_lossy(&data);
    if kind != DD_MSG_HELLO || val(&msg, "proto") != "1" || val(&msg, "role") != "host" {
        return Err(io::Error::other("invalid hello"));
    }
    let link = link(stream.local_addr()?.ip());
    let host = text(val(&msg, "name"));
    send(
        &mut stream,
        1,
        0,
        format!("proto=1\nrole=client\n{info}decoder=software\nlink={link}\n").as_bytes(),
    )?;
    {
        let mut a = shared.lock().unwrap();
        a.tx = Some(tx::Tx::start(&stream)?);
        a.serial += 1;
        a.host = host.clone();
        a.transport = link;
        a.rtt = 0;
        a.decode = 0;
        a.wake.notify();
    }
    let mut extra = vec![];
    let mut keyframe_buf = vec![];
    let mut decoder = None;
    let mut first = true;
    let mut packet = Vec::new();
    loop {
        let (t, flags, bytes) = recv_into(&mut stream, &mut packet)?;
        match t {
            DD_MSG_VIDEO_CONFIG if bytes.len() >= DD_VIDEO_CONFIG_FIXED && bytes[0] == 1 => {
                let n = le16(&bytes[12..]) as usize;
                if 16 + n + le16(&bytes[14..]) as usize != bytes.len() {
                    return Err(io::Error::other("invalid config"));
                }
                extra.clear();
                extra.extend_from_slice(&bytes[16..16 + n]);
                decoder = Some(Decoder::new().map_err(io::Error::other)?);
                let mut a = shared.lock().unwrap();
                a.input_ready = a.tx.is_some();
            }
            DD_MSG_VIDEO_FRAME if bytes.len() > DD_VIDEO_FRAME_FIXED => {
                let Some(d) = decoder.as_mut() else { continue };
                let start = us();
                let pkt = join_keyframe_packet(
                    &mut keyframe_buf,
                    &extra,
                    &bytes[DD_VIDEO_FRAME_FIXED..],
                    flags & DD_FLAG_KEYFRAME != 0,
                );
                let frame = d.decode(pkt).ok().flatten().and_then(|v| {
                    let (w, h) = v.dimensions();
                    if w > 4096 || h > 4096 || w * h == 0 {
                        return None;
                    }
                    let mut planes = shared
                        .lock()
                        .unwrap()
                        .spare
                        .take()
                        .map(|old| old.p)
                        .unwrap_or_default();
                    for (dst, src) in planes.iter_mut().zip([v.y(), v.u(), v.v()]) {
                        dst.clear();
                        dst.extend_from_slice(src);
                    }
                    Some(Frame {
                        w: w as u32,
                        h: h as u32,
                        p: planes,
                        stride: v.strides(),
                    })
                });
                let mut a = shared.lock().unwrap();
                a.count += 1;
                a.bytes += bytes.len() as u64;
                a.decode = us() - start;
                if let Some(frame) = frame {
                    if a.publish_picture(frame) && first {
                        eprintln!("picture from {host} over {link}");
                        first = false;
                    }
                } else if a.tx.is_some() && a.retry.failed(us()) {
                    a.write(DD_MSG_REQUEST_IDR, &[]);
                }
            }
            DD_MSG_PING if bytes.len() == DD_PING_SIZE => {
                let mut a = shared.lock().unwrap();
                a.rtt = le32(&bytes[4..]);
                bytes[4..8].fill(0);
                bytes[16..].copy_from_slice(&us().to_le_bytes());
                a.write(DD_MSG_PONG, bytes);
            }
            DD_MSG_BYE => return Ok(()),
            _ => {}
        }
    }
}
fn join_keyframe_packet<'a>(
    buf: &'a mut Vec<u8>,
    extra: &[u8],
    payload: &'a [u8],
    is_keyframe: bool,
) -> &'a [u8] {
    if is_keyframe && !extra.is_empty() {
        buf.clear();
        buf.reserve(extra.len() + payload.len());
        buf.extend_from_slice(extra);
        buf.extend_from_slice(payload);
        buf.as_slice()
    } else {
        payload
    }
}

fn is_interrupt_window_event(ev: sdl2::event::WindowEvent) -> bool {
    matches!(
        ev,
        sdl2::event::WindowEvent::FocusLost
            | sdl2::event::WindowEvent::Minimized
            | sdl2::event::WindowEvent::Hidden
    )
}

fn format_discovery_reply(info: &str, port: u16, state: &str) -> String {
    format!("{DD_DISCOVERY_REPLY}\n{info}port={port}\nstate={state}\n")
}

fn reject_busy(mut stream: TcpStream) {
    use io::Read;
    use std::time::Instant;

    let budget = Duration::from_millis(150);
    let deadline = Instant::now() + budget;
    if stream.set_write_timeout(Some(budget)).is_err()
        || send(&mut stream, DD_MSG_BYE, 0, b"busy").is_err()
    {
        return;
    }
    let _ = stream.shutdown(Shutdown::Write);

    // Hosts send HELLO immediately. Closing with unread bytes can reset
    // TCP before the host observes our BYE. Drain ordinary greeting bytes
    // with an aggregate time and byte bound, on the reject worker only.
    let mut buffer = [0; 1024];
    let mut remaining = 4096;
    while remaining > 0 {
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() || stream.set_read_timeout(Some(left)).is_err() {
            break;
        }
        let count = buffer.len().min(remaining);
        match stream.read(&mut buffer[..count]) {
            Ok(0) => break,
            Ok(n) => remaining -= n,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(_) => break,
        }
    }
}

fn dispatch_incoming(
    stream: TcpStream,
    busy: &AtomicBool,
    sessions: &SyncSender<TcpStream>,
    rejects: &SyncSender<TcpStream>,
) -> bool {
    if busy
        .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
        .is_err()
    {
        // A single rejection worker plus a small bounded queue keeps the
        // acceptor responsive and avoids a new thread for every busy reply.
        let _ = rejects.try_send(stream);
        return true;
    }
    if sessions.try_send(stream).is_err() {
        busy.store(false, Ordering::Release);
        return false;
    }
    true
}

fn listen(a: Shared, refresh: i32) -> io::Result<()> {
    let port = arg("--port").and_then(|x| x.parse().ok()).unwrap_or(PORT);
    let listener = TcpListener::bind((
        if flag("--local-test") {
            "127.0.0.1"
        } else {
            "0.0.0.0"
        },
        port,
    ))?;
    let name = text(
        &arg("--name")
            .or_else(|| std::env::var("DECKDISPLAY_NAME").ok())
            .unwrap_or("Steam Deck".into()),
    );
    let info = format!(
        "name={name}\nversion={VERSION}\ninstance={:x}\nmodel=Steam Deck\nwidth=1280\nheight=800\nrefresh={refresh}\n",
        std::process::id()
    );
    let busy = Arc::new(AtomicBool::new(false));
    if !flag("--no-discovery") {
        let sock = UdpSocket::bind(("0.0.0.0", port))?;
        let busy = busy.clone();
        let reply_idle = format_discovery_reply(&info, port, "idle").into_bytes();
        let reply_busy = format_discovery_reply(&info, port, "busy").into_bytes();
        thread::spawn(move || {
            let mut buf = [0; 512];
            loop {
                match sock.recv_from(&mut buf) {
                    Ok((n, peer)) => {
                        if buf[..n].starts_with(DD_DISCOVERY_PROBE.as_bytes()) {
                            let reply = if busy.load(Ordering::Acquire) {
                                &reply_busy
                            } else {
                                &reply_idle
                            };
                            let _ = sock.send_to(reply, peer);
                        }
                    }
                    Err(e)
                        if matches!(
                            e.kind(),
                            io::ErrorKind::Interrupted | io::ErrorKind::ConnectionReset
                        ) =>
                    {
                        continue;
                    }
                    Err(_) => break,
                }
            }
        });
    }
    // One session worker for the lifetime of the listener; a pending HELLO
    // also reserves the slot. Competing connections never accumulate.
    let (sessions, incoming) = sync_channel::<TcpStream>(1);
    let (rejects, rejected) = sync_channel::<TcpStream>(4);
    thread::Builder::new()
        .name("deck-busy-reply".into())
        .spawn(move || {
            for stream in rejected {
                reject_busy(stream);
            }
        })?;
    let active = busy.clone();
    thread::Builder::new()
        .name("deck-session".into())
        .spawn(move || {
            for stream in incoming {
                if let Ok(peer) = stream.peer_addr() {
                    eprintln!("incoming connection from {}", peer.ip())
                }
                if let Err(e) = session(stream, &a, &info) {
                    eprintln!("session ended: {e}")
                }
                {
                    let mut s = a.lock().unwrap();
                    s.frame = None;
                    s.input_ready = false;
                    s.held.clear();
                    s.retry = tx::IdrRetry::default();
                    // EOF can reach the former host before this worker finishes
                    // dropping Tx. Open the listener slot first: a replacement
                    // waits on this same worker instead of receiving a stale busy.
                    active.store(false, Ordering::Release);
                    s.tx = None;
                    s.wake.notify();
                }
            }
        })?;
    thread::Builder::new()
        .name("deck-listener".into())
        .spawn(move || {
            for stream in listener.incoming().flatten() {
                if !dispatch_incoming(stream, &busy, &sessions, &rejects) {
                    break;
                }
            }
        })?;
    Ok(())
}
fn input(a: &Shared, k: u8, id: u8, state: bool, x: i32, y: i32) {
    a.lock().unwrap().input(k, id, state, x, y);
}
fn input_packet(k: u8, id: u8, state: bool, x: i32, y: i32) -> [u8; DD_INPUT_EVENT_SIZE] {
    let mut p = [0; DD_INPUT_EVENT_SIZE];
    p[..3].copy_from_slice(&[k, id, state as u8]);
    p[4..8].copy_from_slice(&x.to_le_bytes());
    p[8..12].copy_from_slice(&y.to_le_bytes());
    p
}
fn usb(ru: bool) -> &'static str {
    let path =
        std::env::var("DECKDISPLAY_USB_STATE_FILE").unwrap_or("/run/deckdisplay/state".into());
    let raw = std::fs::read_to_string(path).unwrap_or_default();
    let (en, r) = match val(&raw, "state") {
        "connected" => ("connected to a PC", "подключено к ПК"),
        "ready" => ("ready", "готово"),
        "host" => ("port is a USB host", "режим хоста"),
        "failed" => ("the kernel did not start it", "ошибка запуска"),
        "no-controller" => ("no device-capable controller", "нет контроллера"),
        _ => ("not set up", "не настроено"),
    };
    static PREV: std::sync::Mutex<&str> = std::sync::Mutex::new("");
    let mut prev = PREV.lock().unwrap();
    if *prev != en {
        eprintln!("USB cable link: {en}");
        *prev = en
    }
    if ru { r } else { en }
}
fn main() -> Result<(), String> {
    if flag("--version") || flag("-V") {
        println!("{VERSION}");
        return Ok(());
    }
    let ru = arg("--lang")
        .or_else(|| std::env::var("DECKDISPLAY_LANG").ok())
        .or_else(|| std::env::var("LANG").ok())
        .unwrap_or_default()
        .starts_with("ru");
    let tr = |en, rus| if ru { rus } else { en };
    let sdl = sdl2::init()?;
    let video = sdl.video()?;
    eprintln!(
        "DeckDisplay SDL video backend: {}",
        video.current_video_driver()
    );
    let mut saw_touchscreen_down = false;
    if !flag("--local-test") {
        video.disable_screen_saver();
    }
    sdl2::hint::set("SDL_TOUCH_MOUSE_EVENTS", "0");
    sdl2::hint::set("SDL_MOUSE_TOUCH_EVENTS", "0");
    let mut win = video.window("DeckDisplay", 1280, 800);
    if !flag("--windowed") {
        win.fullscreen_desktop();
    }
    let mut c = win
        .position_centered()
        .build()
        .map_err(|e| e.to_string())?
        .into_canvas()
        .build()
        .map_err(|e| e.to_string())?;
    c.set_logical_size(1280, 800).map_err(|e| e.to_string())?;
    let refresh = video
        .current_display_mode(0)
        .map(|d| d.refresh_rate)
        .unwrap_or(60)
        .clamp(60, 120);
    unsafe {
        sdl2::sys::SDL_SetYUVConversionMode(
            sdl2::sys::SDL_YUV_CONVERSION_MODE::SDL_YUV_CONVERSION_BT709,
        )
    }
    let tc = c.texture_creator();
    let mut font = Font::new(&tc);
    let mut tex = None;
    let mut displayed = PictureCache::default();
    let mut events = sdl.event_pump()?;
    let pad = sdl.game_controller()?;
    let mut pads = vec![];
    let a = Shared::default();
    let wake = a.lock().unwrap().wake.clone();
    listen(a.clone(), refresh).map_err(|e| e.to_string())?;
    let shot = arg("--screenshot");
    let after = arg("--screenshot-after")
        .and_then(|v| v.parse().ok())
        .unwrap_or(0u64);
    let timeout = arg("--test-timeout")
        .and_then(|v| v.parse::<u64>().ok())
        .unwrap_or(0);
    let mut menu = flag("--test-menu");
    let mut stats = flag("--stats");
    let mut choice = 0;
    let mut fingers = TouchContacts::default();
    let mut test_touches = None;
    let mut serial = 0;
    let mut rendered = 0;
    let mut size = (0, 0);
    let mut last = 0;
    let mut baseline = (0, 0);
    let mut report = String::new();
    let mut cable = usb(ru);
    let mut usb_label = format!("USB   {cable}");
    let footer_label = format!(
        "{}     /     v{VERSION}",
        tr("Three fingers for menu", "Три пальца для меню")
    );
    let mut dirty = true;
    let mut active = false;
    let mut last_ui = 0;
    let mut last_picture = 0;
    let mut quiet = false;
    'app: loop {
        // Capture before inspecting State: anything published during this pass
        // changes the serial and makes the wait below return immediately.
        let wake_seen = wake.current();
        let mut action = None;
        let mut restore_picture = false;
        for event in test_touches
            .take()
            .into_iter()
            .flatten()
            .chain(events.poll_iter())
        {
            let was_menu = menu;
            dirty |= menu;
            match event {
                Event::Quit { .. } => break 'app,
                Event::Window { win_event, .. } if is_interrupt_window_event(win_event) => {
                    a.lock().unwrap().interrupt(&mut fingers);
                    dirty = true;
                }
                Event::Window { .. } | Event::RenderTargetsReset { .. } => dirty = true,
                Event::RenderDeviceReset { .. } => restore_picture = true,
                Event::ControllerDeviceAdded { which, .. } => {
                    if let Ok(p) = pad.open(which) {
                        pads.push(p)
                    }
                }
                Event::ControllerDeviceRemoved { which, .. } => {
                    pads.retain(|p| p.instance_id() != which)
                }
                Event::ControllerButtonDown { button, .. } => {
                    if pads
                        .iter()
                        .any(|p| p.button(Button::Back) && p.button(Button::Start))
                    {
                        menu = !menu;
                        dirty = true
                    } else if menu {
                        match button {
                            Button::DPadDown => choice = (choice + 1) % 4,
                            Button::DPadUp => choice = (choice + 3) % 4,
                            Button::A => action = Some(choice),
                            Button::B => menu = false,
                            _ => {}
                        }
                    }
                }
                Event::KeyDown {
                    scancode: Some(k),
                    keymod,
                    repeat: false,
                    ..
                } => {
                    if k == Key::M
                        && keymod.bits() & 0xc0 != 0
                        && keymod.bits() & 0x300 != 0
                        && keymod.bits() & 3 != 0
                    {
                        menu = !menu;
                        dirty = true
                    } else if menu || !active {
                        match k {
                            Key::Escape => {
                                menu = !menu;
                                dirty = true
                            }
                            Key::Up => choice = (choice + 3) % 4,
                            Key::Down => choice = (choice + 1) % 4,
                            Key::Return => action = Some(choice),
                            Key::Q => break 'app,
                            Key::S => action = Some(1),
                            _ => {}
                        }
                    } else {
                        input(&a, 9, 0, true, k as i32, 0)
                    }
                }
                Event::KeyUp {
                    scancode: Some(k), ..
                } => input(&a, 9, 0, false, k as i32, 0),
                Event::MouseMotion { which, x, y, .. } if which != u32::MAX && !menu => input(
                    &a,
                    5,
                    0,
                    false,
                    x.clamp(0, 1279) * 65535 / 1279,
                    y.clamp(0, 799) * 65535 / 799,
                ),
                Event::MouseButtonDown {
                    which,
                    mouse_btn,
                    x,
                    y,
                    ..
                } if which != u32::MAX => {
                    if menu {
                        action = hit(x, y)
                    } else if active {
                        input(&a, 7, mouse_btn as u8, true, 0, 0)
                    } else {
                        menu = true;
                        dirty = true
                    }
                }
                Event::MouseButtonUp {
                    which, mouse_btn, ..
                } if which != u32::MAX => input(&a, 7, mouse_btn as u8, false, 0, 0),
                Event::MouseWheel { x, y, .. } if !menu => input(&a, 8, 0, false, x * 120, y * 120),
                Event::FingerDown { .. } | Event::FingerMotion { .. } | Event::FingerUp { .. } => {
                    if !saw_touchscreen_down
                        && matches!(&event, Event::FingerDown { touch_id, .. } if *touch_id != -1)
                        && !flag("--test-touch")
                    {
                        saw_touchscreen_down = true;
                        eprintln!("DeckDisplay received a touchscreen press from SDL");
                    }
                    let s = a.lock().unwrap();
                    let ready = s.tx.is_some() && s.input_ready;
                    match fingers.route(s.serial, ready, menu, &event) {
                        TouchAction::None => {}
                        TouchAction::MenuHit(hit) => action = hit,
                        TouchAction::OpenMenu => {
                            menu = true;
                            dirty = true;
                            s.write(
                                DD_MSG_INPUT,
                                &input_packet(DD_IN_TOUCH_CANCEL, 0, false, 0, 0),
                            );
                        }
                        TouchAction::Send(kind, slot, x, y) => s.write(
                            DD_MSG_INPUT,
                            &input_packet(kind, slot, kind != DD_IN_TOUCH_UP, x, y),
                        ),
                    }
                }
                _ => {}
            }
            if menu && !was_menu {
                a.lock().unwrap().interrupt(&mut fingers);
            }
        }
        if let Some(i) = action {
            dirty = true;
            menu = false;
            match i {
                1 => stats = !stats,
                2 => {
                    let _ = a.lock().unwrap().bye("user");
                }
                3 => break 'app,
                _ => {}
            }
        }
        let now = us();
        if timeout > 0 && now > timeout * 1000000 {
            return Err("timeout".into());
        }
        if restore_picture {
            // SDL invalidated every renderer texture, including the font atlas.
            tex = None;
            font = Font::new(&tc);
            dirty = true;
        }
        let frame = {
            let mut s = a.lock().unwrap();
            if serial != s.serial || active != s.tx.is_some() {
                serial = s.serial;
                active = s.tx.is_some();
                dirty = true;
                tex = None;
                displayed.clear();
                last_picture = now;
                report.clear();
                baseline = (rendered, s.bytes);
                last = now;
                size = (0, 0);
                sdl.mouse().show_cursor(!active);
            }
            if s.retry.poll(now) {
                s.write(DD_MSG_REQUEST_IDR, &[])
            }
            if now - last >= 1000000 {
                let elapsed = now - last;
                if active {
                    let fps = (rendered - baseline.0) * 1_000_000 / elapsed;
                    let rate = (s.bytes - baseline.1) as f64 * 8. / elapsed as f64;
                    let decode = s.decode as f64 / 1000.;
                    let rtt = s.rtt as f64 / 1000.;
                    report = format!(
                        "{}x{}   {fps} FPS   {} TCP   {rate:.1} Mbps   RTT {rtt:.1} ms   CPU {decode:.1} ms",
                        size.0, size.1, s.transport
                    );
                    if s.input_ready {
                        let line = format!(
                            "fps={fps}\nmbit={rate:.1}\ndecode_ms={decode:.2}\ndropped={}\ndecoder=CPU\nqueue=0\n",
                            s.drop
                        );
                        s.write(DD_MSG_STATS, line.as_bytes());
                    }
                    dirty |= stats;
                } else {
                    let next_cable = usb(ru);
                    if next_cable != cable {
                        cable = next_cable;
                        usb_label = format!("USB   {cable}");
                        dirty = true;
                    }
                }
                baseline = (rendered, s.bytes);
                last = now;
            }
            s.take_picture()
        };
        let new_picture = frame.is_some();
        let (upload, recycle) = displayed.upload(frame, restore_picture);
        if let Some(f) = upload {
            if tex.is_none() || size != (f.w, f.h) {
                size = (f.w, f.h);
                tex = Some(
                    tc.create_texture_streaming(PixelFormatEnum::IYUV, f.w, f.h)
                        .map_err(|e| e.to_string())?,
                )
            }
            tex.as_mut()
                .unwrap()
                .update_yuv(
                    None, &f.p[0], f.stride.0, &f.p[1], f.stride.1, &f.p[2], f.stride.2,
                )
                .map_err(|e| e.to_string())?;
            dirty = true;
        }
        if let Some(old) = recycle {
            a.lock().unwrap().spare = Some(old);
        }
        if new_picture {
            last_picture = now;
            rendered += 1;
            if rendered == 1 && flag("--test-touch") {
                // Exercise the same SDL event dispatch as a real gesture.
                test_touches = Some(
                    [(1, 0.25), (2, 0.4), (2, 0.5), (3, 0.5)]
                        .map(|(k, x)| finger_event(k, 0, 1, x, x)),
                );
            }
        }
        let gap = tex.is_some() && now.saturating_sub(last_picture) >= 3_000_000;
        dirty |= gap != quiet;
        quiet = gap;
        if tex.is_none() && now - last_ui > 66000 {
            dirty = true
        }
        if !dirty {
            // Decoded frames and connection transitions wake the UI directly.
            // The short bound only covers SDL input and periodic UI/statistics;
            // it replaces the former active-stream 1 ms polling loop.
            wake.wait(
                wake_seen,
                Duration::from_millis(if active || menu { 16 } else { 20 }),
            );
            continue;
        }
        dirty = false;
        last_ui = now;
        c.set_draw_color(rgb(BG));
        c.clear();
        if let Some(v) = &tex {
            c.copy(v, None, None)?;
            if let Some(label) = frame_overlay(quiet, stats, ru, &report) {
                let width = if stats { 1020 } else { 360 };
                panel(&mut c, Rect::new(18, 20, width, 68), 14, 0x0a1220);
                font.draw(&mut c, label, 38, 38, 22, MINT, false)
            }
        } else {
            panel(&mut c, Rect::new(184, 120, 912, 550), 38, PANEL);
            logo(&mut c, 482, 187);
            font.draw(&mut c, "DeckDisplay", 550, 188, 38, WHITE, false);
            let pulse = ((now as f32 / 320000.).sin() * 5.) as i32 + 18;
            panel(
                &mut c,
                Rect::new(640 - pulse, 307 - pulse, 2 * pulse as u32, 2 * pulse as u32),
                pulse,
                0x174354,
            );
            panel(&mut c, Rect::new(631, 298, 18, 18), 9, MINT);
            font.draw(
                &mut c,
                if active {
                    tr("Waiting for first frame", "Ожидание первого кадра")
                } else {
                    tr("Ready to connect", "Готов к подключению")
                },
                640,
                354,
                48,
                WHITE,
                true,
            );
            font.draw(
                &mut c,
                if active {
                    tr(
                        "Check the display on your PC",
                        "Проверь дисплей на компьютере",
                    )
                } else {
                    tr(
                        "Open DeckDisplay on your PC",
                        "Открой DeckDisplay на компьютере",
                    )
                },
                640,
                435,
                26,
                MUTED,
                true,
            );
            font.draw(&mut c, &usb_label, 640, 530, 22, CYAN, true);
            font.draw(&mut c, &footer_label, 640, 602, 20, MUTED, true);
        }
        if menu {
            c.set_blend_mode(sdl2::render::BlendMode::Blend);
            c.set_draw_color(sdl2::pixels::Color::RGBA(0, 3, 10, 190));
            c.fill_rect(None)?;
            panel(&mut c, Rect::new(326, 178, 628, 464), 34, PANEL);
            font.draw(&mut c, "DeckDisplay", 640, 208, 38, WHITE, true);
            for (i, label) in [
                tr("Resume", "Продолжить"),
                tr("Toggle stats", "Статистика"),
                tr("Disconnect", "Отключиться"),
                tr("Quit", "Выйти"),
            ]
            .iter()
            .enumerate()
            {
                let y = 288 + i as i32 * 80;
                panel(
                    &mut c,
                    Rect::new(365, y, 550, 66),
                    16,
                    if choice == i { BLUE } else { FIELD },
                );
                font.draw(&mut c, label, 398, y + 15, 26, WHITE, false);
            }
        }
        if let Some(path) = &shot {
            if rendered >= after {
                screenshot(&mut c, path)?;
                break;
            }
        }
        c.present();
    }
    let (writer, count, dropped) = {
        let mut s = a.lock().unwrap();
        (s.bye("quit"), s.count, s.drop)
    };
    if let Some(writer) = writer {
        // This is process exit; SDL has already stopped. Never wait here
        // while holding the state lock needed by the network receiver.
        let _ = writer.join();
    }
    println!(
        "RESULT rendered={rendered} received={count} dropped={dropped} decoder=CPU size={}x{} queue=0",
        size.0, size.1
    );
    Ok(())
}
#[derive(Debug, PartialEq, Eq)]
enum TouchAction {
    None,
    MenuHit(Option<usize>),
    OpenMenu,
    Send(u8, u8, i32, i32),
}

#[derive(Default)]
struct TouchContacts {
    epoch: (u64, bool),
    fingers: [Option<(i64, i64)>; 10],
}

impl TouchContacts {
    fn cancel(&mut self) -> bool {
        let had_fingers = self.fingers.iter().any(Option::is_some);
        self.fingers.fill(None);
        had_fingers
    }

    fn route(&mut self, serial: u64, ready: bool, menu: bool, event: &Event) -> TouchAction {
        if self.epoch != (serial, ready) {
            // No MOVE or UP may outlive the session/readiness of its DOWN.
            self.epoch = (serial, ready);
            self.cancel();
        }
        let (kind, device, finger, x, y) = match *event {
            Event::FingerDown {
                touch_id,
                finger_id,
                x,
                y,
                ..
            } => (DD_IN_TOUCH_DOWN, touch_id, finger_id, x, y),
            Event::FingerMotion {
                touch_id,
                finger_id,
                x,
                y,
                ..
            } => (DD_IN_TOUCH_MOVE, touch_id, finger_id, x, y),
            Event::FingerUp {
                touch_id,
                finger_id,
                x,
                y,
                ..
            } => (DD_IN_TOUCH_UP, touch_id, finger_id, x, y),
            _ => return TouchAction::None,
        };
        // SDL_MOUSE_TOUCHID is reserved for its mouse-to-touch emulation.
        if device == -1 {
            return TouchAction::None;
        }
        if menu {
            return if kind == DD_IN_TOUCH_DOWN {
                TouchAction::MenuHit(hit((x * 1280.) as i32, (y * 800.) as i32))
            } else {
                TouchAction::None
            };
        }
        let key = (device, finger);
        let slot = if kind == DD_IN_TOUCH_DOWN {
            if self.fingers.contains(&Some(key)) {
                return TouchAction::None;
            }
            let Some(slot) = self.fingers.iter().position(Option::is_none) else {
                return TouchAction::None;
            };
            self.fingers[slot] = Some(key);
            if self.fingers.iter().flatten().count() >= 3 {
                self.fingers.fill(None);
                return TouchAction::OpenMenu;
            }
            slot
        } else {
            let Some(slot) = self.fingers.iter().position(|v| *v == Some(key)) else {
                return TouchAction::None;
            };
            if kind == DD_IN_TOUCH_UP {
                self.fingers[slot] = None;
            }
            slot
        };
        if ready {
            TouchAction::Send(kind, slot as u8, norm(x), norm(y))
        } else {
            TouchAction::None
        }
    }
}

fn finger_event(kind: u8, touch_id: i64, finger_id: i64, x: f32, y: f32) -> Event {
    match kind {
        DD_IN_TOUCH_DOWN => Event::FingerDown {
            timestamp: 0,
            touch_id,
            finger_id,
            x,
            y,
            dx: 0.,
            dy: 0.,
            pressure: 1.,
        },
        DD_IN_TOUCH_MOVE => Event::FingerMotion {
            timestamp: 0,
            touch_id,
            finger_id,
            x,
            y,
            dx: 0.,
            dy: 0.,
            pressure: 1.,
        },
        _ => Event::FingerUp {
            timestamp: 0,
            touch_id,
            finger_id,
            x,
            y,
            dx: 0.,
            dy: 0.,
            pressure: 0.,
        },
    }
}

// A quiet capture can be a static desktop, not necessarily a failure.
// Still surface the absence of new frames even with statistics disabled.
fn frame_overlay(quiet: bool, stats: bool, ru: bool, report: &str) -> Option<&str> {
    if quiet {
        Some(if ru {
            "Нет новых кадров"
        } else {
            "No new frames"
        })
    } else {
        stats.then_some(report)
    }
}

#[cfg(test)]
mod overlay_tests {
    use super::*;

    #[test]
    fn quiet_capture_is_visible_without_optional_statistics() {
        assert_eq!(
            frame_overlay(true, false, true, ""),
            Some("Нет новых кадров")
        );
        assert_eq!(frame_overlay(true, false, false, ""), Some("No new frames"));
        assert_eq!(
            frame_overlay(true, true, false, "60 FPS"),
            Some("No new frames")
        );
    }

    #[test]
    fn new_frames_restore_the_users_statistics_preference() {
        assert_eq!(frame_overlay(false, false, false, "60 FPS"), None);
        assert_eq!(frame_overlay(false, true, false, "60 FPS"), Some("60 FPS"));
    }

    #[test]
    fn keyframe_packet_reuses_buffer_without_growing_again() {
        let mut buf = Vec::new();
        let extra = [0u8, 0, 0, 1, 0x67, 0x42];
        let payload = [0u8, 0, 0, 1, 0x65, 0x88];
        let non_key = join_keyframe_packet(&mut buf, &extra, &payload, false);
        assert_eq!(non_key, &payload);
        assert_eq!(buf.capacity(), 0);

        let key1 = join_keyframe_packet(&mut buf, &extra, &payload, true);
        assert_eq!(key1, &[0, 0, 0, 1, 0x67, 0x42, 0, 0, 0, 1, 0x65, 0x88]);
        let cap_after_first = buf.capacity();

        let key2 = join_keyframe_packet(&mut buf, &extra, &payload, true);
        assert_eq!(key2, &[0, 0, 0, 1, 0x67, 0x42, 0, 0, 0, 1, 0x65, 0x88]);
        assert_eq!(buf.capacity(), cap_after_first);
    }

    #[test]
    fn window_hidden_also_interrupts_held_inputs() {
        assert!(is_interrupt_window_event(
            sdl2::event::WindowEvent::FocusLost
        ));
        assert!(is_interrupt_window_event(
            sdl2::event::WindowEvent::Minimized
        ));
        assert!(is_interrupt_window_event(sdl2::event::WindowEvent::Hidden));
        assert!(!is_interrupt_window_event(sdl2::event::WindowEvent::Shown));
    }

    #[test]
    fn discovery_reply_preserves_wire_format() {
        let reply = format_discovery_reply("name=Deck\n", 47800, "idle");
        assert_eq!(reply, "DECKDISPLAY!1\nname=Deck\nport=47800\nstate=idle\n");
    }
}

fn norm(x: f32) -> i32 {
    (x.clamp(0., 1.) * 65535.).round() as i32
}
fn hit(x: i32, y: i32) -> Option<usize> {
    if (365..915).contains(&x) && (288..608).contains(&y) {
        Some(((y - 288) / 80) as usize)
    } else {
        None
    }
}

#[cfg(test)]
mod wake_tests {
    use super::*;
    use std::time::Instant;

    #[test]
    fn published_notification_does_not_wait_for_the_timeout() {
        let wake = Wake::default();
        let seen = wake.current();
        wake.notify();
        let start = Instant::now();
        wake.wait(seen, Duration::from_secs(2));
        assert!(start.elapsed() < Duration::from_millis(100));
        assert!(wake.current() > seen);
    }

    #[test]
    fn concurrent_notification_wakes_a_waiting_renderer() {
        let wake = Arc::new(Wake::default());
        let seen = wake.current();
        let sender = wake.clone();
        let notify = thread::spawn(move || {
            thread::sleep(Duration::from_millis(20));
            sender.notify();
        });
        let start = Instant::now();
        wake.wait(seen, Duration::from_secs(2));
        notify.join().unwrap();
        assert!(start.elapsed() < Duration::from_millis(500));
        assert!(wake.current() > seen);
    }

    #[test]
    fn bounded_wait_handles_periodic_work_without_a_notification() {
        let wake = Wake::default();
        let seen = wake.current();
        let start = Instant::now();
        wake.wait(seen, Duration::from_millis(30));
        assert!(start.elapsed() >= Duration::from_millis(20));
        assert_eq!(wake.current(), seen);
    }
}

#[cfg(test)]
mod input_transport_tests {
    use super::*;

    #[test]
    fn listener_rejects_competing_host_without_replacing_active_session() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let busy = AtomicBool::new(false);
        let (sessions, incoming) = sync_channel::<TcpStream>(1);
        let (rejects, rejected) = sync_channel::<TcpStream>(4);
        let worker = thread::spawn(move || {
            for stream in rejected {
                reject_busy(stream);
            }
        });
        let first = TcpStream::connect(address).unwrap();
        let (accepted, peer) = listener.accept().unwrap();
        assert_eq!(peer, first.local_addr().unwrap());
        assert!(dispatch_incoming(accepted, &busy, &sessions, &rejects));
        let active = incoming.try_recv().unwrap();
        for _ in 0..50 {
            let mut competing = TcpStream::connect(address).unwrap();
            competing
                .set_read_timeout(Some(Duration::from_secs(2)))
                .unwrap();
            send(
                &mut competing,
                DD_MSG_HELLO,
                0,
                b"proto=1\nrole=host\nname=competing host\n",
            )
            .unwrap();
            let (accepted, _) = listener.accept().unwrap();
            assert!(dispatch_incoming(accepted, &busy, &sessions, &rejects));
            assert_eq!(
                recv(&mut competing).unwrap(),
                (DD_MSG_BYE, 0, b"busy".to_vec())
            );
            assert!(incoming.try_recv().is_err());
            assert_eq!(active.peer_addr().unwrap(), first.local_addr().unwrap());
        }
        drop(active);
        busy.store(false, Ordering::Release);
        let replacement = TcpStream::connect(address).unwrap();
        let (accepted, _) = listener.accept().unwrap();
        assert!(dispatch_incoming(accepted, &busy, &sessions, &rejects));
        assert_eq!(
            incoming.try_recv().unwrap().peer_addr().unwrap(),
            replacement.local_addr().unwrap()
        );
        drop(rejects);
        worker.join().unwrap();
    }

    #[test]
    fn focus_loss_cancels_touch_and_releases_only_forwarded_presses_once() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let client = TcpStream::connect(listener.local_addr().unwrap()).unwrap();
        let (mut host, _) = listener.accept().unwrap();
        host.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
        let mut state = State {
            tx: Some(tx::Tx::start(&client).unwrap()),
            input_ready: true,
            ..State::default()
        };
        let mut fingers = TouchContacts::default();
        let down = finger_event(DD_IN_TOUCH_DOWN, 0, 7, 0.5, 0.5);
        fingers.route(0, true, false, &down);
        state.input(DD_IN_KEY, 0, true, 42, 0);
        state.input(DD_IN_MOUSE_BUTTON, 1, true, 0, 0);
        state.interrupt(&mut fingers);
        state.interrupt(&mut fingers);
        state.input(DD_IN_KEY, 0, false, 42, 0);
        state.input(DD_IN_MOUSE_BUTTON, 1, false, 0, 0);
        let writer = state.bye("user").unwrap();
        for expected in [
            input_packet(DD_IN_KEY, 0, true, 42, 0),
            input_packet(DD_IN_MOUSE_BUTTON, 1, true, 0, 0),
            input_packet(DD_IN_TOUCH_CANCEL, 0, false, 0, 0),
            input_packet(DD_IN_MOUSE_BUTTON, 1, false, 0, 0),
            input_packet(DD_IN_KEY, 0, false, 42, 0),
        ] {
            assert_eq!(
                recv(&mut host).unwrap(),
                (DD_MSG_INPUT, 0, expected.to_vec())
            );
        }
        assert_eq!(recv(&mut host).unwrap().0, DD_MSG_BYE);
        writer.join().unwrap();
    }

    #[test]
    fn touch_no_release_or_move_without_down_across_video_readiness_or_sessions() {
        let mut contacts = TouchContacts::default();
        let down = finger_event(DD_IN_TOUCH_DOWN, 0, 1, 0.25, 0.5);
        let motion = finger_event(DD_IN_TOUCH_MOVE, 0, 1, 0.25, 0.5);
        let up = finger_event(DD_IN_TOUCH_UP, 0, 1, 0.25, 0.5);
        assert_eq!(contacts.route(1, false, false, &down), TouchAction::None);
        assert_eq!(contacts.route(1, true, false, &motion), TouchAction::None);
        assert_eq!(contacts.route(1, true, false, &up), TouchAction::None);
        assert_eq!(
            contacts.route(1, true, false, &down),
            TouchAction::Send(DD_IN_TOUCH_DOWN, 0, 16384, 32768),
        );
        assert_eq!(contacts.route(2, true, false, &up), TouchAction::None);
    }

    #[test]
    fn touch_tap_keeps_device_identity_and_local_menu_cancels_contacts() {
        let mut contacts = TouchContacts::default();
        let event = |kind, device| finger_event(kind, device, 7, 0.5, 0.5);
        let send = |kind, slot| TouchAction::Send(kind, slot, 32768, 32768);
        assert_eq!(
            contacts.route(1, true, false, &event(DD_IN_TOUCH_DOWN, -1)),
            TouchAction::None
        );
        assert_eq!(
            contacts.route(1, true, false, &event(DD_IN_TOUCH_DOWN, 0)),
            send(DD_IN_TOUCH_DOWN, 0)
        );
        assert_eq!(
            contacts.route(1, true, false, &event(DD_IN_TOUCH_UP, 0)),
            send(DD_IN_TOUCH_UP, 0)
        );
        assert_eq!(
            contacts.route(1, true, false, &event(DD_IN_TOUCH_DOWN, 0)),
            send(DD_IN_TOUCH_DOWN, 0)
        );
        assert_eq!(
            contacts.route(1, true, false, &event(DD_IN_TOUCH_DOWN, 1)),
            send(DD_IN_TOUCH_DOWN, 1)
        );
        assert_eq!(
            contacts.route(1, true, false, &event(DD_IN_TOUCH_DOWN, 2)),
            TouchAction::OpenMenu
        );
        assert_eq!(
            contacts.route(1, true, true, &event(DD_IN_TOUCH_DOWN, 3)),
            TouchAction::MenuHit(Some(1))
        );
        assert_eq!(
            contacts.route(1, true, false, &event(DD_IN_TOUCH_UP, 1)),
            TouchAction::None
        );
        assert_eq!(
            contacts.route(1, true, false, &event(DD_IN_TOUCH_DOWN, 1)),
            send(DD_IN_TOUCH_DOWN, 0)
        );
        assert!(
            contacts.cancel(),
            "opening via gamepad or keyboard also cancels a held finger"
        );
        assert_eq!(
            contacts.route(1, true, false, &event(DD_IN_TOUCH_UP, 1)),
            TouchAction::None
        );
    }

    fn picture() -> Frame {
        Frame {
            w: 2,
            h: 2,
            p: [vec![16; 4], vec![128], vec![128]],
            stride: (2, 1, 1),
        }
    }

    #[test]
    fn renderer_reset_can_restore_the_last_picture_without_an_incoming_frame() {
        let mut cache = PictureCache::default();
        assert!(cache.upload(None, true).0.is_none());
        let (upload, recycle) = cache.upload(Some(picture()), false);
        assert!(upload.is_some());
        assert!(recycle.is_none());
        assert!(cache.upload(None, false).0.is_none());

        // An idle source may not send another frame when SDL resets its device.
        let (upload, recycle) = cache.upload(None, true);
        assert_eq!(upload.map(|f| f.p[0].as_slice()), Some(&[16; 4][..]));
        assert!(recycle.is_none());
        assert!(cache.upload(Some(picture()), false).1.is_some());

        // A new connection must never restore the previous host's picture.
        cache.clear();
        assert!(cache.upload(None, true).0.is_none());
    }

    #[test]
    fn local_disconnect_discards_queued_picture_before_returning_to_idle() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let client = TcpStream::connect(listener.local_addr().unwrap()).unwrap();
        client
            .set_write_timeout(Some(Duration::from_millis(250)))
            .unwrap();
        let (mut host, _) = listener.accept().unwrap();
        host.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
        let mut state = State {
            tx: Some(tx::Tx::start(&client).unwrap()),
            input_ready: true,
            ..State::default()
        };
        assert!(state.publish_picture(picture()));
        assert!(state.frame.is_some());
        let writer = state.bye("user").unwrap();
        assert_eq!(recv(&mut host).unwrap(), (DD_MSG_BYE, 0, b"user".to_vec()));
        writer.join().unwrap();
        assert!(state.frame.is_none());
        assert!(!state.publish_picture(picture()), "late decode after BYE");
        assert!(state.take_picture().is_none());

        // The UI handoff also refuses a queued picture if its connection ended.
        state.frame = Some(picture());
        assert!(state.take_picture().is_none());
        assert!(state.frame.is_none());
    }

    #[test]
    fn loopback_does_not_send_unconfigured_input_and_drains_controls_before_bye() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let client = TcpStream::connect(listener.local_addr().unwrap()).unwrap();
        client
            .set_write_timeout(Some(Duration::from_millis(250)))
            .unwrap();
        let (mut host, _) = listener.accept().unwrap();
        host.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
        let mut state = State {
            tx: Some(tx::Tx::start(&client).unwrap()),
            ..State::default()
        };
        let mut event = [0; DD_INPUT_EVENT_SIZE];
        event[..3].copy_from_slice(&[DD_IN_KEY, 0, 1]);
        state.write(DD_MSG_INPUT, &event); // ignored before VIDEO_CONFIG
        state.write(DD_MSG_STATS, b"not configured");
        state.write(DD_MSG_PONG, b"pong");
        state.input_ready = true;
        state.write(DD_MSG_INPUT, &event);
        event[2] = 0;
        state.write(DD_MSG_INPUT, &event);
        let writer = state.bye("user").unwrap();
        assert_eq!(recv(&mut host).unwrap(), (DD_MSG_PONG, 0, b"pong".to_vec()));
        let (kind, _, payload) = recv(&mut host).unwrap();
        assert_eq!((kind, payload[2]), (DD_MSG_INPUT, 1));
        assert_eq!(recv(&mut host).unwrap(), (DD_MSG_INPUT, 0, event.to_vec()));
        assert_eq!(recv(&mut host).unwrap(), (DD_MSG_BYE, 0, b"user".to_vec()));
        writer.join().unwrap();
        assert!(!state.input_ready && state.tx.is_none());
    }
}
