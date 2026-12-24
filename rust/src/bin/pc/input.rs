use super::*;
use std::collections::BTreeMap;
use windows_sys::Win32::{
    Foundation::*,
    UI::{
        Input::{KeyboardAndMouse::*, Pointer::*},
        WindowsAndMessaging::*,
    },
};
include!("keys.rs");
fn mouse(flags: u32, data: i32) -> bool {
    unsafe {
        let mut i = INPUT::default();
        i.r#type = INPUT_MOUSE;
        i.Anonymous.mi.dwFlags = flags;
        i.Anonymous.mi.mouseData = data as u32;
        SendInput(1, &i, size_of::<INPUT>() as i32) == 1
    }
}
fn key(usage: i32, down: bool) -> bool {
    unsafe {
        if let Some(&(_, code, extended)) = KEYS.iter().find(|k| k.0 == usage) {
            let mut i = INPUT::default();
            i.r#type = INPUT_KEYBOARD;
            i.Anonymous.ki.wScan = code;
            i.Anonymous.ki.dwFlags = KEYEVENTF_SCANCODE
                | if down { 0 } else { KEYEVENTF_KEYUP }
                | if extended { KEYEVENTF_EXTENDEDKEY } else { 0 };
            return SendInput(1, &i, size_of::<INPUT>() as i32) == 1;
        }
    }
    false
}
fn button(id: u8, down: bool) -> bool {
    let (a, b, data) = match id {
        1 => (2, 4, 0),
        2 => (32, 64, 0),
        3 => (8, 16, 0),
        4 | 5 => (128, 256, id as i32 - 3),
        _ => return false,
    };
    mouse(if down { a } else { b }, data)
}
// Track the OS's accepted state, not the peer's desired state. In
// particular, a rejected release remains eligible for disconnect cleanup.
fn inject_held<T: Copy + PartialEq>(
    held: &mut Vec<T>,
    id: T,
    down: bool,
    inject: impl FnOnce(T, bool) -> bool,
) {
    if (down || held.contains(&id)) && inject(id, down) {
        held.retain(|v| *v != id);
        if down {
            held.push(id);
        }
    }
}

fn release_held<T: Copy>(held: &[T], mut inject: impl FnMut(T, bool) -> bool) {
    for &id in held {
        let _ = inject(id, false);
    }
}

fn inject_touch_mouse(held: &mut bool, down: bool, inject: impl FnOnce(u8, bool) -> bool) {
    if (down || *held) && inject(1, down) {
        *held = down;
    }
}

const MAX_TOUCHES: u8 = 10;
const TOUCH_POLL: Duration = Duration::from_millis(50);
const TOUCH_HOLD: Duration = Duration::from_millis(100);
const TOUCH_STALE_TIMEOUT: Duration = Duration::from_secs(2);
const MAX_BATCH_TOUCH_RETRIES: u32 = 16;
const INPUT_TIMEOUT: Duration = Duration::from_secs(8);
const PRESSED: u32 = POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT;

fn refresh_screen(current: &win::Screen, screens: &[win::Screen]) -> Option<win::Screen> {
    let updated = screens.iter().find(|s| s.name == current.name)?;
    if (updated.x, updated.y, updated.w, updated.h) != (current.x, current.y, current.w, current.h)
    {
        Some(win::Screen {
            x: updated.x,
            y: updated.y,
            w: updated.w,
            h: updated.h,
            ..current.clone()
        })
    } else {
        None
    }
}

