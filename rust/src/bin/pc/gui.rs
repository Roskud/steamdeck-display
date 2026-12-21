use super::*;
use deckdisplay::ui::*;
use sdl2::{event::Event, keyboard::Scancode as Key, rect::Rect};
use std::sync::mpsc::{Sender, channel};
fn save(cfg: &Value) -> Result<()> {
    let path = config().join("settings.tmp");
    fs::write(&path, serde_json::to_vec_pretty(cfg)?)?;
    fs::rename(path, config().join("settings.json"))?;
    Ok(())
}
fn save_before_virtual_capture(cfg: &Value) -> Result<()> {
    use windows_sys::Win32::Storage::FileSystem::{
        MOVEFILE_REPLACE_EXISTING, MOVEFILE_WRITE_THROUGH, MoveFileExW,
    };
    use std::os::windows::ffi::OsStrExt;
    let path = config().join("settings.tmp");
    let mut file = fs::File::create(&path)?;
    file.write_all(&serde_json::to_vec_pretty(cfg)?)?;
    file.sync_all()?;
    drop(file);
    let destination = config().join("settings.json");
    let path: Vec<u16> = path.as_os_str().encode_wide().chain([0]).collect();
    let destination: Vec<u16> = destination.as_os_str().encode_wide().chain([0]).collect();
    if unsafe {
        MoveFileExW(
            path.as_ptr(),
            destination.as_ptr(),
            MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH,
        )
    } == 0 {
        return Err(io::Error::last_os_error().into());
    }
    Ok(())
}

fn guard_ended_virtual_capture(extend: bool, failure: bool, errored: bool, no_retry: bool) -> bool {
    extend && (failure || (errored && no_retry))
}

fn discover(settings: &Value) -> Result<Option<SocketAddr>> {
    let sock = UdpSocket::bind("0.0.0.0:0")?;
    sock.set_broadcast(true)?;
    sock.set_read_timeout(Some(Duration::from_millis(450)))?;
    let manual = settings["manual_address"].as_str().and_then(address);
    let last = settings["last_address"].as_str().and_then(address);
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
}
const DISCOVER_INTERVAL_US: u64 = 1_800_000;

