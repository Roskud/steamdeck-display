use super::*;
use deckdisplay::ui::*;
use progress::Stage;
use sdl2::{event::Event, keyboard::Scancode as Key, rect::Rect};
use std::sync::mpsc::{Sender, channel};
fn save(cfg: &mut Value) -> Result<()> {
    win::display_prefs::save_settings_atomic(cfg)
}
fn save_before_virtual_capture(cfg: &mut Value) -> Result<()> {
    win::display_prefs::save_settings_atomic(cfg)
}

fn should_render_frame(hidden: bool, preview: bool) -> bool {
    !hidden || preview
}

fn hidden_poll_sleep_ms(active: bool, searching: bool, busy: bool) -> u64 {
    if searching || busy {
        25
    } else if active {
        100
    } else {
        150
    }
}

fn guard_ended_virtual_capture(extend: bool, failure: bool, errored: bool, no_retry: bool) -> bool {
    extend && (failure || (errored && no_retry))
}

fn mode_required(cfg: &Value, has_driver: bool) -> bool {
    cfg["capture_guard"] == true
        || match cfg["virtual_display"].as_bool() {
            Some(extend) => extend && !has_driver,
            None => true,
        }
}

fn manual_address_complete(input: &str) -> bool {
    input.is_empty() || address(input).is_some()
}

fn push_manual_address(input: &mut String, text: &str) {
    for ch in text.chars() {
        if input.len() < MAX_MANUAL_ADDRESS_LEN && (ch.is_ascii_hexdigit() || ".:[]".contains(ch)) {
            input.push(ch);
        }
    }
}

fn discover(settings: &Value) -> Result<Option<SocketAddr>> {
    let manual = settings["manual_address"].as_str().and_then(address);
    let last = settings["last_address"].as_str().and_then(address);
    let sock = UdpSocket::bind(if manual.is_some_and(|a| a.is_ipv6()) {
        "[::]:0"
    } else {
        "0.0.0.0:0"
    })?;
    if manual.is_none_or(|a| a.is_ipv4()) {
        sock.set_broadcast(true)?;
    }
    sock.set_read_timeout(Some(Duration::from_millis(450)))?;
    let mut targets = vec![];
    if let Some(addr) = manual {
        targets.push(addr)
    } else {
        for a in ["10.77.77.2", "169.254.77.2", "255.255.255.255"] {
            targets.push(address(a).unwrap())
        }
        if let Some(addr) = last {
            targets.push(addr)
        }
    }
    let probe = b"DECKDISPLAY?1\nname=DeckDisplay\n";
    for addr in targets {
        let _ = sock.send_to(probe, addr);
    }
    let start = us();
    let mut buf = [0; 1536];
    let mut found = None;
    while us() - start < 550000 {
        let Ok((n, peer)) = sock.recv_from(&mut buf) else {
            break;
        };
        if manual.is_some_and(|a| a.ip() != peer.ip()) {
            continue;
        }
        let msg = String::from_utf8_lossy(&buf[..n]);
        if !msg.starts_with("DECKDISPLAY!1\n") || val(&msg, "state") == "busy" {
            continue;
        }
        let port = val(&msg, "port").parse().unwrap_or(PORT);
        found = Some(SocketAddr::new(peer.ip(), port));
        if manual.is_some() || link(peer.ip()) == "usb" || last == found {
            break;
        }
    }
    Ok(found)
}
enum Msg {
    Found(u64, Option<SocketAddr>),
    End(Result<()>),
    Update(Result<Option<(PathBuf, String)>>),
    OrphanParkDone {
        reason: &'static str,
        err: Option<String>,
    },
    DisplayChangeDone,
}
const DISCOVER_INTERVAL_US: u64 = 10_000_000;
const SEARCH_INTERVAL_US: u64 = 1_800_000;
const ORPHAN_PARK_RETRY_US: u64 = 3_000_000;
const DISPLAY_CHANGE_DEBOUNCE_US: u64 = 200_000;
const MAX_MANUAL_ADDRESS_LEN: usize = 47;

struct InFlightGuard(Arc<AtomicBool>);
impl Drop for InFlightGuard {
    fn drop(&mut self) {
        self.0.store(false, Ordering::Release);
    }
}

#[derive(Default)]
struct DisplayChangeDebouncer {
    due_at: Option<u64>,
    extend_active: bool,
}

impl DisplayChangeDebouncer {
    fn schedule(&mut self, now: u64, extend_active: bool) {
        self.due_at = Some(now.saturating_add(DISPLAY_CHANGE_DEBOUNCE_US));
        self.extend_active = extend_active;
    }

    fn take_ready(&mut self, now: u64) -> Option<bool> {
        if let Some(due) = self.due_at
            && now >= due
        {
            self.due_at = None;
            return Some(self.extend_active);
        }
        None
    }
}

fn can_launch_stream(extend: bool, park_in_flight: bool) -> bool {
    !extend || !park_in_flight
}

fn apply_startup_minimize(lifecycle: &mut tray::Lifecycle, requested: bool) -> bool {
    if requested && lifecycle.tray_available {
        lifecycle.hidden = true;
        lifecycle.hide_count = lifecycle.hide_count.saturating_add(1);
        true
    } else {
        false
    }
}

fn try_spawn_orphan_park(
    in_flight: &Arc<AtomicBool>,
    tx: &Sender<Msg>,
    reason: &'static str,
) -> bool {
    if in_flight
        .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
        .is_err()
    {
        return false;
    }
    let flag = in_flight.clone();
    let tx = tx.clone();
    thread::spawn(move || {
        let _guard = InFlightGuard(flag);
        let err = win::vdd::park_if_orphaned(reason)
            .err()
            .map(|e| e.to_string());
        let _ = tx.send(Msg::OrphanParkDone { reason, err });
    });
    true
}

fn try_spawn_display_change(
    in_flight: &Arc<AtomicBool>,
    tx: &Sender<Msg>,
    extend_active: bool,
) -> bool {
    if in_flight
        .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
        .is_err()
    {
        return false;
    }
    let flag = in_flight.clone();
    let tx = tx.clone();
    thread::spawn(move || {
        let _guard = InFlightGuard(flag);
        win::display_prefs::on_display_change(extend_active);
        let _ = tx.send(Msg::DisplayChangeDone);
    });
    true
}

fn should_retry_orphan_park(has_active: bool, pending: bool, now: u64, next_retry: u64) -> bool {
    !has_active && pending && now >= next_retry
}

fn retry_delay_us(attempt: u32) -> u64 {
    SEARCH_INTERVAL_US << attempt.min(3)
}

#[derive(Default)]
struct Intent {
    generation: u64,
    blocked: bool,
    retries: u32,
}
impl Intent {
    fn invalidate(&mut self) {
        self.generation = self.generation.wrapping_add(1);
    }
    fn allow(&mut self) {
        self.invalidate();
        self.blocked = false;
        self.retries = 0;
    }
    fn stop(&mut self) {
        self.invalidate();
        self.blocked = true;
        self.retries = 0;
    }
    fn accepts(&self, discovery: u64) -> bool {
        !self.blocked && self.generation == discovery
    }
    fn end(&mut self, retryable: bool, no_retry: bool, stable_session: bool) -> u64 {
        if self.blocked || no_retry || !retryable {
            self.stop();
            return 0;
        }
        if stable_session {
            self.retries = 0;
        }
        let delay = retry_delay_us(self.retries);
        self.retries = self.retries.saturating_add(1);
        delay
    }
}

fn update(tx: Sender<Msg>) {
    thread::spawn(move || {
        let _ = tx.send(Msg::Update(ota::check()));
    });
}
const C_BG: u32 = 0x0d1012;
const C_CARD: u32 = 0x15191e;
const C_FIELD: u32 = 0x1b2128;
const C_BORDER: u32 = 0x28303a;
const C_TEXT: u32 = 0xf1f3ef;
const C_MUTED: u32 = 0x9ba6ad;
const C_ACCENT: u32 = 0xc7f36b;
const C_ACCENT_HOVER: u32 = 0xd5f78c;
const C_ACCENT_DARK: u32 = 0x25311c;
const C_TEAL: u32 = 0x72c7c4;
const C_MINT: u32 = 0x6fd1a0;
const C_WARN: u32 = 0xf0b85c;