// The initial socket uses the usual INPUT_TIMEOUT. Change cadence only
// between complete messages; never abandon a partially read native frame.
fn update_touch_poll(
    current: &mut Duration,
    held: bool,
    configure: impl FnOnce(Duration) -> io::Result<()>,
) -> io::Result<bool> {
    let desired = if held { TOUCH_POLL } else { INPUT_TIMEOUT };
    if desired != *current {
        configure(desired)?;
        *current = desired;
    }
    Ok(held)
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum TouchMode {
    Native,
    Mouse,
    Off,
}
impl TouchMode {
    fn from_settings(settings: &Value) -> Self {
        match settings["touch_mode"].as_str().unwrap_or("touch") {
            "touch" => Self::Native,
            "mouse" => Self::Mouse,
            _ => Self::Off,
        }
    }
}

fn selected_pixel(origin: i32, size: i32, normal: i32) -> i32 {
    let edge = i64::from(size.saturating_sub(1).max(0));
    (i64::from(origin) + (i64::from(normal.clamp(0, 65535)) * edge + 32767) / 65535)
        .clamp(i64::from(i32::MIN), i64::from(i32::MAX)) as i32
}

type Contacts = BTreeMap<u8, (i32, i32)>;
type TouchResult = std::result::Result<(), u32>;

fn contact(id: u8, (x, y): (i32, i32), flags: u32) -> POINTER_TOUCH_INFO {
    let mut c = POINTER_TOUCH_INFO::default();
    c.pointerInfo.pointerType = PT_TOUCH;
    // InitializeTouchInjection(MAX_TOUCHES) accepts pointer IDs 0..MAX_TOUCHES-1.
    c.pointerInfo.pointerId = u32::from(id);
    c.pointerInfo.pointerFlags = flags;
    c.pointerInfo.ptPixelLocation = POINT { x, y };
    c.touchMask = TOUCH_MASK_CONTACTAREA | TOUCH_MASK_ORIENTATION | TOUCH_MASK_PRESSURE;
    c.rcContact = RECT {
        left: x.saturating_sub(2),
        right: x.saturating_add(2),
        top: y.saturating_sub(2),
        bottom: y.saturating_add(2),
    };
    c.orientation = 90;
    c.pressure = 512;
    c
}

fn apply_touch(
    contacts: &mut Contacts,
    kind: u8,
    id: u8,
    position: (i32, i32),
    inject: impl FnOnce(&[POINTER_TOUCH_INFO]) -> TouchResult,
) -> std::result::Result<bool, u32> {
    if id >= MAX_TOUCHES {
        return Ok(false);
    }
    let previous = contacts.get(&id).copied();
    let (position, flags) = match (kind, previous) {
        (1, None) => (position, PRESSED | POINTER_FLAG_DOWN),
        (1 | 2, Some(_)) => (position, PRESSED | POINTER_FLAG_UPDATE),
        // The native API requires UP to match the last accepted location.
        (3, Some(previous)) => (previous, POINTER_FLAG_UP),
        _ => return Ok(false),
    };
    let mut frame = Vec::with_capacity(MAX_TOUCHES as usize);
    frame.push(contact(id, position, flags));
    frame.extend(
        contacts
            .iter()
            .filter(|&(&other, _)| other != id)
            .map(|(&other, &position)| contact(other, position, PRESSED | POINTER_FLAG_UPDATE)),
    );
    inject(&frame)?;
    if kind == 3 {
        contacts.remove(&id);
    } else {
        contacts.insert(id, position);
    }
    Ok(true)
}

fn retry_native_frame_limited(
    mut submit: impl FnMut() -> TouchResult,
    mut pause: impl FnMut(),
    max_retries: u32,
) -> (TouchResult, u32) {
    let mut retries = 0;
    for _ in 0..max_retries {
        match submit() {
            Err(ERROR_NOT_READY) => {
                pause();
                retries += 1;
            }
            result => return (result, retries),
        }
    }
    (submit(), retries)
}

fn retry_native_frame(submit: impl FnMut() -> TouchResult, pause: impl FnMut()) -> TouchResult {
    retry_native_frame_limited(submit, pause, 3).0
}

fn inject_native_budgeted(frame: &[POINTER_TOUCH_INFO], budget: &mut u32) -> TouchResult {
    let max_retries = (*budget).min(3);
    let (result, used) = retry_native_frame_limited(
        || unsafe {
            if InjectTouchInput(frame.len() as u32, frame.as_ptr()) != 0 {
                Ok(())
            } else {
                Err(GetLastError())
            }
        },
        || thread::sleep(Duration::from_millis(1)),
        max_retries,
    );
    *budget = budget.saturating_sub(used);
    result
}

fn inject_native(frame: &[POINTER_TOUCH_INFO]) -> TouchResult {
    let mut budget = 3;
    inject_native_budgeted(frame, &mut budget)
}

// After the retry budget expires the peer will never resend UP.
// Do not turn that failed release into periodic long-press updates.
fn needs_cancel(kind: u8, code: u32) -> bool {
    code != ERROR_NOT_READY || kind == DD_IN_TOUCH_UP
}

const MAX_HOLD_NOT_READY: u32 = 5;

#[derive(Default)]
pub struct Input {
    contacts: Contacts,
    last_touch_frame: Option<std::time::Instant>,
    hold_not_ready: u32,
    warned_touch: bool,
    accepted_touch: bool,
    keys: Vec<i32>,
    buttons: Vec<u8>,
    touch_mouse: bool,
}
impl Input {
    fn report_touch(&mut self, operation: &str, result: TouchResult) {
        self.last_touch_frame = Some(std::time::Instant::now());
        if let Err(code) = result
            && !self.warned_touch
        {
            self.warned_touch = true;
            log(&format!(
                "Windows native touch {operation} rejected (Win32 {code}); no mouse fallback"
            ));
        }
    }

    fn touch_budgeted(&mut self, kind: u8, id: u8, x: i32, y: i32, budget: &mut u32) {
        let result = apply_touch(&mut self.contacts, kind, id, (x, y), |frame| {
            inject_native_budgeted(frame, budget)
        });
        if let Ok(false) = result {
            return;
        }
        if result == Ok(true) && !self.accepted_touch {
            self.accepted_touch = true;
            log("Windows accepted native touch input");
        }
        self.report_touch("frame", result.map(|_| ()));
        if matches!(result, Err(code) if needs_cancel(kind, code)) {
            self.cancel_native();
        }
    }

    fn maintain_touch(&mut self) {
        if self.contacts.is_empty()
            || self
                .last_touch_frame
                .is_some_and(|last| last.elapsed() < TOUCH_HOLD)
        {
            return;
        }
        let frame: Vec<_> = self
            .contacts
            .iter()
            .map(|(&id, &position)| contact(id, position, PRESSED | POINTER_FLAG_UPDATE))
            .collect();
        let result = inject_native(&frame);
        self.report_touch("hold update", result);
        match result {
            Ok(()) => self.hold_not_ready = 0,
            Err(ERROR_NOT_READY) => {
                self.hold_not_ready = self.hold_not_ready.saturating_add(1);
                if self.hold_not_ready >= MAX_HOLD_NOT_READY {
                    self.hold_not_ready = 0;
                    self.cancel_native();
                }
            }
            Err(_) => {
                self.hold_not_ready = 0;
                self.cancel_native();
            }
        }
    }

    fn cancel_native(&mut self) {
        if self.contacts.is_empty() {
            return;
        }
        // Bounded cancellation of all contacts with plain UP fallback.
        // Only clear tracked contacts after cancellation succeeds or attempts exhaust,
        // logging explicitly so Win32k does not silently hold a stuck touch contact.
        let mut last_err = 0;
        let mut canceled = false;
        for flags in [POINTER_FLAG_UP | POINTER_FLAG_CANCELED, POINTER_FLAG_UP] {
            let frame: Vec<_> = self
                .contacts
                .iter()
                .map(|(&id, &position)| contact(id, position, flags))
                .collect();
            let result = inject_native(&frame);
            self.report_touch("end", result);
            match result {
                Ok(()) => {
                    canceled = true;
                    break;
                }
                Err(code) => last_err = code,
            }
        }
        if !canceled {
            log(&format!(
                "Windows native touch cancel failed for {} contact(s) (Win32 {last_err}); clearing local tracking to avoid hold loop",
                self.contacts.len()
            ));
        }
        self.contacts.clear();
        self.hold_not_ready = 0;
    }

    fn cancel(&mut self) {
        self.cancel_native();
        inject_touch_mouse(&mut self.touch_mouse, false, button);
    }

    pub fn run(mut stream: TcpStream, mut d: win::Screen, settings: Value, state: Arc<Signals>) {
        let mut input = Self::default();
        let enabled = settings["allow_input"].as_bool().unwrap_or(true);
        let mode = TouchMode::from_settings(&settings);
        let mut seen_display_gen = win::display_generation();
        let mut touch = false;
        if mode == TouchMode::Native {
            touch = unsafe {
                if InitializeTouchInjection(u32::from(MAX_TOUCHES), TOUCH_FEEDBACK_NONE) != 0 {
                    true
                } else {
                    let code = GetLastError();
                    log(&format!(
                        "Windows native touch initialization rejected (Win32 {code}); no mouse fallback"
                    ));
                    false
                }
            };
            if touch {
                log("Windows native touch initialized");
            }
        }
        let mut read_timeout = INPUT_TIMEOUT;
        while !state.done.load(Ordering::Acquire) {
            let polling = match update_touch_poll(
                &mut read_timeout,
                touch && !input.contacts.is_empty(),
                |timeout| stream.set_read_timeout(Some(timeout)),
            ) {
                Ok(polling) => polling,
                Err(error) => {
                    // With unknown socket cadence, do not leave a contact held
                    // or start another capture. Input::drop cancels contacts.
                    log(&format!(
                        "Windows native touch input polling unavailable: {error}"
                    ));
                    state.no_retry.store(true, Ordering::Release);
                    break;
                }
            };
            let packet = if polling {
                recv_with_touch_hold(&mut stream, &mut input, &state)
            } else {
                recv(&mut stream)
            };
            let (kind, _, bytes) = match packet {
                Ok(packet) => packet,
                Err(err) => {
                    stream::record_link_loss(&state, &err);
                    break;
                }
            };
            match kind {
                5 if bytes.len() == 24 => state.rtt.store(
                    us().saturating_sub(le64(&bytes[8..])).min(10000000) as u32,
                    Ordering::Relaxed,
                ),
                DD_MSG_BYE => {
                    // A decoded BYE is an explicit disconnect, not transport loss.
                    // A racing video write may still observe the peer's socket close.
                    state.client_bye.store(true, Ordering::Release);
                    state.no_retry.store(true, Ordering::Release);
                    break;
                }
                10 => state.idr.store(true, Ordering::Release),
                8 if bytes.len() <= 12 * 256 => {
                    let cur_gen = win::display_generation();
                    if cur_gen != seen_display_gen {
                        seen_display_gen = cur_gen;
                        if let Some(updated) = refresh_screen(&d, &win::screens()) {
                            d = updated;
                            input.cancel_native();
                        }
                    }
                    let mut batch_touch_retries = MAX_BATCH_TOUCH_RETRIES;
                    for p in bytes.chunks_exact(12) {
                        if state.done.load(Ordering::Acquire) {
                            break;
                        }
                        let (k, id, down, x, y) = (
                            p[0],
                            p[1],
                            le16(&p[2..]) != 0,
                            le32(&p[4..]) as i32,
                            le32(&p[8..]) as i32,
                        );
                        let px = selected_pixel(d.x, d.w, x);
                        let py = selected_pixel(d.y, d.h, y);
                        match k {
                            1..=3 if touch => {
                                input.touch_budgeted(k, id, px, py, &mut batch_touch_retries)
                            }
                            1..=3 if mode == TouchMode::Mouse && id == 0 => {
                                unsafe {
                                    SetCursorPos(px, py);
                                }
                                if k != 2 {
                                    inject_touch_mouse(&mut input.touch_mouse, k == 1, button);
                                }
                            }
                            4 => input.cancel(),
                            5 if enabled => unsafe {
                                SetCursorPos(px, py);
                            },
                            6 if enabled => unsafe {
                                let mut i = INPUT::default();
                                i.Anonymous.mi.dx = x;
                                i.Anonymous.mi.dy = y;
                                i.Anonymous.mi.dwFlags = MOUSEEVENTF_MOVE;
                                SendInput(1, &i, size_of::<INPUT>() as i32);
                            },
                            7 if enabled => {
                                inject_held(&mut input.buttons, id, down, button);
                            }
                            8 if enabled => {
                                if y != 0 {
                                    mouse(MOUSEEVENTF_WHEEL, y);
                                }
                                if x != 0 {
                                    mouse(MOUSEEVENTF_HWHEEL, x);
                                }
                            }
                            9 if enabled && (0..256).contains(&x) => {
                                inject_held(&mut input.keys, x, down, key);
                            }
                            _ => {}
                        }
                    }
                }
                _ => {}
            }
        }
        state.done.store(true, Ordering::Release);
    }
}
// Preserve partially read headers/bodies across polling intervals. Returning
// an ordinary recv() timeout and trying again would lose stream framing.
fn read_touch_part(
    stream: &mut impl Read,
    mut buffer: &mut [u8],
    input: &mut Input,
    state: &Signals,
    deadline: std::time::Instant,
    stale_deadline: std::time::Instant,
) -> io::Result<()> {
    while !buffer.is_empty() {
        if state.done.load(Ordering::Acquire) {
            return Err(io::Error::other("input session closed"));
        }
        let now = std::time::Instant::now();
        if now >= deadline {
            return Err(io::ErrorKind::TimedOut.into());
        }
        if !input.contacts.is_empty() && now >= stale_deadline {
            input.cancel_native();
        } else {
            input.maintain_touch();
        }
        match stream.read(buffer) {
            Ok(0) => return Err(io::ErrorKind::UnexpectedEof.into()),
            Ok(n) => buffer = &mut buffer[n..],
            Err(error)
                if matches!(
                    error.kind(),
                    io::ErrorKind::TimedOut
                        | io::ErrorKind::WouldBlock
                        | io::ErrorKind::Interrupted
                ) => {}
            Err(error) => return Err(error),
        }
    }
    Ok(())
}

fn recv_with_touch_hold(
    stream: &mut impl Read,
    input: &mut Input,
    state: &Signals,
) -> io::Result<(u8, u8, Vec<u8>)> {
    let now = std::time::Instant::now();
    let deadline = now + INPUT_TIMEOUT;
    let stale_deadline = now + TOUCH_STALE_TIMEOUT;
    let mut header = [0; DD_HEADER_SIZE];
    read_touch_part(stream, &mut header, input, state, deadline, stale_deadline)?;
    let n = le32(&header) as usize;
    if n > 8_388_608 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "packet too long",
        ));
    }
    let mut body = vec![0; n];
    read_touch_part(stream, &mut body, input, state, deadline, stale_deadline)?;
    Ok((header[4], header[5], body))
}

