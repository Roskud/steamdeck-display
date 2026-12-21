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
    if inject(id, down) {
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

#[derive(Default)]
pub struct Input {
    contacts: BTreeMap<u8, POINTER_TOUCH_INFO>,
    keys: Vec<i32>,
    buttons: Vec<u8>,
    touch_mouse: bool,
}
impl Input {
    fn touch(&mut self, k: u8, id: u8, x: i32, y: i32) {
        unsafe {
            if id >= 10 {
                return;
            }
            if k == 1 {
                let mut c = POINTER_TOUCH_INFO::default();
                c.pointerInfo.pointerType = PT_TOUCH;
                c.pointerInfo.pointerId = id as u32 + 1;
                c.touchMask = TOUCH_MASK_CONTACTAREA;
                self.contacts.insert(id, c);
            }
            if let Some(c) = self.contacts.get_mut(&id) {
                if k != 3 {
                    c.pointerInfo.ptPixelLocation = POINT { x, y };
                    c.rcContact = RECT {
                        left: x - 2,
                        right: x + 2,
                        top: y - 2,
                        bottom: y + 2,
                    };
                }
                c.pointerInfo.pointerFlags = match k {
                    1 => 0x10006,
                    2 => 0x20006,
                    _ => 0x40000,
                };
                let items: Vec<_> = self.contacts.values().copied().collect();
                InjectTouchInput(items.len() as u32, items.as_ptr());
                if k == 3 {
                    self.contacts.remove(&id);
                } else {
                    self.contacts.get_mut(&id).unwrap().pointerInfo.pointerFlags = 0x20006;
                }
            }
        }
    }
    fn cancel(&mut self) {
        while let Some(&id) = self.contacts.keys().next() {
            self.touch(3, id, 0, 0)
        }
        inject_touch_mouse(&mut self.touch_mouse, false, button);
    }
    pub fn run(mut stream: TcpStream, d: win::Screen, settings: Value, state: Arc<Signals>) {
        let mut input = Self::default();
        let enabled = settings["allow_input"].as_bool().unwrap_or(true);
        let mode = settings["touch_mode"].as_str().unwrap_or("touch");
        let touch = mode == "touch" && unsafe { InitializeTouchInjection(10, 3) } != 0;
        while !state.done.load(Ordering::Acquire) {
            let (kind, _, bytes) = match recv(&mut stream) {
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
                    state.no_retry.store(true, Ordering::Release);
                    break;
                }
                10 => state.idr.store(true, Ordering::Release),
                8 if bytes.len() <= 12 * 256 => {
                    for p in bytes.chunks_exact(12) {
                        let (k, id, down, x, y) = (
                            p[0],
                            p[1],
                            le16(&p[2..]) != 0,
                            le32(&p[4..]) as i32,
                            le32(&p[8..]) as i32,
                        );
                        let px = d.x + (x.clamp(0, 65535) * (d.w - 1) + 32767) / 65535;
                        let py = d.y + (y.clamp(0, 65535) * (d.h - 1) + 32767) / 65535;
                        match k {
                            1..=3 if touch => input.touch(k, id, px, py),
                            1..=3 if mode != "off" && id == 0 => {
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
    fn rejected_press_is_not_released_and_rejected_up_retries_at_cleanup() {
        let mut held = Vec::new();
        inject_held(&mut held, 4, true, |_, _| false);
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
}