fn mix_color(a: u32, b: u32, t: f32) -> u32 {
    let t = t.clamp(0.0, 1.0);
    let mix = |shift| {
        let av = ((a >> shift) & 0xffu32) as f32;
        let bv = ((b >> shift) & 0xffu32) as f32;
        (av + (bv - av) * t).round() as u32
    };
    (mix(16) << 16) | (mix(8) << 8) | mix(0)
}

fn outline_panel(c: &mut sdl2::render::WindowCanvas, r: Rect, rad: i32, fill: u32, border: u32) {
    panel(c, r, rad, border);
    let inner = Rect::new(
        r.x + 1,
        r.y + 1,
        r.width().saturating_sub(2),
        r.height().saturating_sub(2),
    );
    panel(c, inner, (rad - 1).max(0), fill);
}

fn text_y_center(center_y: i32, size: i32) -> i32 {
    (center_y as f32 - 0.70 * size as f32).round() as i32
}

fn frame_button(
    c: &mut sdl2::render::WindowCanvas,
    f: &mut Font,
    r: Rect,
    text: &str,
    size: i32,
    fill: u32,
    border: u32,
    text_color: u32,
) {
    if border == fill {
        panel(c, r, 13, fill);
    } else {
        outline_panel(c, r, 13, fill, border);
    }
    f.draw_bold(
        c,
        text,
        r.center().x,
        text_y_center(r.center().y, size),
        size,
        text_color,
        true,
    );
}

fn switch_track(c: &mut sdl2::render::WindowCanvas, x: i32, y: i32, on: bool) {
    if on {
        panel(c, Rect::new(x, y, 46, 26), 13, C_ACCENT);
        circle(c, x + 33, y + 13, 10, 0x1c260f);
    } else {
        outline_panel(c, Rect::new(x, y, 46, 26), 13, C_FIELD, C_BORDER);
        circle(c, x + 13, y + 13, 9, 0xb8c2cb);
    }
}

fn brand_mark(c: &mut sdl2::render::WindowCanvas, x: i32, y: i32) {
    panel(c, Rect::new(x, y, 42, 42), 12, C_ACCENT);
    panel(c, Rect::new(x + 8, y + 10, 26, 17), 4, 0x1a220e);
    panel(c, Rect::new(x + 18, y + 27, 6, 3), 1, 0x1a220e);
    panel(c, Rect::new(x + 12, y + 30, 18, 2), 1, 0x1a220e);
    panel(c, Rect::new(x + 12, y + 14, 11, 4), 2, C_TEAL);
}

fn mode_icon(
    c: &mut sdl2::render::WindowCanvas,
    x: i32,
    y: i32,
    extend: bool,
    color: u32,
    surface: u32,
) {
    if extend {
        outline_panel(c, Rect::new(x, y, 26, 19), 4, surface, color);
        panel(c, Rect::new(x + 9, y + 21, 8, 2), 1, color);
        outline_panel(c, Rect::new(x + 18, y + 6, 16, 21), 4, surface, C_ACCENT);
        panel(c, Rect::new(x + 23, y + 29, 6, 2), 1, color);
    } else {
        outline_panel(c, Rect::new(x + 5, y + 5, 24, 18), 4, surface, color);
        outline_panel(c, Rect::new(x, y, 24, 18), 4, surface, color);
        panel(c, Rect::new(x + 8, y + 20, 8, 2), 1, color);
    }
}

#[allow(clippy::too_many_arguments)]
fn status_title_label(
    ru: bool,
    stopping: bool,
    needs_mode: bool,
    failure: Option<Stage>,
    stage: Option<Stage>,
    intent_blocked: bool,
    has_device: bool,
) -> &'static str {
    let tr = |en: &'static str, rus: &'static str| -> &'static str { if ru { rus } else { en } };
    if stopping {
        tr("Stopping session", "Остановка сеанса")
    } else if needs_mode {
        tr("Choose how the screens work", "Выберите режим экрана")
    } else if failure.is_some() {
        tr("Connection interrupted", "Соединение прервано")
    } else if let Some(stage) = stage {
        match stage {
            Stage::Client => tr("Waiting for your Deck", "Ожидаем Steam Deck"),
            Stage::Display => tr("Preparing virtual display", "Подготовка дисплея"),
            Stage::FirstFrame => tr("Starting video", "Запуск видеопотока"),
            Stage::Live => tr("Streaming to your Deck", "Идёт трансляция"),
            Stage::Quiet => tr("Picture stopped updating", "Картинка не обновляется"),
        }
    } else if intent_blocked {
        tr("Ready when you are", "Готов к подключению")
    } else if has_device {
        tr("Steam Deck is ready", "Steam Deck найден")
    } else {
        tr("Looking for Steam Deck", "Ищу Steam Deck")
    }
}

fn hero_detail(
    ru: bool,
    device: Option<SocketAddr>,
    needs_mode: bool,
    has_driver: bool,
    failure: Option<Stage>,
    recovery_pending: bool,
) -> String {
    let tr = |en: &'static str, rus: &'static str| -> &'static str { if ru { rus } else { en } };
    if needs_mode && !has_driver && failure.is_none() {
        tr(
            "Virtual display is unavailable. Mirror works now.",
            "Виртуальный монитор недоступен. Можно дублировать экран.",
        )
        .to_string()
    } else if let Some(reason) = failure {
        match reason {
            Stage::Display => tr("Display is not available", "Дисплей недоступен"),
            Stage::Client => tr("Deck stopped responding", "Deck перестал отвечать"),
            Stage::FirstFrame => tr(
                "Windows did not deliver the first frame",
                "Windows не передала первый кадр",
            ),
            Stage::Live | Stage::Quiet => tr(
                "Video stream stopped. Reconnect is safe.",
                "Видеопоток прерван. Можно безопасно переподключиться.",
            ),
        }
        .to_string()
    } else if recovery_pending {
        tr(
            "Choose a screen mode to resume safely",
            "Выберите режим, чтобы продолжить безопасно",
        )
        .to_string()
    } else if needs_mode {
        tr(
            "Select Mirror or Extend below",
            "Выберите Дублировать или Расширить ниже",
        )
        .to_string()
    } else if let Some(d) = device {
        let net = match link(d.ip()) {
            "usb" => "USB",
            "local" => tr("Local link", "Локальный канал"),
            _ => "Wi-Fi",
        };
        format!("{net}  ·  {}", d.ip())
    } else {
        tr(
            "Open DeckDisplay on the Deck, or enter its address below.",
            "Откройте DeckDisplay на Steam Deck или введите адрес ниже.",
        )
        .to_string()
    }
}

fn advance_blend(current: f32, target: f32, dt: f32) -> f32 {
    let next = current + (target - current) * (dt.max(0.0) * 14.0).min(1.0);
    if (target - next).abs() < 0.002 {
        target
    } else {
        next
    }
}

fn settings_row_rect(index: usize) -> Rect {
    Rect::new(32, 102 + index as i32 * 68, 696, 68)
}

fn draw_value(c: &mut sdl2::render::WindowCanvas, f: &mut Font, y: i32, text: &str, active: bool) {
    let r = Rect::new(600, y + 20, 104, 33);
    let fill = if active { C_ACCENT_DARK } else { C_FIELD };
    frame_button(
        c,
        f,
        r,
        text,
        13,
        fill,
        fill,
        if active { C_ACCENT } else { C_TEXT },
    );
}

fn pointer_position(c: &sdl2::render::WindowCanvas, x: i32, y: i32) -> (i32, i32) {
    let (mut logical_x, mut logical_y) = (0.0, 0.0);
    unsafe {
        sdl2::sys::SDL_RenderWindowToLogical(c.raw(), x, y, &mut logical_x, &mut logical_y);
    }
    (logical_x.round() as i32, logical_y.round() as i32)
}