impl Drop for Input {
    fn drop(&mut self) {
        self.cancel();
        release_held(&self.keys, key);
        release_held(&self.buttons, button);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn all_ten_touch_slots_produce_valid_distinct_windows_pointer_ids() {
        let mut contacts = Contacts::new();
        for id in 0..MAX_TOUCHES {
            assert_eq!(
                apply_touch(&mut contacts, 1, id, (100 + i32::from(id), 200), |frame| {
                    let mut seen = std::collections::BTreeSet::new();
                    for c in frame {
                        let pid = c.pointerInfo.pointerId;
                        assert!(pid < u32::from(MAX_TOUCHES), "pointerId {pid} out of range");
                        assert!(seen.insert(pid), "duplicate pointerId {pid} in one frame");
                    }
                    Ok(())
                }),
                Ok(true)
            );
        }
        assert_eq!(contacts.len(), usize::from(MAX_TOUCHES));
        for id in (0..MAX_TOUCHES).rev() {
            assert_eq!(
                apply_touch(&mut contacts, 3, id, (0, 0), |frame| {
                    for c in frame {
                        assert!(c.pointerInfo.pointerId < u32::from(MAX_TOUCHES));
                    }
                    Ok(())
                }),
                Ok(true)
            );
        }
        assert!(contacts.is_empty());
    }

    #[test]
    fn native_touch_tracks_accepted_motion_and_keeps_other_fingers_in_frame() {
        let mut contacts = Contacts::new();
        assert_eq!(
            apply_touch(&mut contacts, 1, 0, (8, 9), |_| Err(ERROR_NOT_READY)),
            Err(ERROR_NOT_READY)
        );
        assert!(contacts.is_empty());
        assert_eq!(
            apply_touch(&mut contacts, 2, 0, (10, 11), |_| panic!("unheld move")),
            Ok(false)
        );
        assert_eq!(
            apply_touch(&mut contacts, 1, 0, (8, 9), |frame| {
                assert_eq!(frame[0].pointerInfo.pointerId, 0);
                assert_eq!(
                    frame[0].pointerInfo.pointerFlags,
                    PRESSED | POINTER_FLAG_DOWN
                );
                assert_eq!(frame[0].pressure, 512);
                Ok(())
            }),
            Ok(true)
        );
        assert_eq!(
            apply_touch(&mut contacts, 1, 1, (20, 21), |frame| {
                assert_eq!(frame.len(), 2);
                assert_eq!(frame[0].pointerInfo.pointerId, 1);
                assert_eq!(frame[1].pointerInfo.pointerId, 0);
                assert_eq!(
                    frame[1].pointerInfo.pointerFlags,
                    PRESSED | POINTER_FLAG_UPDATE
                );
                Ok(())
            }),
            Ok(true)
        );
        assert!(apply_touch(&mut contacts, 2, 0, (10, 11), |_| Err(ERROR_NOT_READY)).is_err());
        assert_eq!(contacts.get(&0), Some(&(8, 9)));
        assert_eq!(
            apply_touch(&mut contacts, 3, 0, (12, 13), |frame| {
                assert_eq!(frame[0].pointerInfo.pointerFlags, POINTER_FLAG_UP);
                assert_eq!(frame[0].pointerInfo.ptPixelLocation.x, 8);
                assert_eq!(frame[0].pointerInfo.ptPixelLocation.y, 9);
                assert_eq!(
                    frame[1].pointerInfo.pointerFlags,
                    PRESSED | POINTER_FLAG_UPDATE
                );
                Ok(())
            }),
            Ok(true)
        );
        assert!(!contacts.contains_key(&0));
        assert_eq!(contacts.get(&1), Some(&(20, 21)));
    }

    #[test]
    fn rapid_native_packets_retry_same_frame_and_other_errors_do_not_retry() {
        let mut attempted = 0;
        let mut pauses = 0;
        let result = retry_native_frame(
            || {
                attempted += 1;
                if attempted < 3 {
                    Err(ERROR_NOT_READY)
                } else {
                    Ok(())
                }
            },
            || pauses += 1,
        );
        assert!(result.is_ok());
        assert_eq!((attempted, pauses), (3, 2));
        assert_eq!(
            retry_native_frame(|| Err(ERROR_ACCESS_DENIED), || panic!("not transient")),
            Err(ERROR_ACCESS_DENIED)
        );
        let mut pauses = 0;
        assert_eq!(
            retry_native_frame(|| Err(ERROR_NOT_READY), || pauses += 1),
            Err(ERROR_NOT_READY)
        );
        assert_eq!(pauses, 3);
        assert!(needs_cancel(DD_IN_TOUCH_UP, ERROR_NOT_READY));
        assert!(!needs_cancel(DD_IN_TOUCH_MOVE, ERROR_NOT_READY));
        assert!(needs_cancel(DD_IN_TOUCH_MOVE, ERROR_ACCESS_DENIED));
    }

    #[test]
    fn touch_mode_does_not_infer_mouse_and_uses_selected_monitor_coordinates() {
        assert!(TouchMode::from_settings(&json!({})) == TouchMode::Native);
        assert!(TouchMode::from_settings(&json!({"touch_mode": "mouse"})) == TouchMode::Mouse);
        assert!(TouchMode::from_settings(&json!({"touch_mode": "off"})) == TouchMode::Off);
        assert!(TouchMode::from_settings(&json!({"touch_mode": "unknown"})) == TouchMode::Off);
        assert_eq!(selected_pixel(-1920, 1920, 0), -1920);
        assert_eq!(selected_pixel(-1920, 1920, 65535), -1);
        assert_eq!(selected_pixel(1920, 3840, 65535), 5759);
        assert_eq!(selected_pixel(0, 100000, 65535), 99999);
    }

    #[test]
    fn touch_polling_changes_only_when_accepted_contacts_cross_idle_boundary() {
        let mut current = INPUT_TIMEOUT;
        let mut calls = Vec::new();
        for held in [false, false, true, true, true, false, false] {
            assert_eq!(
                update_touch_poll(&mut current, held, |duration| {
                    calls.push(duration);
                    Ok(())
                })
                .unwrap(),
                held
            );
        }
        assert_eq!(calls, [TOUCH_POLL, INPUT_TIMEOUT]);
        assert_eq!(current, INPUT_TIMEOUT);
        let code = update_touch_poll(&mut current, true, |_| {
            Err(io::ErrorKind::PermissionDenied.into())
        })
        .unwrap_err()
        .kind();
        assert_eq!(code, io::ErrorKind::PermissionDenied);
        assert_eq!(current, INPUT_TIMEOUT);
    }

    #[test]
    fn touch_polling_keeps_partial_control_packet_across_timeouts() {
        struct SlowReads {
            data: std::io::Cursor<Vec<u8>>,
            calls: usize,
        }
        impl Read for SlowReads {
            fn read(&mut self, data: &mut [u8]) -> io::Result<usize> {
                self.calls += 1;
                if self.calls % 2 == 0 {
                    return Err(io::ErrorKind::TimedOut.into());
                }
                let len = data.len().min(2);
                self.data.read(&mut data[..len])
            }
        }
        let mut read = SlowReads {
            data: std::io::Cursor::new(vec![3, 0, 0, 0, DD_MSG_BYE, 0, 0, 0, b'e', b'n', b'd']),
            calls: 0,
        };
        let mut input = Input::default();
        let actual = recv_with_touch_hold(&mut read, &mut input, &Signals::default()).unwrap();
        assert_eq!(actual, (DD_MSG_BYE, 0, b"end".to_vec()));
        assert!(read.calls > 6);
    }

    #[test]
    fn rejected_press_is_not_released_and_rejected_up_retries_at_cleanup() {
        let mut held = Vec::new();
        inject_held(&mut held, 4, true, |_, _| false);
        inject_held(&mut held, 4, false, |_, _| panic!("unmatched release"));
        inject_held(&mut held, 5, true, |_, _| true);
        inject_held(&mut held, 5, true, |_, _| true);
        inject_held(&mut held, 5, false, |_, _| false);
        inject_held(&mut held, 6, true, |_, _| true);
        inject_held(&mut held, 6, false, |_, _| true);

        let mut cleanup = Vec::new();
        release_held(&held, |id, down| {
            cleanup.push((id, down));
            true
        });
        assert_eq!(cleanup, vec![(5, false)]);
    }

    #[test]
    fn touch_drag_remembers_only_an_accepted_press_until_accepted_release() {
        let mut held = false;
        inject_touch_mouse(&mut held, true, |_, _| false);
        assert!(!held);
        inject_touch_mouse(&mut held, false, |_, _| panic!("unheld drag released"));
        inject_touch_mouse(&mut held, true, |id, down| id == 1 && down);
        assert!(held);
        inject_touch_mouse(&mut held, false, |_, _| false);
        assert!(held);
        inject_touch_mouse(&mut held, false, |id, down| id == 1 && !down);
        assert!(!held);
    }

    #[test]
    fn refresh_screen_updates_changed_geometry_only() {
        let current = win::Screen {
            id: 7,
            name: r"\\.\DISPLAY2".into(),
            x: 1920,
            y: 0,
            w: 1280,
            h: 800,
            primary: false,
            virtual_deck: true,
        };
        // Unchanged screen returns None.
        assert!(refresh_screen(&current, std::slice::from_ref(&current)).is_none());
        // Missing screen returns None.
        let other = win::Screen {
            name: r"\\.\DISPLAY1".into(),
            ..current.clone()
        };
        assert!(refresh_screen(&current, &[other]).is_none());
        // Moved/resized screen updates bounds while keeping identity flags.
        let moved = win::Screen {
            id: 99,
            x: -1280,
            y: 100,
            w: 1920,
            h: 1080,
            virtual_deck: false,
            ..current.clone()
        };
        let refreshed = refresh_screen(&current, &[moved]).unwrap();
        assert_eq!(
            (refreshed.x, refreshed.y, refreshed.w, refreshed.h),
            (-1280, 100, 1920, 1080)
        );
        assert_eq!(refreshed.id, 7);
        assert!(refreshed.virtual_deck);
    }

    #[test]
    fn batch_touch_retry_budget_caps_sleeps() {
        let mut budget = 2;
        let mut pauses = 0;
        let (res, used) =
            retry_native_frame_limited(|| Err(ERROR_NOT_READY), || pauses += 1, budget.min(3));
        budget -= used;
        assert_eq!(res, Err(ERROR_NOT_READY));
        assert_eq!((used, pauses, budget), (2, 2, 0));
        let (res2, used2) =
            retry_native_frame_limited(|| Err(ERROR_NOT_READY), || pauses += 1, budget.min(3));
        assert_eq!(res2, Err(ERROR_NOT_READY));
        assert_eq!((used2, pauses), (0, 2));
    }

    #[test]
    fn stale_touch_deadline_clears_contacts_before_input_timeout() {
        struct AlwaysTimeout;
        impl Read for AlwaysTimeout {
            fn read(&mut self, _: &mut [u8]) -> io::Result<usize> {
                Err(io::ErrorKind::TimedOut.into())
            }
        }
        let mut input = Input::default();
        input.contacts.insert(0, (10, 20));
        let now = std::time::Instant::now();
        let mut buf = [0u8; 4];
        // stale_deadline already expired, deadline still ahead
        let err = read_touch_part(
            &mut AlwaysTimeout,
            &mut buf,
            &mut input,
            &Signals::default(),
            now + Duration::from_millis(50),
            now,
        )
        .unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::TimedOut);
        assert!(input.contacts.is_empty());
    }
}