fn retry_delay_us(attempt: u32) -> u64 {
    DISCOVER_INTERVAL_US << attempt.min(3)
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
    fn end(&mut self, retryable: bool, no_retry: bool, had_frames: bool) -> u64 {
        if self.blocked || no_retry || !retryable {
            self.stop();
            return 0;
        }
        if had_frames {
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
fn button(c: &mut sdl2::render::WindowCanvas, f: &mut Font, r: Rect, t: &str, col: u32) {
    panel(c, r, 13, col);
    f.draw(c, t, r.center().x, r.center().y - 12, 18, WHITE, true);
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
        return Ok(());
    }
    let sdl = sdl2::init()?;
    let video = sdl.video()?;
    video.enable_screen_saver();
    let mut window = video.window("DeckDisplay", 760, 550);
    window.position_centered();
    let preview = arg("--screenshot");
    if preview.is_some() {
        window.hidden();
    }
    let mut c = window.build()?.into_canvas().software().build()?;
    let tc = c.texture_creator();
    let mut f = Font::new(&tc);
    let mut events = sdl.event_pump()?;
    let (tx, rx) = channel();
    let mut busy = false;
    let mut next = 0;
    let mut device = None;
    let mut active: Option<Arc<Signals>> = None;
    let mut intent = Intent::default();
    let mut failed = false;
    let mut editing = false;
    let mut advanced = flag("--settings");
    let mut ip = cfg["manual_address"].as_str().unwrap_or("").to_string();
    let mut ru = cfg["language"] == "ru"
        || (cfg["language"].is_null()
            && std::env::var("LANG").unwrap_or_default().starts_with("ru"));
    let mut auto = cfg["auto_connect"].as_bool().unwrap_or(!ip.is_empty());
    let has_driver = win::installed();
    let mut extend = has_driver && cfg["virtual_display"].as_bool().unwrap_or(true);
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
    let mut hover = (0, 0);
    let main = Rect::new(486, 143, 218, 58);
    let mode = Rect::new(40, 290, 326, 54);
    let copy = Rect::new(384, 290, 336, 54);
    let settings = Rect::new(560, 30, 160, 44);
    let check = Rect::new(444, 456, 276, 52);
    let edit = Rect::new(40, 370, 326, 54);
    let toggle = Rect::new(384, 370, 336, 54);
    let rows = [
        "draw_cursor",
        "touch_mode",
        "allow_input",
        "auto_update",
        "language",
    ];
    let mut live_before = false;
    loop {
        let now = us();
        if preview.is_none() && !close {
            if !busy && active.is_none() && now >= next {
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
        let mut connect = None;
        let main_was_active = active.is_some();
        for msg in rx.try_iter() {
            dirty = true;
            match msg {
                Msg::Found(generation, addr) => {
                    busy = false;
                    if generation != intent.generation {
                        continue;
                    }
                    device = addr;
                    next = now + DISCOVER_INTERVAL_US;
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
                    let state = active.take().expect("only an active stream can end");
                    failed = !intent.blocked && result.is_err();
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
                            auto = false;
                            extend = false;
                            intent.stop();
                            connect = None;
                            save(&cfg)?;
                        } else {
                            // End follows the stream's complete driver teardown.
                            cfg["virtual_session_open"] = false.into();
                            save(&cfg)?;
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
                            state.live.load(Ordering::Acquire),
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
            }
        }
        let mut commit = false;
        for event in events.poll_iter() {
            match event {
                Event::Quit { .. } => close = true,
                Event::Window { .. } => dirty = true,
                Event::MouseMotion { x, y, .. } => {
                    let old = main.contains_point(hover);
                    hover = (x, y);
                    dirty |= old != main.contains_point(hover);
                }
                Event::TextInput { text, .. } if editing => {
                    for ch in text.chars() {
                        if ip.len() < 21 && (ch.is_ascii_digit() || ".:".contains(ch)) {
                            ip.push(ch)
                        }
                    }
                    dirty = true;
                }
                Event::KeyDown {
                    scancode: Some(k), ..
                } => {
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
                Event::MouseButtonDown { x, y, .. } => {
                    dirty = true;
                    let at = |r: Rect| r.contains_point((x, y));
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
                            close = true;
                        } else if updater != 1 && ready.is_none() {
                            updater = 1;
                            update(tx.clone());
                            next_check = now + 86400000000
                        }
                    } else if advanced {
                        for (i, key) in rows.iter().enumerate() {
                            if at(Rect::new(40, 106 + i as i32 * 66, 680, 56)) {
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
                                save(&cfg)?;
                            }
                        }
                    } else if at(main) {
                        if main_was_active || active.is_some() {
                            intent.stop();
                            connect = None;
                            if let Some(s) = &active {
                                s.done.store(true, Ordering::Release);
                            }
                        } else if !recovery_pending {
                            intent.allow();
                            connect = device.or_else(|| address(&ip));
                            if connect.is_none() {
                                next = 0;
                                failed = false;
                            }
                        }
                    } else if at(toggle) && !recovery_pending {
                        auto = !auto;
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
                        save(&cfg)?
                    } else if active.is_none() {
                        if (at(mode) && has_driver) || at(copy) {
                            extend = at(mode);
                            cfg["virtual_display"] = extend.into();
                            if recovery_pending {
                                recovery_pending = false;
                                cfg["capture_guard"] = false.into();
                                cfg["virtual_session_open"] = false.into();
                            }
                            save(&cfg)?
                        }
                        if at(edit) {
                            editing = true;
                            connect = None;
                            video.text_input().start()
                        }
                    }
                }
                _ => {}
            }
        }
        if commit && (ip.is_empty() || address(&ip).is_some()) {
            editing = false;
            cfg["manual_address"] = ip.clone().into();
            device = None;
            connect = None;
            intent.invalidate();
            next = 0;
            video.text_input().stop();
            save(&cfg)?;
        }
        if close {
            if let Some(s) = &active {
                s.done.store(true, Ordering::Release)
            } else {
                break;
            }
        }
        if let Some(addr) =
            connect.filter(|_| active.is_none() && !editing && !close && !recovery_pending)
        {
            intent.invalidate();
            failed = false;
            cfg["last_address"] = addr.to_string().into();
            cfg["virtual_display"] = extend.into();
            if extend {
                cfg["virtual_session_open"] = true.into();
                // If this cannot be saved, do not start a Parsec attachment.
                save_before_virtual_capture(&cfg)?;
            } else {
                save(&cfg)?;
            }
            let state = Arc::new(Signals::default());
            state.allow_resume.store(auto, Ordering::Release);
            active = Some(state.clone());
            let opt = cfg.clone();
            let tx = tx.clone();
            thread::spawn(move || {
                let _ = tx.send(Msg::End(stream::start(addr, opt, state)));
            });
            dirty = true;
        }
        let live = active
            .as_ref()
            .is_some_and(|s| s.live.load(Ordering::Acquire));
        dirty |= live != live_before;
        live_before = live;
        if !dirty
            && now - painted
                < if active.is_some() && !live {
                    50000
                } else {
                    1000000
                }
        {
            sleep_ms(18);
            continue;
        }
        dirty = false;
        painted = now;
        let tr = |en, rus| if ru { rus } else { en };
        let on = |v: bool| {
            if v {
                tr("On", "Вкл.")
            } else {
                tr("Off", "Выкл.")
            }
        };
        c.set_draw_color(rgb(BG));
        c.clear();
        logo(&mut c, 40, 26);
        f.draw(&mut c, "DeckDisplay", 108, 33, 30, WHITE, false);
        button(
            &mut c,
            &mut f,
            settings,
            if advanced {
                tr("Back", "Назад")
            } else {
                tr("Settings", "Настройки")
            },
            FIELD,
        );
        if advanced {
            for (i, label) in [
                tr("Show cursor", "Показывать курсор"),
                tr("Touchscreen", "Касания"),
                tr("Keyboard and mouse", "Клавиатура и мышь"),
                tr("Check updates automatically", "Автопроверка обновлений"),
                tr("Language", "Язык"),
            ]
            .iter()
            .enumerate()
            {
                let y = 106 + i as i32 * 66;
                panel(&mut c, Rect::new(40, y, 680, 56), 14, PANEL);
                f.draw(&mut c, label, 62, y + 15, 19, WHITE, false);
                let value = match i {
                    1 => match cfg["touch_mode"].as_str() {
                        Some("off") => on(false),
                        Some("mouse") => tr("Mouse", "Мышь"),
                        _ => "Windows",
                    },
                    3 if !installed => tr("Manual", "Вручную"),
                    4 => tr("English", "Русский"),
                    _ => on(cfg[rows[i]].as_bool().unwrap_or(true)),
                };
                f.draw(&mut c, value, 632, y + 15, 19, CYAN, true);
            }
        } else {
            panel(&mut c, Rect::new(40, 106, 680, 132), 22, PANEL);
            let color = if failed || recovery_pending {
                WARN
            } else if live {
                MINT
            } else {
                CYAN
            };
            let radius = if active.is_some() && !live {
                9 + (now as f32 / 160000.).sin().mul_add(3., 0.) as i32
            } else {
                8
            };
            panel(
                &mut c,
                Rect::new(
                    71 - radius,
                    153 - radius,
                    2 * radius as u32,
                    2 * radius as u32,
                ),
                radius,
                color,
            );
            f.draw(
                &mut c,
                if failed {
                    tr("Connection failed", "Ошибка подключения")
                } else if live {
                    tr("Connected", "Подключено")
                } else if active.is_some() {
                    tr("Connecting", "Подключение")
                } else if device.is_some() {
                    tr("Steam Deck found", "Steam Deck найден")
                } else {
                    tr("Looking for Deck", "Поиск Steam Deck")
                },
                95,
                132,
                27,
                WHITE,
                false,
            );
            let detail = if recovery_pending {
                tr("Choose a screen mode before reconnecting", "Выбери режим экрана перед соединением")
                    .to_string()
            } else if failed {
                tr("Check the log and retry", "Проверь журнал и повтори").to_string()
            } else if let Some(d) = device {
                let net = if link(d.ip()) == "usb" {
                    "USB"
                } else {
                    "Wi-Fi"
                };
                format!(
                    "{net}   /   {}   {} ",
                    d.ip(),
                    if live {
                        format!(
                            "   {} ms",
                            active.as_ref().unwrap().rtt.load(Ordering::Relaxed) / 1000
                        )
                    } else {
                        String::new()
                    }
                )
            } else {
                tr(
                    "Open DeckDisplay on your Deck",
                    "Открой DeckDisplay на Steam Deck",
                )
                .to_string()
            };
            f.draw(&mut c, &detail, 95, 178, 17, MUTED, false);
            button(
                &mut c,
                &mut f,
                main,
                if active.is_some() {
                    tr("Disconnect", "Отключить")
                } else if device.is_some() || !ip.is_empty() {
                    tr("Connect", "Подключить")
                } else {
                    tr("Search again", "Найти снова")
                },
                if main.contains_point(hover) {
                    0x397bf9
                } else {
                    BLUE
                },
            );
            f.draw(
                &mut c,
                tr("Screen mode", "Режим экрана"),
                40,
                253,
                18,
                MUTED,
                false,
            );
            button(
                &mut c,
                &mut f,
                mode,
                if has_driver {
                    tr("Extend desktop", "Расширить рабочий стол")
                } else {
                    tr("Requires Parsec", "Требуется Parsec")
                },
                if extend { BLUE } else { FIELD },
            );
            button(
                &mut c,
                &mut f,
                copy,
                tr("Mirror", "Дублировать"),
                if !extend && !recovery_pending { BLUE } else { FIELD },
            );
            button(
                &mut c,
                &mut f,
                edit,
                if editing && ip.is_empty() {
                    "|"
                } else if ip.is_empty() {
                    tr("Enter IP address", "Ввести IP вручную")
                } else {
                    &ip
                },
                if editing { BLUE } else { PANEL },
            );
            button(
                &mut c,
                &mut f,
                toggle,
                &format!("{}   {}", tr("Auto-connect", "Автоподключение"), on(auto)),
                PANEL,
            );
        }
        f.draw(
            &mut c,
            &format!("DeckDisplay    {VERSION}"),
            40,
            470,
            18,
            MUTED,
            false,
        );
        button(
            &mut c,
            &mut f,
            check,
            match updater {
                _ if !installed => tr("Open releases", "Открыть релизы"),
                1 => tr("Checking...", "Проверка..."),
                2 => tr("Up to date", "Версия актуальна"),
                3 if active.is_some() => tr("Ready to install", "Готово к установке"),
                3 => tr("Install and exit", "Установить и выйти"),
                4 => tr("Retry update", "Повторить проверку"),
                _ => tr("Check for updates", "Проверить обновления"),
            },
            FIELD,
        );
        if let Some(path) = &preview {
            screenshot(&mut c, path)?;
            break;
        }
        c.present();
    }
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
    fn transient_loss_retries_with_capped_backoff() {
        let mut intent = Intent::default();
        for attempt in 0..10 {
            assert_eq!(intent.end(true, false, false), retry_delay_us(attempt));
            assert!(intent.accepts(intent.generation));
        }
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
}