pub fn run(mut cfg: Value) -> Result<()> {
    use windows_sys::Win32::{Foundation::*, System::Threading::*};
    let mutex = unsafe {
        CreateMutexW(
            std::ptr::null(),
            0,
            win::wide("DeckDisplay.SingleInstance").as_ptr(),
        )
    };
    if !mutex.is_null() && unsafe { GetLastError() } == ERROR_ALREADY_EXISTS {
        tray::signal_existing_instance();
        unsafe {
            CloseHandle(mutex);
        }
        return Ok(());
    }
    let sdl = sdl2::init()?;
    let video = sdl.video()?;
    video.enable_screen_saver();
    let mut window = video.window("DeckDisplay", 760, 550);
    window.position_centered().resizable().allow_highdpi();
    let preview = arg("--screenshot");
    let start_minimized = preview.is_none() && flag("--minimized");
    if preview.is_some() || start_minimized {
        window.hidden();
    }
    let mut window = window.build()?;
    window
        .set_minimum_size(570, 413)
        .map_err(|e| e.to_string())?;
    let mut c = window.into_canvas().software().build()?;
    c.set_logical_size(760, 550).map_err(|e| e.to_string())?;
    let tc = c.texture_creator();
    let mut f = Font::new(&tc);
    let mut events = sdl.event_pump()?;
    let (tx, rx) = channel();
    let mut busy = false;
    let mut next = 0;
    let mut device: Option<SocketAddr> = None;
    let mut report_status = None;
    let mut active: Option<Arc<Signals>> = None;
    let mut intent = Intent::default();
    let mut failure = None;
    let mut searching = false;
    let mut editing = false;
    let mut advanced = flag("--settings");
    let mut ip = cfg["manual_address"].as_str().unwrap_or("").to_string();
    let mut ru = cfg["language"] == "ru"
        || (cfg["language"].is_null()
            && std::env::var("LANG").unwrap_or_default().starts_with("ru"));
    let mut auto = cfg["auto_connect"].as_bool().unwrap_or(!ip.is_empty());
    let has_driver = win::installed();
    let mut next_orphan_retry = 0u64;
    let park_in_flight = Arc::new(AtomicBool::new(false));
    let display_change_in_flight = Arc::new(AtomicBool::new(false));
    let mut display_change = DisplayChangeDebouncer::default();
    if preview.is_none() && has_driver {
        try_spawn_orphan_park(&park_in_flight, &tx, "startup");
    }
    let mut extend = cfg["virtual_display"] == true;
    let mut mode_blend = if extend { 1.0f32 } else { 0.0f32 };
    let mut previous_tick = us();
    let mut needs_mode = mode_required(&cfg, has_driver);
    let mut recovery_pending = cfg["capture_guard"] == true;
    let mut updater = 0;
    let mut ready = None;
    let installed = ota::installed();
    let mut install_requested = false;
    let mut updates = installed && cfg["auto_update"].as_bool().unwrap_or(true);
    let mut next_check = if updates { 3000000 } else { u64::MAX };
    let mut dirty = true;
    let mut painted = 0;
    let mut close = false;
    let tray_host = if preview.is_none() {
        tray::TrayHost::attach("DeckDisplay", tray::TrayState::Idle, ru)
    } else {
        None
    };
    let mut tray_host = tray_host;
    let mut lifecycle = tray::Lifecycle::new(
        tray_host
            .as_ref()
            .is_some_and(tray::TrayHost::tray_available),
    );
    if start_minimized && !apply_startup_minimize(&mut lifecycle, true) {
        if let Some(t) = &tray_host {
            t.restore_window();
        } else {
            c.window_mut().show();
        }
    }
    let mut hover = (0, 0);
    let main = Rect::new(520, 142, 180, 54);
    let copy = Rect::new(36, 294, 334, 76);
    let mode = Rect::new(390, 294, 334, 76);
    let settings = Rect::new(612, 28, 116, 38);
    let check = Rect::new(528, 486, 200, 40);
    let edit = Rect::new(32, 400, 434, 54);
    let toggle = Rect::new(482, 400, 246, 54);
    let rows = [
        "draw_cursor",
        "touch_mode",
        "allow_input",
        "auto_update",
        "language",
    ];
    let mut previous = None;
    let mut deferred_connect: Option<SocketAddr> = None;
    let mut reconnect_after_stop = false;
    let mut reconnect_addr: Option<SocketAddr> = None;
    let mut frame_tex: Option<sdl2::render::Texture<'_>> = None;
    let mut frame_size = (0u32, 0u32);
    loop {
        let now = us();
        let dt = now.saturating_sub(previous_tick) as f32 / 1_000_000.0;
        previous_tick = now;
        let target_blend = if extend { 1.0f32 } else { 0.0f32 };
        if (target_blend - mode_blend).abs() > 0.001 {
            mode_blend = advance_blend(mode_blend, target_blend, dt);
            dirty = true;
        } else {
            mode_blend = target_blend;
        }
        if preview.is_none()
            && !close
            && !park_in_flight.load(Ordering::Acquire)
            && should_retry_orphan_park(
                active.is_some(),
                win::vdd::orphan_park_pending(),
                now,
                next_orphan_retry,
            )
            && try_spawn_orphan_park(&park_in_flight, &tx, "retry")
        {
            next_orphan_retry = now + ORPHAN_PARK_RETRY_US;
        }
        if preview.is_none()
            && !close
            && let Some(ext) = display_change.take_ready(now)
            && !try_spawn_display_change(&display_change_in_flight, &tx, ext)
        {
            display_change.schedule(now, ext);
        }
        if preview.is_none() && !close {
            if !intent.blocked && !needs_mode && !busy && active.is_none() && now >= next {
                busy = true;
                let tx = tx.clone();
                let opts = cfg.clone();
                let generation = intent.generation;
                thread::spawn(move || {
                    let _ = tx.send(Msg::Found(generation, discover(&opts).unwrap_or(None)));
                });
            }
            if now >= next_check && updater != 1 && ready.is_none() {
                next_check = now + 86400000000;
                updater = 1;
                update(tx.clone());
                dirty = true
            }
        }
        let mut connect = deferred_connect.take();
        let main_was_active = active.is_some();
        let was_searching = searching;
        for msg in rx.try_iter() {
            dirty = true;
            match msg {
                Msg::Found(generation, addr) => {
                    busy = false;
                    if !intent.accepts(generation) {
                        continue;
                    }
                    device = addr;
                    searching = addr.is_none() && (searching || auto);
                    next = now
                        + if searching || auto {
                            SEARCH_INTERVAL_US
                        } else {
                            DISCOVER_INTERVAL_US
                        };
                    if auto
                        && intent.accepts(generation)
                        && active.is_none()
                        && addr.is_some()
                        && !editing
                        && !close
                    {
                        let trusted = addr.is_some_and(|a| {
                            link(a.ip()) == "usb"
                                || !ip.is_empty()
                                || cfg["last_address"].as_str().and_then(address) == Some(a)
                        });
                        if trusted {
                            connect = addr
                        }
                    }
                }
                Msg::End(result) => {
                    if let Some(t) = &tray_host {
                        t.set_active_stream(None);
                    }
                    let state = active.take().expect("only an active stream can end");
                    failure = if intent.blocked {
                        None
                    } else if state.virtual_failure.load(Ordering::Acquire) {
                        Some(Stage::Display)
                    } else if result.is_err() || state.retryable.load(Ordering::Acquire) {
                        Some(if state.retryable.load(Ordering::Acquire) {
                            Stage::Client
                        } else {
                            state.progress.lock().unwrap().stage(now)
                        })
                    } else {
                        None
                    };
                    if extend {
                        if guard_ended_virtual_capture(
                            extend,
                            state.virtual_failure.load(Ordering::Acquire),
                            result.is_err(),
                            state.no_retry.load(Ordering::Acquire),
                        ) {
                            // Persist deliberate recovery after an unsafe virtual attempt.
                            cfg["capture_guard"] = true.into();
                            apply_capture_recovery(&mut cfg);
                            recovery_pending = true;
                            needs_mode = true;
                            auto = false;
                            extend = false;
                            intent.stop();
                            connect = None;
                            save(&mut cfg)?;
                        } else {
                            // End follows the stream's complete driver teardown.
                            cfg["virtual_session_open"] = false.into();
                            save(&mut cfg)?;
                        }
                    }
                    if let Err(e) = result {
                        log(&format!("session: {e}"))
                    }
                    device = None;
                    next = now
                        + intent.end(
                            state.retryable.load(Ordering::Acquire),
                            state.no_retry.load(Ordering::Acquire),
                            state
                                .first_live_at
                                .get()
                                .is_some_and(|at| at.elapsed() >= Duration::from_secs(30)),
                        );
                }
                Msg::Update(result) => match result {
                    Ok(Some(data)) => {
                        ready = Some(data);
                        updater = 3
                    }
                    Ok(None) => updater = 2,
                    Err(e) => {
                        log(&format!("update: {e}"));
                        updater = 4
                    }
                },
                Msg::OrphanParkDone { reason, err } => {
                    if let Some(error) = err {
                        log(&format!("VDD cleanup ({reason}) deferred: {error}"));
                        next_orphan_retry = now + ORPHAN_PARK_RETRY_US;
                    }
                }
                Msg::DisplayChangeDone => {}
            }
        }
        let mut commit = false;
        for event in events.poll_iter() {
            // Keyboard activation shares the same guards and cleanup as taps.
            let activation = match event {
                Event::MouseButtonDown { x, y, .. } => Some(pointer_position(&c, x, y)),
                Event::KeyDown {
                    scancode: Some(key),
                    repeat: false,
                    ..
                } if !editing
                    && (!advanced || (key == Key::Escape && (active.is_some() || searching))) =>
                {
                    let target = match key {
                        Key::Num1 => Some(copy),
                        Key::Num2 => Some(mode),
                        Key::Return | Key::Space => Some(main),
                        Key::Escape if active.is_some() || searching => {
                            advanced = false;
                            Some(main)
                        }
                        _ => None,
                    };
                    target.map(|r| (r.center().x, r.center().y))
                }
                _ => None,
            };
            match event {
                Event::Quit { .. } => match lifecycle.on_close_request() {
                    tray::CloseAction::HideToTray => {
                        if let Some(t) = &tray_host {
                            t.hide_window();
                        }
                    }
                    tray::CloseAction::ExitApp => {
                        lifecycle.on_explicit_exit();
                        if let Some(t) = &tray_host {
                            t.set_exit_on_close(true);
                        }
                        intent.stop();
                        searching = false;
                        connect = None;
                        close = true;
                    }
                },
                Event::KeyDown {
                    scancode: Some(Key::F8),
                    repeat: false,
                    ..
                } => {
                    // Only fixed fields. Do not copy config, addresses, logs or input events.
                    let p = active.as_ref().map(|s| *s.progress.lock().unwrap());
                    let snapshot = json!({
                        "version": VERSION,
                        "mode": if needs_mode {"unset"} else if extend {"extend"} else {"mirror"},
                        "phase": p.map(|x|format!("{:?}",x.stage(now))),
                        "failed_phase": failure.map(|x:Stage|format!("{x:?}")),
                        "size":p.map(|x|x.size),
                        "sent_fps":p.and_then(|x|if x.stage(now)==Stage::Quiet {Some(0)} else {x.fps}),
                        "transport":device.map(|x|link(x.ip())),
                        "rtt_us":active.as_ref().map(|s|s.rtt.load(Ordering::Relaxed)),
                        "tray_hidden": lifecycle.hidden,
                        "tray_available": lifecycle.tray_available,
                        "orphan_park_pending": win::vdd::orphan_park_pending()
                    });
                    report_status = Some((
                        now,
                        fs::write(config().join("diagnostics.json"), snapshot.to_string()).is_ok(),
                    ));
                    dirty = true;
                }
                Event::Window { .. } => dirty = true,
                Event::MouseMotion { x, y, .. } => {
                    hover = pointer_position(&c, x, y);
                    dirty = true;
                }
                Event::TextInput { text, .. } if editing => {
                    push_manual_address(&mut ip, &text);
                    dirty = true;
                }
                Event::KeyDown {
                    scancode: Some(k), ..
                } if activation.is_none() => {
                    dirty = true;
                    match k {
                        Key::Escape => {
                            advanced = false;
                            editing = false;
                            ip = cfg["manual_address"].as_str().unwrap_or("").to_string();
                            video.text_input().stop();
                        }
                        Key::Backspace if editing => {
                            ip.pop();
                        }
                        Key::Return if editing => commit = true,
                        _ => {}
                    }
                }
                _ if activation.is_some() => {
                    dirty = true;
                    let at = |r: Rect| r.contains_point(activation.unwrap());
                    if editing {
                        commit = true;
                        continue;
                    }
                    if at(settings) {
                        advanced = !advanced
                    } else if at(check) {
                        if !installed {
                            if let Err(e) = ota::open_releases() {
                                log(&format!("update: {e}"));
                            }
                        } else if ready.is_some() && active.is_none() {
                            install_requested = true;
                            lifecycle.on_update_install();
                            if let Some(t) = &tray_host {
                                t.set_exit_on_close(true);
                            }
                            close = true;
                        } else if updater != 1 && ready.is_none() {
                            updater = 1;
                            update(tx.clone());
                            next_check = now + 86400000000
                        }
                    } else if advanced {
                        for (i, key) in rows.iter().enumerate() {
                            if at(settings_row_rect(i)) {
                                match *key {
                                    "language" => {
                                        ru = !ru;
                                        cfg[*key] = json!(if ru { "ru" } else { "en" })
                                    }
                                    "touch_mode" => {
                                        cfg[*key] = json!(match cfg[*key].as_str() {
                                            Some("mouse") => "off",
                                            Some("off") => "touch",
                                            _ => "mouse",
                                        })
                                    }
                                    "auto_update" if !installed => continue,
                                    "auto_update" => {
                                        updates = !updates;
                                        cfg[*key] = updates.into();
                                        next_check = if updates { now } else { u64::MAX }
                                    }
                                    _ => cfg[*key] = (!cfg[*key].as_bool().unwrap_or(true)).into(),
                                }
                                save(&mut cfg)?;
                            }
                        }
                    } else if at(main) {
                        let clicked_quiet = active
                            .as_ref()
                            .is_some_and(|s| s.progress.lock().unwrap().stage(now) == Stage::Quiet);
                        if clicked_quiet {
                            reconnect_addr = device
                                .or_else(|| address(&ip))
                                .or_else(|| cfg["last_address"].as_str().and_then(address));
                            reconnect_after_stop = reconnect_addr.is_some();
                            searching = false;
                            connect = None;
                            if let Some(s) = &active {
                                s.done.store(true, Ordering::Release);
                            }
                        } else if main_was_active || active.is_some() || was_searching || searching
                        {
                            reconnect_after_stop = false;
                            reconnect_addr = None;
                            searching = false;
                            intent.stop();
                            connect = None;
                            if let Some(s) = &active {
                                s.done.store(true, Ordering::Release);
                            }
                        } else if !needs_mode {
                            intent.allow();
                            connect = device
                                .or_else(|| address(&ip))
                                .or_else(|| cfg["last_address"].as_str().and_then(address));
                            if connect.is_none() {
                                next = 0;
                                searching = true;
                                failure = None;
                            }
                        }
                    } else if at(toggle) && !recovery_pending {
                        auto = !auto;
                        searching = false;
                        if !auto && let Some(state) = &active {
                            // Disabling Auto cancels any current resume intent;
                            // re-enabling applies to the next supervisor.
                            state.allow_resume.store(false, Ordering::Release);
                        }
                        cfg["auto_connect"] = auto.into();
                        connect = None;
                        if auto {
                            intent.allow();
                            next = 0;
                        } else {
                            intent.stop();
                        }
                        save(&mut cfg)?
                    } else if active.is_none() {
                        if at(mode) || at(copy) {
                            intent.allow();
                            connect = None;
                            searching = false;
                            failure = None;
                            next = 0;
                            needs_mode = at(mode) && !has_driver;
                            if needs_mode {
                                continue;
                            }
                            extend = at(mode);
                            cfg["virtual_display"] = extend.into();
                            if recovery_pending {
                                recovery_pending = false;
                                cfg["capture_guard"] = false.into();
                                cfg["virtual_session_open"] = false.into();
                            }
                            save(&mut cfg)?
                        }
                        if at(edit) {
                            searching = false;
                            editing = true;
                            connect = None;
                            video.text_input().start()
                        }
                    }
                }
                _ => {}
            }
        }
        let tray_events = tray_host
            .as_ref()
            .map(tray::TrayHost::poll_events)
            .unwrap_or_default();
        for tev in tray_events {
            match tev {
                tray::TrayEvent::HideToTray => {
                    if !lifecycle.should_exit() && lifecycle.tray_available {
                        lifecycle.hidden = true;
                        lifecycle.hide_count = lifecycle.hide_count.saturating_add(1);
                    }
                }
                tray::TrayEvent::Restore => {
                    lifecycle.on_restore();
                    if let Some(t) = &tray_host {
                        t.restore_window();
                    }
                    dirty = true;
                    painted = 0;
                }
                tray::TrayEvent::ShowMenu => {
                    let cmd = tray_host
                        .as_ref()
                        .and_then(|t| t.show_context_menu(ru, active.is_some() || searching));
                    match cmd {
                        Some(tray::CMD_OPEN) => {
                            lifecycle.on_restore();
                            if let Some(t) = &tray_host {
                                t.restore_window();
                            }
                            dirty = true;
                            painted = 0;
                        }
                        Some(tray::CMD_TOGGLE) => {
                            dirty = true;
                            if active.is_some() || searching {
                                searching = false;
                                intent.stop();
                                connect = None;
                                if let Some(s) = &active {
                                    s.done.store(true, Ordering::Release);
                                }
                            } else if needs_mode {
                                lifecycle.on_restore();
                                if let Some(t) = &tray_host {
                                    t.restore_window();
                                }
                                painted = 0;
                            } else {
                                intent.allow();
                                connect = device.or_else(|| address(&ip));
                                if connect.is_none() {
                                    next = 0;
                                    searching = true;
                                    failure = None;
                                }
                            }
                        }
                        Some(tray::CMD_EXIT) => {
                            lifecycle.on_explicit_exit();
                            if let Some(t) = &tray_host {
                                t.set_exit_on_close(true);
                            }
                            intent.stop();
                            searching = false;
                            connect = None;
                            close = true;
                        }
                        _ => {}
                    }
                }
                tray::TrayEvent::Exit => {
                    lifecycle.on_explicit_exit();
                    if let Some(t) = &tray_host {
                        t.set_exit_on_close(true);
                    }
                    intent.stop();
                    searching = false;
                    connect = None;
                    close = true;
                }
                tray::TrayEvent::SessionEnd => {
                    lifecycle.on_session_end();
                    if let Some(t) = &tray_host {
                        t.set_exit_on_close(true);
                    }
                    intent.stop();
                    searching = false;
                    connect = None;
                    close = true;
                }
                tray::TrayEvent::DisplayChange => {
                    win::bump_display_generation();
                    display_change.schedule(now, extend && active.is_some());
                    dirty = true;
                }
                tray::TrayEvent::TrayLost => {
                    if lifecycle.on_tray_lost() {
                        if let Some(t) = &tray_host {
                            t.restore_window();
                        }
                        dirty = true;
                        painted = 0;
                    }
                }
                tray::TrayEvent::Suspend => {
                    reconnect_after_stop = false;
                    reconnect_addr = None;
                    searching = false;
                    intent.stop();
                    connect = None;
                    if let Some(s) = &active {
                        s.allow_resume.store(false, Ordering::Release);
                        s.done.store(true, Ordering::Release);
                    }
                    log("power: suspending; stopping active session");
                    dirty = true;
                }
                tray::TrayEvent::Resume => {
                    next_orphan_retry = 0;
                    if active.is_none()
                        && try_spawn_orphan_park(&park_in_flight, &tx, "power resume")
                    {
                        next_orphan_retry = now + ORPHAN_PARK_RETRY_US;
                    }
                    dirty = true;
                }
            }
        }
        if commit && manual_address_complete(&ip) {
            editing = false;
            cfg["manual_address"] = ip.clone().into();
            device = None;
            connect = None;
            intent.allow();
            next = 0;
            video.text_input().stop();
            save(&mut cfg)?;
        }
        if close {
            if let Some(s) = &active {
                s.done.store(true, Ordering::Release)
            } else {
                break;
            }
        }
        if reconnect_after_stop && active.is_none() {
            reconnect_after_stop = false;
            if !close && !needs_mode {
                intent.allow();
                failure = None;
                connect = reconnect_addr
                    .take()
                    .or_else(|| device)
                    .or_else(|| address(&ip));
                if connect.is_none() {
                    next = 0;
                    searching = true;
                }
            }
        }
        if let Some(addr) =
            connect.filter(|_| active.is_none() && !editing && !close && !needs_mode)
        {
            if !can_launch_stream(extend, park_in_flight.load(Ordering::Acquire)) {
                deferred_connect = Some(addr);
            } else {
                intent.invalidate();
                searching = false;
                failure = None;
                device = Some(addr);
                cfg["last_address"] = addr.to_string().into();
                cfg["virtual_display"] = extend.into();
                if extend {
                    if let Err(error) = win::vdd::park_if_orphaned("before extend") {
                        log(&format!("VDD cleanup before extend failed: {error}"));
                    }
                    cfg["virtual_session_open"] = true.into();
                    // If this cannot be saved, do not attach a virtual monitor.
                    save_before_virtual_capture(&mut cfg)?;
                } else {
                    save(&mut cfg)?;
                }
                let state = Arc::new(Signals::default());
                state.allow_resume.store(auto, Ordering::Release);
                active = Some(state.clone());
                let finished = Arc::new(AtomicBool::new(false));
                if let Some(t) = &tray_host {
                    t.set_active_stream(Some((state.clone(), finished.clone())));
                }
                let opt = cfg.clone();
                let tx = tx.clone();
                thread::spawn(move || {
                    struct FinishGuard(Arc<AtomicBool>);
                    impl Drop for FinishGuard {
                        fn drop(&mut self) {
                            self.0.store(true, Ordering::Release);
                        }
                    }
                    let _finish_guard = FinishGuard(finished);
                    let res = stream::start(addr, opt, state);
                    let _ = tx.send(Msg::End(res));
                });
                dirty = true;
            }
        }
        let progress = active.as_ref().map(|s| *s.progress.lock().unwrap());
        if report_status.is_some_and(|(at, _)| now.saturating_sub(at) > 4_000_000) {
            report_status = None;
            dirty = true;
        }
        let stage = progress.map(|p| p.stage(now));
        dirty |= previous != stage;
        previous = stage;
        let live = stage == Some(Stage::Live);
        let stopping = active
            .as_ref()
            .is_some_and(|s| s.done.load(Ordering::Acquire));
        if let Some(t) = &mut tray_host {
            let ts = tray::TrayState::derive(
                active.is_some(),
                stopping,
                matches!(stage, Some(Stage::Live | Stage::Quiet)),
                failure.is_some(),
                searching,
            );
            t.update(ts, ru);
        }
        if !should_render_frame(lifecycle.hidden, preview.is_some()) {
            sleep_ms(hidden_poll_sleep_ms(active.is_some(), searching, busy));
            continue;
        }
        let ui_animating =
            searching || busy || (active.is_some() && !live && stage != Some(Stage::Quiet));
        let frame_interval = if ui_animating {
            33_333
        } else if active.is_some() {
            500_000
        } else {
            1_000_000
        };
        if !dirty && now.saturating_sub(painted) < frame_interval {
            // Animations only run during connection or an explicit transition.
            sleep_ms(if ui_animating { 16 } else { 50 });
            continue;
        }
        dirty = false;
        painted = now;
        let tr = |en, rus| if ru { rus } else { en };
        let out = c.output_size().map_err(|e| e.to_string())?;
        if frame_size != out {
            let mut target = tc
                .create_texture_target(
                    sdl2::pixels::PixelFormatEnum::RGBA32,
                    out.0.max(1),
                    out.1.max(1),
                )
                .map_err(|e| e.to_string())?;
            let _ = target.set_scale_mode(sdl2::render::ScaleMode::Nearest);
            frame_tex = Some(target);
            frame_size = out;
        }
        let target = frame_tex.as_mut().unwrap();
        c.with_texture_canvas(target, |tc_canvas| {
            let mut c: &mut sdl2::render::WindowCanvas = tc_canvas;
            let _ = c.set_logical_size(760, 550);
            c.set_draw_color(rgb(C_BG));
            c.clear();

            // Brand header: calm typography and one clean accent badge.
            brand_mark(&mut c, 32, 24);
            f.draw_bold(
                &mut c,
                "DeckDisplay",
                88,
                text_y_center(41, 25),
                25,
                C_TEXT,
                false,
            );
            f.draw(
                &mut c,
                tr(
                    "Desktop and games on your Steam Deck",
                    "Игры и рабочий стол на Steam Deck",
                ),
                88,
                text_y_center(64, 12),
                12,
                C_MUTED,
                false,
            );
            frame_button(
                &mut c,
                &mut f,
                settings,
                if advanced {
                    tr("Back", "Назад")
                } else {
                    tr("Settings", "Настройки")
                },
                14,
                if settings.contains_point(hover) {
                    mix_color(C_FIELD, C_TEXT, 0.08)
                } else {
                    C_FIELD
                },
                C_FIELD,
                C_TEXT,
            );

            if advanced {
                outline_panel(&mut c, Rect::new(32, 100, 696, 348), 16, C_CARD, C_BORDER);
                for (i, label) in [
                    tr("Show cursor", "Показывать курсор"),
                    tr("Touchscreen", "Сенсорные касания"),
                    tr("Keyboard and mouse", "Клавиатура и мышь"),
                    tr("Automatic updates", "Автопроверка обновлений"),
                    tr("Language", "Язык интерфейса"),
                ]
                .iter()
                .enumerate()
                {
                    let r = settings_row_rect(i);
                    if i > 0 {
                        panel(&mut c, Rect::new(52, r.y, 656, 1), 0, C_BORDER);
                    }
                    let subtitle = match i {
                        0 => tr(
                            "Draw the Windows pointer in the video",
                            "Рисовать курсор Windows в видеопотоке",
                        ),
                        1 => tr(
                            "Send touch input to the captured screen",
                            "Передавать касания с экрана Deck",
                        ),
                        2 => tr(
                            "Keyboard and mouse input from the client",
                            "Клавиатура и мышь с экрана клиента",
                        ),
                        3 if !installed => tr(
                            "Available in the installed version",
                            "Доступно в установленной версии",
                        ),
                        3 => tr(
                            "Check for stable releases in the background",
                            "Проверять стабильные релизы в фоне",
                        ),
                        _ => tr(
                            "Interface and tray menu language",
                            "Язык окна и меню значка в трее",
                        ),
                    };
                    f.draw_bold(
                        &mut c,
                        label,
                        52,
                        text_y_center(r.y + 25, 15),
                        15,
                        C_TEXT,
                        false,
                    );
                    f.draw(
                        &mut c,
                        subtitle,
                        52,
                        text_y_center(r.y + 49, 12),
                        12,
                        C_MUTED,
                        false,
                    );

                    match i {
                        0 | 2 => switch_track(
                            &mut c,
                            658,
                            r.y + 23,
                            cfg[rows[i]].as_bool().unwrap_or(true),
                        ),
                        3 if installed => switch_track(&mut c, 658, r.y + 23, updates),
                        1 => {
                            let (text, active) = match cfg["touch_mode"].as_str() {
                                Some("off") => (tr("Off", "Выкл."), false),
                                Some("mouse") => (tr("Mouse", "Мышь"), true),
                                _ => ("Windows", true),
                            };
                            draw_value(&mut c, &mut f, r.y, text, active);
                        }
                        3 => draw_value(&mut c, &mut f, r.y, tr("Manual", "Вручную"), false),
                        _ => draw_value(&mut c, &mut f, r.y, tr("English", "Русский"), false),
                    }
                }
            } else {
                // Hero connection surface: one clear status, one primary action.
                outline_panel(&mut c, Rect::new(32, 100, 696, 152), 18, C_CARD, C_BORDER);
                let quiet_now = stage == Some(Stage::Quiet) && active.is_some();
                let status_color = if failure.is_some() || needs_mode || quiet_now {
                    C_WARN
                } else if live {
                    C_MINT
                } else if active.is_some() || searching {
                    C_ACCENT
                } else {
                    C_TEAL
                };
                let busy_status =
                    (active.is_some() && !live && stage != Some(Stage::Quiet)) || searching;
                let pulse = if busy_status {
                    1.0 + (now as f32 / 320_000.0).sin() * 0.16
                } else {
                    1.0
                };
                circle(
                    &mut c,
                    54,
                    147,
                    (11.0 * pulse).round() as i32,
                    mix_color(C_CARD, status_color, 0.18),
                );
                circle(&mut c, 54, 147, 5, status_color);

                f.draw_bold(
                    &mut c,
                    status_title_label(
                        ru,
                        stopping,
                        needs_mode,
                        failure,
                        stage,
                        intent.blocked,
                        device.is_some(),
                    ),
                    76,
                    text_y_center(147, 24),
                    24,
                    C_TEXT,
                    false,
                );

                let detail = hero_detail(
                    ru,
                    device,
                    needs_mode,
                    has_driver,
                    failure,
                    recovery_pending,
                );
                f.draw(
                    &mut c,
                    &detail,
                    76,
                    text_y_center(179, 14),
                    14,
                    C_MUTED,
                    false,
                );

                if let (Some(p), Some(state)) = (progress, active.as_ref())
                    && matches!(stage, Some(Stage::Live | Stage::Quiet))
                {
                    let line = if live {
                        let fps = p.fps.map_or_else(|| "—".to_string(), |v| v.to_string());
                        let rtt_us = state.rtt.load(Ordering::Relaxed);
                        let mut line = format!("{}×{}  ·  {} FPS", p.size.0, p.size.1, fps);
                        if rtt_us > 0 {
                            let ms = rtt_us as f32 / 1000.0;
                            line.push_str(&format!("  ·  {:.1} {}", ms, tr("ms", "мс")));
                        }
                        line
                    } else {
                        format!(
                            "{}×{}  ·  {}",
                            p.size.0,
                            p.size.1,
                            tr("no new frames", "нет новых кадров")
                        )
                    };
                    f.draw(
                        &mut c,
                        &line,
                        76,
                        text_y_center(203, 13),
                        13,
                        C_MUTED,
                        false,
                    );
                }

                if busy_status {
                    panel(&mut c, Rect::new(76, 232, 416, 2), 1, C_FIELD);
                    let phase = (now / 6_000_000) % 412;
                    let x = 76 + phase.min(348) as i32;
                    let width = (412 - (x - 76)).clamp(1, 64) as u32;
                    panel(&mut c, Rect::new(x, 232, width, 2), 1, C_ACCENT);
                }

                let main_stop = (active.is_some() || searching) && !quiet_now;
                let reconnect_label = failure.is_some() || quiet_now;
                let hovered = main.contains_point(hover);
                let main_fill = if needs_mode {
                    C_FIELD
                } else if main_stop {
                    if hovered {
                        mix_color(C_FIELD, C_TEXT, 0.08)
                    } else {
                        C_FIELD
                    }
                } else if hovered {
                    C_ACCENT_HOVER
                } else {
                    C_ACCENT
                };
                let main_text = if needs_mode || main_stop {
                    C_TEXT
                } else {
                    C_BG
                };
                let label = if needs_mode {
                    tr("Select mode", "Выберите режим")
                } else if reconnect_label {
                    tr("Reconnect", "Переподключить")
                } else if main_stop {
                    tr("Stop", "Стоп")
                } else if device.is_some() || !ip.is_empty() {
                    tr("Connect", "Подключить")
                } else {
                    tr("Find Deck", "Найти Deck")
                };
                frame_button(
                    &mut c, &mut f, main, label, 15, main_fill, main_fill, main_text,
                );

                // Screen mode cards: soft crossfade, one accent dot, no double frame or stray bar.
                f.draw(
                    &mut c,
                    tr("Screen mode", "Режим экрана"),
                    32,
                    text_y_center(278, 12),
                    12,
                    C_MUTED,
                    false,
                );
                let mirror_title = tr("Mirror", "Дублировать");
                let mirror_sub = tr(
                    "Same picture on both screens",
                    "Одна картинка на обоих экранах",
                );
                let extend_title = tr("Extend", "Расширить");
                let extend_sub = if has_driver {
                    tr(
                        "A separate display for games and work",
                        "Отдельный экран для игр и работы",
                    )
                } else {
                    tr(
                        "Requires virtual display driver",
                        "Нужен драйвер виртуального дисплея",
                    )
                };
                for (r, is_extend, title, sub, weight) in [
                    (copy, false, mirror_title, mirror_sub, 1.0 - mode_blend),
                    (mode, true, extend_title, extend_sub, mode_blend),
                ] {
                    let fill = mix_color(C_CARD, C_ACCENT, weight * 0.11);
                    let border = mix_color(C_BORDER, C_ACCENT, weight * 0.45);
                    outline_panel(&mut c, r, 14, fill, border);
                    mode_icon(
                        &mut c,
                        r.x + 16,
                        r.y + 25,
                        is_extend,
                        mix_color(C_MUTED, C_ACCENT, weight),
                        fill,
                    );
                    f.draw_bold(
                        &mut c,
                        title,
                        r.x + 60,
                        text_y_center(r.y + 25, 19),
                        19,
                        if is_extend && !has_driver {
                            C_MUTED
                        } else {
                            mix_color(0xd5dde5, C_TEXT, weight)
                        },
                        false,
                    );
                    f.draw(
                        &mut c,
                        sub,
                        r.x + 60,
                        text_y_center(r.y + 50, 12),
                        12,
                        C_MUTED,
                        false,
                    );
                    circle(
                        &mut c,
                        r.right() - 20,
                        r.y + 20,
                        4,
                        mix_color(fill, C_ACCENT, weight),
                    );
                }

                // Direct IP and Auto-connect row.
                f.draw(
                    &mut c,
                    tr("Direct address", "Прямое подключение"),
                    32,
                    text_y_center(384, 12),
                    12,
                    C_MUTED,
                    false,
                );
                let edit_border = if editing && !manual_address_complete(&ip) {
                    C_WARN
                } else if editing {
                    mix_color(C_BORDER, C_ACCENT, 0.65)
                } else {
                    C_BORDER
                };
                outline_panel(&mut c, edit, 13, C_CARD, edit_border);
                let field_text = if editing && !manual_address_complete(&ip) {
                    tr("Invalid IP or IP:port", "Неверный IP или IP:порт").to_string()
                } else if ip.is_empty() {
                    tr(
                        "Deck IP address (optional)",
                        "IP-адрес Deck (необязательно)",
                    )
                    .to_string()
                } else {
                    ip.clone()
                };
                let max_text_w = (edit.width() - 32) as i32;
                let mut field_size = 15;
                while field_size > 11 && f.width(&field_text, field_size) > max_text_w {
                    field_size -= 1;
                }
                let text_y = text_y_center(edit.center().y, field_size);
                f.draw(
                    &mut c,
                    &field_text,
                    48,
                    text_y,
                    field_size,
                    if editing && !manual_address_complete(&ip) {
                        C_WARN
                    } else if ip.is_empty() {
                        C_MUTED
                    } else {
                        C_TEXT
                    },
                    false,
                );
                if editing && (now / 500_000) % 2 == 0 {
                    let caret_x = (48 + f.width(&ip, field_size) + 3).min(edit.right() - 12);
                    panel(
                        &mut c,
                        Rect::new(caret_x, edit.center().y - 10, 2, 20),
                        1,
                        C_ACCENT,
                    );
                }

                outline_panel(
                    &mut c,
                    toggle,
                    13,
                    C_CARD,
                    if toggle.contains_point(hover) {
                        mix_color(C_BORDER, C_TEXT, 0.15)
                    } else {
                        C_BORDER
                    },
                );
                f.draw(
                    &mut c,
                    tr("Auto-connect", "Автоподключение"),
                    498,
                    text_y_center(toggle.center().y, 14),
                    14,
                    C_TEXT,
                    false,
                );
                switch_track(&mut c, 668, 414, auto);
            }

            // Footer: version, F8 hint and quiet update button.
            panel(&mut c, Rect::new(32, 474, 696, 1), 0, C_BORDER);
            f.draw(
                &mut c,
                &match report_status {
                    Some((_, true)) => tr(
                        "Diagnostics saved to diagnostics.json",
                        "Отчёт сохранён в diagnostics.json",
                    )
                    .to_string(),
                    Some((_, false)) => tr(
                        "Could not write diagnostics report",
                        "Не удалось сохранить отчёт",
                    )
                    .to_string(),
                    None => format!("{}  ·  {}: F8", VERSION, tr("Diagnostics", "Диагностика")),
                },
                32,
                text_y_center(check.center().y, 12),
                12,
                C_MUTED,
                false,
            );
            frame_button(
                &mut c,
                &mut f,
                check,
                match updater {
                    _ if !installed => tr("Releases", "Релизы"),
                    1 => tr("Checking...", "Проверка..."),
                    2 => tr("Up to date", "Версия актуальна"),
                    3 if active.is_some() => tr("Update ready", "Обновление готово"),
                    3 => tr("Install and exit", "Установить и выйти"),
                    4 => tr("Retry update", "Повторить проверку"),
                    _ => tr("Updates", "Обновления"),
                },
                13,
                if check.contains_point(hover) {
                    mix_color(C_FIELD, C_TEXT, 0.06)
                } else {
                    C_FIELD
                },
                C_FIELD,
                C_TEXT,
            );
        })
        .map_err(|e| e.to_string())?;
        // Clear the whole window backbuffer (ignoring letterbox viewport) so side/top bars
        // on non-760:550 aspect ratios are painted C_BG instead of leaving stale black pixels.
        c.set_draw_color(rgb(C_BG));
        c.clear();
        c.copy(frame_tex.as_ref().unwrap(), None, None)
            .map_err(|e| e.to_string())?;

        if let Some(path) = &preview {
            screenshot(&mut c, path)?;
            break;
        }
        c.present();
    }
    drop(tray_host);
    unsafe {
        CloseHandle(mutex);
    }
    if let Some((path, digest)) = ota::requested_update(install_requested, installed, ready) {
        ota::install(path, digest)?
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn status_labels_and_text_baseline_are_consistent() {
        assert_eq!(
            status_title_label(true, false, false, None, Some(Stage::Quiet), false, true),
            "Картинка не обновляется"
        );
        assert_eq!(
            status_title_label(false, false, false, None, Some(Stage::Quiet), false, true),
            "Picture stopped updating"
        );
        // Failure and stopping take precedence over stage text.
        assert_eq!(
            status_title_label(
                false,
                false,
                false,
                Some(Stage::Live),
                Some(Stage::Live),
                false,
                true
            ),
            "Connection interrupted"
        );
        assert_eq!(
            status_title_label(true, true, true, Some(Stage::Live), None, false, true),
            "Остановка сеанса"
        );
        assert_eq!(
            hero_detail(true, None, false, true, Some(Stage::Quiet), false),
            "Видеопоток прерван. Можно безопасно переподключиться."
        );
        let small = text_y_center(427, 13);
        let large = text_y_center(427, 16);
        assert!(small > large);
        assert!(small < 427 && large > 427 - 16);
    }

    #[test]
    fn manual_address_validation_accepts_socket_addresses_and_rejects_partial_input() {
        for valid in [
            "",
            "192.168.1.8",
            "192.168.1.8:32100",
            "[::1]",
            "[::1]:32100",
            "[2001:0db8:0000:0000:0000:0000:0000:0001]:32100",
        ] {
            assert!(manual_address_complete(valid), "rejected {valid}");
        }
        for invalid in ["192.168.", "deck.local", ":32100", "999.1.1.1", "::1"] {
            assert!(!manual_address_complete(invalid), "accepted {invalid}");
        }
    }

    #[test]
    fn manual_address_input_accepts_ipv6_and_enforces_the_length_limit() {
        let mut input = String::new();
        push_manual_address(&mut input, "g[2001:0DB8::1]:32100z");
        assert_eq!(input, "[2001:0DB8::1]:32100");
        assert!(manual_address_complete(&input));

        input.clear();
        push_manual_address(&mut input, &"f".repeat(80));
        assert_eq!(input.len(), MAX_MANUAL_ADDRESS_LEN);
    }

    #[test]
    fn missing_mode_or_driver_never_silently_selects_mirror() {
        for driver in [true, false] {
            assert!(mode_required(&json!({}), driver));
            assert!(mode_required(
                &json!({"capture_guard":true,"virtual_display":false}),
                driver
            ));
            assert!(!mode_required(&json!({"virtual_display":false}), driver));
            assert_eq!(
                mode_required(&json!({"virtual_display":true}), driver),
                !driver
            );
        }
    }

    #[test]
    fn transient_loss_retries_with_capped_backoff() {
        let mut intent = Intent::default();
        for attempt in 0..10 {
            assert_eq!(intent.end(true, false, false), retry_delay_us(attempt));
            assert!(intent.accepts(intent.generation));
        }
        // A session that only briefly produced frames must not reset the CCD retry storm.
        assert_eq!(intent.end(true, false, false), retry_delay_us(3));
        assert_eq!(intent.end(true, false, true), retry_delay_us(0));
    }

    #[test]
    fn manual_stop_and_terminal_failure_do_not_restart() {
        for end in [(true, false), (true, true), (false, false)] {
            let mut intent = Intent::default();
            if end == (true, false) {
                intent.stop();
            }
            assert_eq!(intent.end(end.0, end.1, true), 0);
            assert!(!intent.accepts(intent.generation));
            intent.allow();
            assert!(intent.accepts(intent.generation));
        }
    }

    #[test]
    fn newer_intent_rejects_an_in_flight_discovery() {
        let mut intent = Intent::default();
        let stale = intent.generation;
        intent.stop();
        intent.allow();
        assert!(!intent.accepts(stale));
        assert!(intent.accepts(intent.generation));
    }

    #[test]
    fn hiding_to_tray_skips_rendering_and_keeps_session_intent_alive() {
        let mut lc = tray::Lifecycle::new(true);
        let state = Arc::new(Signals::default());
        let mut intent = Intent::default();
        intent.allow();

        assert!(should_render_frame(lc.hidden, false));
        assert_eq!(lc.on_close_request(), tray::CloseAction::HideToTray);
        assert!(lc.hidden);
        assert!(!should_render_frame(lc.hidden, false));
        // Preview screenshots still render even when the window is hidden.
        assert!(should_render_frame(lc.hidden, true));
        // Active stream and intent MUST remain untouched while hidden in tray.
        assert!(!state.done.load(Ordering::Acquire));
        assert!(!intent.blocked);
        assert!(!lc.should_exit());
        assert_eq!(
            tray::TrayState::derive(true, false, true, false, false),
            tray::TrayState::Streaming
        );
        // Idle sleep when hidden avoids busy polling CPU burn.
        assert!(hidden_poll_sleep_ms(false, false, false) >= 100);
        assert_eq!(hidden_poll_sleep_ms(true, false, false), 100);
        assert!(hidden_poll_sleep_ms(false, true, false) < 100);
        assert!(hidden_poll_sleep_ms(false, false, true) < 100);
    }

    #[test]
    fn tray_error_state_recovers_cleanly_on_reconnect() {
        let mut intent = Intent::default();
        assert_eq!(intent.end(false, true, false), 0);
        assert_eq!(
            tray::TrayState::derive(false, false, false, true, false),
            tray::TrayState::Error
        );
        // User clicks Connect in tray menu or restored window.
        intent.allow();
        assert!(intent.accepts(intent.generation));
        assert_eq!(
            tray::TrayState::derive(false, false, false, false, true),
            tray::TrayState::Connecting
        );
        assert_eq!(
            tray::TrayState::derive(true, false, true, false, false),
            tray::TrayState::Streaming
        );
    }
}

#[cfg(test)]
mod capture_guard_tests {
    use super::*;

    #[test]
    fn intentional_disconnect_and_network_retries_do_not_require_capture_recovery() {
        assert!(!guard_ended_virtual_capture(true, false, false, true));
        assert!(!guard_ended_virtual_capture(true, false, true, false));
        assert!(!guard_ended_virtual_capture(false, true, true, true));
    }

    #[test]
    fn unclean_virtual_capture_requires_explicit_mode_selection() {
        assert!(guard_ended_virtual_capture(true, true, false, false));
        assert!(guard_ended_virtual_capture(true, false, true, true));
    }

    #[test]
    fn orphan_park_retry_only_runs_when_idle_pending_and_due() {
        assert!(!should_retry_orphan_park(false, false, 10_000_000, 0));
        assert!(!should_retry_orphan_park(true, true, 10_000_000, 0));
        assert!(!should_retry_orphan_park(
            false,
            true,
            2_999_999,
            ORPHAN_PARK_RETRY_US
        ));
        assert!(should_retry_orphan_park(
            false,
            true,
            ORPHAN_PARK_RETRY_US,
            ORPHAN_PARK_RETRY_US
        ));
    }

    #[test]
    fn display_change_debouncer_coalesces_bursts_and_waits_for_deadline() {
        let mut debouncer = DisplayChangeDebouncer::default();
        assert_eq!(debouncer.take_ready(0), None);
        debouncer.schedule(1_000, false);
        assert_eq!(
            debouncer.take_ready(1_000 + DISPLAY_CHANGE_DEBOUNCE_US - 1),
            None
        );
        // Burst event pushes deadline forward and keeps latest extend flag.
        debouncer.schedule(100_000, true);
        assert_eq!(
            debouncer.take_ready(1_000 + DISPLAY_CHANGE_DEBOUNCE_US),
            None
        );
        assert_eq!(
            debouncer.take_ready(100_000 + DISPLAY_CHANGE_DEBOUNCE_US),
            Some(true)
        );
        // Once drained, it does not fire again until another event arrives.
        assert_eq!(
            debouncer.take_ready(500_000 + DISPLAY_CHANGE_DEBOUNCE_US),
            None
        );
    }

    #[test]
    fn in_flight_guard_resets_flag_even_on_panic() {
        let flag = Arc::new(AtomicBool::new(true));
        let flag_clone = flag.clone();
        let _ = std::panic::catch_unwind(move || {
            let _guard = InFlightGuard(flag_clone);
            panic!("boom");
        });
        assert!(!flag.load(Ordering::Acquire));
    }

    #[test]
    fn extend_launch_waits_for_in_flight_orphan_park() {
        assert!(!can_launch_stream(true, true));
        assert!(can_launch_stream(true, false));
        assert!(can_launch_stream(false, true));
        assert!(can_launch_stream(false, false));
    }

    #[test]
    fn mode_palette_and_settings_hitboxes_stay_consistent() {
        assert_eq!(mix_color(0x000000, 0xffffff, 0.0), 0x000000);
        assert_eq!(mix_color(0x000000, 0xffffff, 1.0), 0xffffff);
        assert_eq!(mix_color(0xff0000, 0x00ff00, 0.5), 0x808000);
        let mut blend = 0.0f32;
        let first = advance_blend(blend, 1.0, 0.016);
        assert!(first > 0.0 && first < 1.0);
        for _ in 0..200 {
            blend = advance_blend(blend, 1.0, 0.016);
        }
        assert_eq!(blend, 1.0);
        assert_eq!(advance_blend(0.4, 1.0, 0.0), 0.4);
        for index in 0..5 {
            let r = settings_row_rect(index);
            assert_eq!(r.x, 32);
            assert_eq!(r.width(), 696);
            assert_eq!(r.height(), 68);
            if index > 0 {
                let prev = settings_row_rect(index - 1);
                assert_eq!(
                    prev.y + prev.height() as i32,
                    r.y,
                    "rows must not overlap or leave dead gaps"
                );
            }
        }
        // Bottom of the last hitbox stays inside the settings card (bottom edge y=448).
        assert!(settings_row_rect(4).y + settings_row_rect(4).height() as i32 <= 448);
    }

    #[test]
    fn startup_minimize_hides_only_when_tray_is_available() {
        let mut with_tray = tray::Lifecycle::new(true);
        assert!(apply_startup_minimize(&mut with_tray, true));
        assert!(with_tray.hidden);
        assert_eq!(with_tray.hide_count, 1);
        assert!(!with_tray.should_exit());

        let mut without_tray = tray::Lifecycle::new(false);
        assert!(!apply_startup_minimize(&mut without_tray, true));
        assert!(!without_tray.hidden);
        assert_eq!(without_tray.hide_count, 0);

        let mut normal = tray::Lifecycle::new(true);
        assert!(!apply_startup_minimize(&mut normal, false));
        assert!(!normal.hidden);
        assert_eq!(normal.hide_count, 0);
    }
}
