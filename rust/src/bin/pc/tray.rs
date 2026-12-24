use super::*;

pub const CMD_OPEN: usize = 1001;
pub const CMD_TOGGLE: usize = 1002;
pub const CMD_EXIT: usize = 1003;

/// High-level state rendered by the system tray icon and tooltip.
/// State changes only update the shell icon when `(TrayState, ru)` changes — no animation/polling.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum TrayState {
    Idle,
    Connecting,
    Streaming,
    Error,
}

impl TrayState {
    pub fn derive(
        active: bool,
        stopping: bool,
        live_or_quiet: bool,
        has_error: bool,
        searching: bool,
    ) -> Self {
        if has_error && !active {
            Self::Error
        } else if active && live_or_quiet && !stopping {
            Self::Streaming
        } else if active || searching {
            Self::Connecting
        } else {
            Self::Idle
        }
    }

    pub fn icon_index(self) -> usize {
        match self {
            Self::Idle => 0,
            Self::Connecting => 1,
            Self::Streaming => 2,
            Self::Error => 3,
        }
    }

    pub fn tooltip(self, ru: bool) -> &'static str {
        match (self, ru) {
            (Self::Idle, true) => "DeckDisplay — Ожидание",
            (Self::Idle, false) => "DeckDisplay — Idle",
            (Self::Connecting, true) => "DeckDisplay — Подключение...",
            (Self::Connecting, false) => "DeckDisplay — Connecting...",
            (Self::Streaming, true) => "DeckDisplay — Трансляция",
            (Self::Streaming, false) => "DeckDisplay — Streaming",
            (Self::Error, true) => "DeckDisplay — Ошибка",
            (Self::Error, false) => "DeckDisplay — Error",
        }
    }
}

/// Localized tray context menu labels matching the active application language.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct MenuLabels {
    pub open: &'static str,
    pub toggle: &'static str,
    pub exit: &'static str,
}

pub fn menu_labels(ru: bool, stream_active_or_searching: bool) -> MenuLabels {
    if ru {
        MenuLabels {
            open: "Открыть DeckDisplay",
            toggle: if stream_active_or_searching {
                "Остановить"
            } else {
                "Подключить"
            },
            exit: "Выйти",
        }
    } else {
        MenuLabels {
            open: "Open DeckDisplay",
            toggle: if stream_active_or_searching {
                "Stop"
            } else {
                "Connect"
            },
            exit: "Quit",
        }
    }
}

/// Decision made when `WM_CLOSE` or a close request arrives.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum CloseAction {
    HideToTray,
    ExitApp,
}

/// Pure lifecycle state machine governing tray hide/restore, explicit exit,
/// Windows shutdown/logoff, OTA update exit, and tray-unavailable fallback.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Lifecycle {
    pub hidden: bool,
    pub tray_available: bool,
    pub quit_requested: bool,
    pub session_ending: bool,
    pub update_exit: bool,
    pub hide_count: u64,
    pub restore_count: u64,
}

impl Lifecycle {
    pub fn new(tray_available: bool) -> Self {
        Self {
            tray_available,
            ..Self::default()
        }
    }

    pub fn should_exit(&self) -> bool {
        self.quit_requested || self.session_ending || self.update_exit
    }

    pub fn on_close_request(&mut self) -> CloseAction {
        if self.should_exit() || !self.tray_available {
            self.quit_requested = true;
            self.hidden = false;
            CloseAction::ExitApp
        } else {
            self.hidden = true;
            self.hide_count = self.hide_count.saturating_add(1);
            CloseAction::HideToTray
        }
    }

    pub fn on_restore(&mut self) {
        if self.hidden {
            self.hidden = false;
        }
        self.restore_count = self.restore_count.saturating_add(1);
    }

    pub fn on_explicit_exit(&mut self) {
        self.quit_requested = true;
    }

    pub fn on_session_end(&mut self) {
        self.session_ending = true;
        self.quit_requested = true;
        self.hidden = false;
    }

    pub fn on_update_install(&mut self) {
        self.update_exit = true;
        self.quit_requested = true;
        self.hidden = false;
    }

    /// Fallback when tray creation or re-registration fails after Explorer restarts.
    /// Returns true if the caller must restore/show the window immediately.
    pub fn on_tray_lost(&mut self) -> bool {
        self.tray_available = false;
        let was_hidden = self.hidden;
        self.hidden = false;
        was_hidden
    }
}

/// Events forwarded from the Win32 subclassed WndProc to the main SDL event loop.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum TrayEvent {
    HideToTray,
    Restore,
    ShowMenu,
    Exit,
    SessionEnd,
    DisplayChange,
    TrayLost,
    Suspend,
    Resume,
}

/// Render a crisp 32x32 top-down BGRA bitmap matching the DeckDisplay logo
/// with a high-contrast colored status dot for the given `TrayState`.
fn render_icon_bgra(state: TrayState) -> Vec<u8> {
    const SIZE: i32 = 32;
    let mut px = vec![0u8; (SIZE * SIZE * 4) as usize];
    let set = |px: &mut [u8], x: i32, y: i32, col: u32, a: u8| {
        if (0..SIZE).contains(&x) && (0..SIZE).contains(&y) {
            let i = ((y * SIZE + x) * 4) as usize;
            px[i] = col as u8; // B
            px[i + 1] = (col >> 8) as u8; // G
            px[i + 2] = (col >> 16) as u8; // R
            px[i + 3] = a; // A
        }
    };
    let fill_rounded = |px: &mut [u8], x0: i32, y0: i32, w: i32, h: i32, r: i32, col: u32| {
        for y in y0..y0 + h {
            for x in x0..x0 + w {
                let dx = if x < x0 + r {
                    x0 + r - x
                } else if x >= x0 + w - r {
                    x - (x0 + w - r - 1)
                } else {
                    0
                };
                let dy = if y < y0 + r {
                    y0 + r - y
                } else if y >= y0 + h - r {
                    y - (y0 + h - r - 1)
                } else {
                    0
                };
                if dx * dx + dy * dy <= r * r {
                    set(px, x, y, col, 255);
                }
            }
        }
    };
    // Graphite badge with lime brand accent, matching the redesigned Windows GUI.
    fill_rounded(&mut px, 1, 1, 28, 28, 7, 0x25331c);
    // Lime screen border + dark inner screen
    fill_rounded(&mut px, 5, 7, 20, 14, 3, 0xc7f36b);
    fill_rounded(&mut px, 7, 9, 16, 10, 1, 0x14181c);
    // Stand bar
    fill_rounded(&mut px, 10, 23, 10, 2, 1, 0xc7f36b);
    // Teal secondary Deck screen overlap
    fill_rounded(&mut px, 14, 13, 9, 5, 2, 0x72c7c4);

    // Status indicator dot (bottom-right) with dark outline for visibility on light/dark taskbars
    let dot_color = match state {
        TrayState::Idle => 0x64d6ff,       // cyan
        TrayState::Connecting => 0xffc880, // amber
        TrayState::Streaming => 0x61e5b7,  // mint green
        TrayState::Error => 0xff5a5a,      // red
    };
    let (cx, cy) = (24, 24);
    for y in 16..SIZE {
        for x in 16..SIZE {
            let d2 = (x - cx) * (x - cx) + (y - cy) * (y - cy);
            if d2 <= 42 {
                set(&mut px, x, y, dot_color, 255);
            } else if d2 <= 56 {
                set(&mut px, x, y, 0x090f1a, 255);
            }
        }
    }
    px
}

#[cfg(windows)]
mod native {
    use super::*;
    use std::{
        ptr::{null, null_mut},
        sync::{Mutex, OnceLock},
        time::Instant,
    };
    use windows_sys::Win32::{
        Foundation::*,
        Graphics::Gdi::*,
        System::Threading::GetCurrentProcessId,
        UI::{Shell::*, WindowsAndMessaging::*},
    };

    const WM_TRAY_ICON: u32 = WM_APP + 42;
    const TRAY_ICON_ID: u32 = 1;
    const ENDSESSION_WAIT_MS: u64 = 3500;
    const SUSPEND_WAIT_MS: u64 = 1800;
    const WM_POWERBROADCAST_MSG: u32 = 0x0218;
    const PBT_APMSUSPEND_CODE: usize = 0x0004;
    const PBT_APMRESUMESUSPEND_CODE: usize = 0x0007;
    const PBT_APMRESUMEAUTOMATIC_CODE: usize = 0x0012;
    const SHOW_WINDOW_MSG_NAME: &str = "DeckDisplay.ShowWindow";

    /// Wait up to `budget_ms` for `finished` while allowing pending inter-thread
    /// `SendMessage` calls to complete so WndProc does not deadlock teardown/sleep.
    fn wait_for_finish_pumping(finished: &AtomicBool, budget_ms: u64) {
        let deadline = Instant::now() + Duration::from_millis(budget_ms);
        let mut msg = MSG::default();
        while !finished.load(Ordering::Acquire) && Instant::now() < deadline {
            unsafe {
                // PM_NOREMOVE | PM_QS_SENDMESSAGE services incoming cross-thread SendMessage
                // callbacks without re-entering queued UI events like WM_CLOSE/WM_ENDSESSION.
                PeekMessageW(
                    &mut msg,
                    null_mut(),
                    0,
                    0,
                    PM_NOREMOVE | (QS_SENDMESSAGE << 16),
                );
            }
            sleep_ms(15);
        }
    }

    struct HookState {
        hwnd: HWND,
        prev_wndproc: WNDPROC,
        taskbar_created_msg: u32,
        show_window_msg: u32,
        exit_on_close: bool,
        tray_added: bool,
        tray_available: bool,
        current_icon: HICON,
        current_tip: String,
        events: Vec<TrayEvent>,
        active_stream: Option<(Arc<Signals>, Arc<AtomicBool>)>,
    }

    // Win32 HWND/HICON handles belong to the main UI thread; access is guarded by Mutex.
    unsafe impl Send for HookState {}

    static HOOK: OnceLock<Mutex<Option<HookState>>> = OnceLock::new();

    fn hook_slot() -> &'static Mutex<Option<HookState>> {
        HOOK.get_or_init(|| Mutex::new(None))
    }

    fn show_window_message() -> u32 {
        static MSG: OnceLock<u32> = OnceLock::new();
        *MSG.get_or_init(|| unsafe {
            RegisterWindowMessageW(win::wide(SHOW_WINDOW_MSG_NAME).as_ptr())
        })
    }

    fn taskbar_created_message() -> u32 {
        static MSG: OnceLock<u32> = OnceLock::new();
        *MSG.get_or_init(|| unsafe { RegisterWindowMessageW(win::wide("TaskbarCreated").as_ptr()) })
    }

    fn copy_tip(dst: &mut [u16; 128], text: &str) {
        dst.fill(0);
        for (slot, ch) in dst.iter_mut().take(127).zip(text.encode_utf16()) {
            *slot = ch;
        }
    }

    fn notify_data(hwnd: HWND, icon: HICON, tip: &str) -> NOTIFYICONDATAW {
        let mut nid: NOTIFYICONDATAW = unsafe { std::mem::zeroed() };
        nid.cbSize = size_of::<NOTIFYICONDATAW>() as u32;
        nid.hWnd = hwnd;
        nid.uID = TRAY_ICON_ID;
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP;
        nid.uCallbackMessage = WM_TRAY_ICON;
        nid.hIcon = icon;
        copy_tip(&mut nid.szTip, tip);
        nid
    }

    fn create_icon(state: TrayState) -> HICON {
        let bgra = render_icon_bgra(state);
        unsafe {
            let mut bi: BITMAPINFO = std::mem::zeroed();
            bi.bmiHeader.biSize = size_of::<BITMAPINFOHEADER>() as u32;
            bi.bmiHeader.biWidth = 32;
            bi.bmiHeader.biHeight = -32; // top-down DIB
            bi.bmiHeader.biPlanes = 1;
            bi.bmiHeader.biBitCount = 32;
            bi.bmiHeader.biCompression = BI_RGB;

            let mut bits: *mut std::ffi::c_void = null_mut();
            let color_bmp =
                CreateDIBSection(null_mut(), &bi, DIB_RGB_COLORS, &mut bits, null_mut(), 0);
            if color_bmp.is_null() || bits.is_null() {
                if !color_bmp.is_null() {
                    DeleteObject(color_bmp as _);
                }
                return null_mut();
            }
            std::ptr::copy_nonoverlapping(bgra.as_ptr(), bits as *mut u8, bgra.len());
            let mask = [0u8; 32 * 4]; // 32x32 1bpp mask (alpha channel controls transparency)
            let mask_bmp = CreateBitmap(32, 32, 1, 1, mask.as_ptr() as _);
            let mut ii: ICONINFO = std::mem::zeroed();
            ii.fIcon = 1;
            ii.hbmMask = mask_bmp;
            ii.hbmColor = color_bmp;
            let hicon = CreateIconIndirect(&ii);
            if !mask_bmp.is_null() {
                DeleteObject(mask_bmp as _);
            }
            DeleteObject(color_bmp as _);
            hicon
        }
    }

    fn find_own_window_by_title(title: &str) -> HWND {
        struct Search<'a> {
            pid: u32,
            title: &'a str,
            found: HWND,
        }
        unsafe extern "system" fn visit(hwnd: HWND, lparam: LPARAM) -> i32 {
            let search = unsafe { &mut *(lparam as *mut Search<'_>) };
            let mut pid = 0u32;
            unsafe { GetWindowThreadProcessId(hwnd, &mut pid) };
            if pid != search.pid {
                return 1;
            }
            let mut buf = [0u16; 64];
            let len = unsafe { GetWindowTextW(hwnd, buf.as_mut_ptr(), buf.len() as i32) };
            if len > 0 && String::from_utf16_lossy(&buf[..len as usize]) == search.title {
                search.found = hwnd;
                return 0;
            }
            1
        }
        let mut search = Search {
            pid: unsafe { GetCurrentProcessId() },
            title,
            found: null_mut(),
        };
        unsafe {
            EnumWindows(Some(visit), &mut search as *mut _ as LPARAM);
        }
        search.found
    }

    /// Ask any already-running DeckDisplay instance (even if hidden in tray) to restore its window.
    pub fn signal_existing_instance() {
        let msg = show_window_message();
        if msg == 0 {
            return;
        }
        let my_pid = unsafe { GetCurrentProcessId() };
        struct Target {
            my_pid: u32,
            msg: u32,
        }
        unsafe extern "system" fn visit(hwnd: HWND, lparam: LPARAM) -> i32 {
            let target = unsafe { &*(lparam as *const Target) };
            let mut pid = 0u32;
            unsafe { GetWindowThreadProcessId(hwnd, &mut pid) };
            if pid == target.my_pid {
                return 1;
            }
            let mut buf = [0u16; 64];
            let len = unsafe { GetWindowTextW(hwnd, buf.as_mut_ptr(), buf.len() as i32) };
            if len > 0 && String::from_utf16_lossy(&buf[..len as usize]) == "DeckDisplay" {
                unsafe {
                    PostMessageW(hwnd, target.msg, 0, 0);
                }
            }
            1
        }
        let target = Target { my_pid, msg };
        unsafe {
            EnumWindows(Some(visit), &target as *const _ as LPARAM);
        }
    }

    unsafe extern "system" fn tray_wndproc(
        hwnd: HWND,
        msg: u32,
        wparam: WPARAM,
        lparam: LPARAM,
    ) -> LRESULT {
        let (prev, taskbar_msg, show_msg) = {
            let guard = hook_slot().lock().unwrap_or_else(|e| e.into_inner());
            let Some(st) = guard.as_ref() else {
                return unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) };
            };
            (st.prev_wndproc, st.taskbar_created_msg, st.show_window_msg)
        };

        if msg == WM_CLOSE {
            let should_hide = {
                let mut guard = hook_slot().lock().unwrap_or_else(|e| e.into_inner());
                if let Some(st) = guard.as_mut() {
                    if !st.exit_on_close && st.tray_available {
                        st.events.push(TrayEvent::HideToTray);
                        true
                    } else {
                        st.events.push(TrayEvent::Exit);
                        false
                    }
                } else {
                    false
                }
            };
            if should_hide {
                unsafe {
                    ShowWindow(hwnd, SW_HIDE);
                }
            }
            // Swallow WM_CLOSE so SDL2 doesn't tear down the window before graceful exit.
            return 0;
        }

        if msg == WM_QUERYENDSESSION {
            // Always allow Windows shutdown/logoff and Restart Manager / Inno Setup updates.
            return 1;
        }

        if msg == WM_ENDSESSION {
            if wparam != 0 {
                let (active, icon_nid) = {
                    let mut guard = hook_slot().lock().unwrap_or_else(|e| e.into_inner());
                    if let Some(st) = guard.as_mut() {
                        st.exit_on_close = true;
                        st.events.push(TrayEvent::SessionEnd);
                        let nid = if st.tray_added {
                            st.tray_added = false;
                            Some(notify_data(st.hwnd, st.current_icon, &st.current_tip))
                        } else {
                            None
                        };
                        (st.active_stream.clone(), nid)
                    } else {
                        (None, None)
                    }
                };
                if let Some((signals, finished)) = active {
                    signals.done.store(true, Ordering::Release);
                    wait_for_finish_pumping(&finished, ENDSESSION_WAIT_MS);
                }
                if let Some(nid) = icon_nid {
                    unsafe {
                        Shell_NotifyIconW(NIM_DELETE, &nid);
                    }
                }
            }
            return 0;
        }

        if msg == WM_POWERBROADCAST_MSG {
            if wparam == PBT_APMSUSPEND_CODE {
                let active = {
                    let mut guard = hook_slot().lock().unwrap_or_else(|e| e.into_inner());
                    guard.as_mut().and_then(|st| {
                        st.events.push(TrayEvent::Suspend);
                        st.active_stream.clone()
                    })
                };
                // Stop active streaming and park owned MttVDD before Windows suspends
                // so SetDisplayConfig does not hit ERROR_ACCESS_DENIED on the lock desktop.
                if let Some((signals, finished)) = active {
                    signals.allow_resume.store(false, Ordering::Release);
                    signals.done.store(true, Ordering::Release);
                    wait_for_finish_pumping(&finished, SUSPEND_WAIT_MS);
                }
                return 1;
            }
            if wparam == PBT_APMRESUMEAUTOMATIC_CODE || wparam == PBT_APMRESUMESUSPEND_CODE {
                let mut guard = hook_slot().lock().unwrap_or_else(|e| e.into_inner());
                if let Some(st) = guard.as_mut() {
                    st.events.push(TrayEvent::Resume);
                }
                return 1;
            }
        }

        if msg == WM_DISPLAYCHANGE {
            {
                let mut guard = hook_slot().lock().unwrap_or_else(|e| e.into_inner());
                if let Some(st) = guard.as_mut() {
                    st.events.push(TrayEvent::DisplayChange);
                }
            }
            return match prev {
                Some(p) => unsafe { CallWindowProcW(Some(p), hwnd, msg, wparam, lparam) },
                None => unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) },
            };
        }

        if msg == WM_TRAY_ICON {
            let code = (lparam & 0xFFFF) as u32;
            match code {
                WM_LBUTTONUP | WM_LBUTTONDBLCLK => {
                    let mut guard = hook_slot().lock().unwrap_or_else(|e| e.into_inner());
                    if let Some(st) = guard.as_mut() {
                        st.events.push(TrayEvent::Restore);
                    }
                }
                WM_RBUTTONUP => {
                    let mut guard = hook_slot().lock().unwrap_or_else(|e| e.into_inner());
                    if let Some(st) = guard.as_mut() {
                        st.events.push(TrayEvent::ShowMenu);
                    }
                }
                _ => {}
            }
            return 0;
        }

        if show_msg != 0 && msg == show_msg {
            let mut guard = hook_slot().lock().unwrap_or_else(|e| e.into_inner());
            if let Some(st) = guard.as_mut() {
                st.events.push(TrayEvent::Restore);
            }
            return 0;
        }

        if taskbar_msg != 0 && msg == taskbar_msg {
            let readd = {
                let guard = hook_slot().lock().unwrap_or_else(|e| e.into_inner());
                guard
                    .as_ref()
                    .map(|st| notify_data(st.hwnd, st.current_icon, &st.current_tip))
            };
            if let Some(nid) = readd {
                let ok = unsafe { Shell_NotifyIconW(NIM_ADD, &nid) } != 0;
                let mut guard = hook_slot().lock().unwrap_or_else(|e| e.into_inner());
                if let Some(st) = guard.as_mut() {
                    st.tray_added = ok;
                    st.tray_available = ok;
                    if !ok {
                        st.events.push(TrayEvent::TrayLost);
                    }
                }
            }
            return 0;
        }

        match prev {
            Some(p) => unsafe { CallWindowProcW(Some(p), hwnd, msg, wparam, lparam) },
            None => unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) },
        }
    }

    pub struct TrayHost {
        hwnd: HWND,
        icons: [HICON; 4],
        last_visual: Option<(TrayState, bool)>,
    }

    impl TrayHost {
        /// Attach the Win32 WndProc subclass and register the system tray icon once.
        /// If tray icon registration fails, returns a host with `tray_available() == false`
        /// so `WM_QUERYENDSESSION`/`WM_ENDSESSION`/`WM_DISPLAYCHANGE`/restore still work
        /// while close falls back cleanly without stranding the user.
        pub fn attach(title: &str, initial_state: TrayState, ru: bool) -> Option<Self> {
            let hwnd = find_own_window_by_title(title);
            if hwnd.is_null() {
                return None;
            }
            let icons = [
                create_icon(TrayState::Idle),
                create_icon(TrayState::Connecting),
                create_icon(TrayState::Streaming),
                create_icon(TrayState::Error),
            ];
            let initial_icon = icons[initial_state.icon_index()];
            let tip = initial_state.tooltip(ru).to_string();
            let nid = notify_data(hwnd, initial_icon, &tip);
            let added = !initial_icon.is_null() && unsafe { Shell_NotifyIconW(NIM_ADD, &nid) } != 0;

            let prev_raw = unsafe {
                SetWindowLongPtrW(hwnd, GWLP_WNDPROC, tray_wndproc as *const () as isize)
            };
            let prev_wndproc: WNDPROC = if prev_raw == 0 {
                None
            } else {
                Some(unsafe {
                    std::mem::transmute::<
                        isize,
                        unsafe extern "system" fn(HWND, u32, WPARAM, LPARAM) -> LRESULT,
                    >(prev_raw)
                })
            };

            let mut guard = hook_slot().lock().unwrap_or_else(|e| e.into_inner());
            *guard = Some(HookState {
                hwnd,
                prev_wndproc,
                taskbar_created_msg: taskbar_created_message(),
                show_window_msg: show_window_message(),
                exit_on_close: false,
                tray_added: added,
                tray_available: added,
                current_icon: initial_icon,
                current_tip: tip,
                events: Vec::new(),
                active_stream: None,
            });
            drop(guard);

            Some(Self {
                hwnd,
                icons,
                last_visual: if added {
                    Some((initial_state, ru))
                } else {
                    None
                },
            })
        }

        pub fn tray_available(&self) -> bool {
            let guard = hook_slot().lock().unwrap_or_else(|e| e.into_inner());
            guard.as_ref().is_some_and(|st| st.tray_available)
        }

        pub fn set_exit_on_close(&self, exit_on_close: bool) {
            let mut guard = hook_slot().lock().unwrap_or_else(|e| e.into_inner());
            if let Some(st) = guard.as_mut() {
                st.exit_on_close = exit_on_close;
            }
        }

        pub fn set_active_stream(&self, stream: Option<(Arc<Signals>, Arc<AtomicBool>)>) {
            let mut guard = hook_slot().lock().unwrap_or_else(|e| e.into_inner());
            if let Some(st) = guard.as_mut() {
                st.active_stream = stream;
            }
        }

        pub fn update(&mut self, state: TrayState, ru: bool) {
            if self.last_visual == Some((state, ru)) {
                return;
            }
            let icon = self.icons[state.icon_index()];
            let tip = state.tooltip(ru);
            let nid = {
                let mut guard = hook_slot().lock().unwrap_or_else(|e| e.into_inner());
                let Some(st) = guard.as_mut() else {
                    return;
                };
                if !st.tray_added {
                    return;
                }
                st.current_icon = icon;
                st.current_tip = tip.to_string();
                notify_data(st.hwnd, icon, tip)
            };
            let _ = unsafe { Shell_NotifyIconW(NIM_MODIFY, &nid) };
            // Avoid retrying a failing NIM_MODIFY on every loop tick until state changes or TaskbarCreated fires.
            self.last_visual = Some((state, ru));
        }

        pub fn poll_events(&self) -> Vec<TrayEvent> {
            let mut guard = hook_slot().lock().unwrap_or_else(|e| e.into_inner());
            let Some(st) = guard.as_mut() else {
                return Vec::new();
            };
            std::mem::take(&mut st.events)
        }

        pub fn hide_window(&self) {
            unsafe {
                ShowWindow(self.hwnd, SW_HIDE);
            }
        }

        pub fn restore_window(&self) {
            unsafe {
                if IsIconic(self.hwnd) != 0 {
                    ShowWindow(self.hwnd, SW_RESTORE);
                } else {
                    ShowWindow(self.hwnd, SW_SHOW);
                }
                SetForegroundWindow(self.hwnd);
            }
        }

        pub fn show_context_menu(
            &self,
            ru: bool,
            stream_active_or_searching: bool,
        ) -> Option<usize> {
            let labels = menu_labels(ru, stream_active_or_searching);
            unsafe {
                let menu = CreatePopupMenu();
                if menu.is_null() {
                    return None;
                }
                let open = win::wide(labels.open);
                let toggle = win::wide(labels.toggle);
                let exit = win::wide(labels.exit);
                AppendMenuW(menu, MF_STRING, CMD_OPEN, open.as_ptr());
                AppendMenuW(menu, MF_STRING, CMD_TOGGLE, toggle.as_ptr());
                AppendMenuW(menu, MF_SEPARATOR, 0, null());
                AppendMenuW(menu, MF_STRING, CMD_EXIT, exit.as_ptr());
                SetMenuDefaultItem(menu, CMD_OPEN as u32, 0);

                let mut pt = POINT::default();
                GetCursorPos(&mut pt);
                // Required by Windows shell so clicking outside dismisses the tray popup menu.
                SetForegroundWindow(self.hwnd);
                let cmd = TrackPopupMenu(
                    menu,
                    TPM_RETURNCMD | TPM_RIGHTBUTTON | TPM_BOTTOMALIGN | TPM_NONOTIFY,
                    pt.x,
                    pt.y,
                    0,
                    self.hwnd,
                    null(),
                );
                PostMessageW(self.hwnd, WM_NULL, 0, 0);
                DestroyMenu(menu);
                if cmd > 0 { Some(cmd as usize) } else { None }
            }
        }
    }

    impl Drop for TrayHost {
        fn drop(&mut self) {
            let (prev, nid) = {
                let mut guard = hook_slot().lock().unwrap_or_else(|e| e.into_inner());
                let Some(st) = guard.take() else {
                    return;
                };
                let nid = if st.tray_added {
                    Some(notify_data(st.hwnd, st.current_icon, &st.current_tip))
                } else {
                    None
                };
                (st.prev_wndproc, nid)
            };
            if let Some(nid) = nid {
                unsafe {
                    Shell_NotifyIconW(NIM_DELETE, &nid);
                }
            }
            if let Some(p) = prev {
                unsafe {
                    SetWindowLongPtrW(self.hwnd, GWLP_WNDPROC, p as *const () as isize);
                }
            }
            for icon in &mut self.icons {
                if !icon.is_null() {
                    unsafe {
                        DestroyIcon(*icon);
                    }
                    *icon = null_mut();
                }
            }
        }
    }

    #[cfg(test)]
    pub(super) fn create_and_destroy_icons_once() -> bool {
        let states = [
            TrayState::Idle,
            TrayState::Connecting,
            TrayState::Streaming,
            TrayState::Error,
        ];
        let mut ok = true;
        for state in states {
            let icon = create_icon(state);
            if icon.is_null() {
                ok = false;
            } else {
                unsafe {
                    DestroyIcon(icon);
                }
            }
        }
        ok
    }
}

#[cfg(windows)]
pub use native::{TrayHost, signal_existing_instance};

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wm_close_hides_to_tray_without_exiting_when_tray_available() {
        let mut lc = Lifecycle::new(true);
        assert_eq!(lc.on_close_request(), CloseAction::HideToTray);
        assert!(lc.hidden);
        assert!(!lc.should_exit());
        assert_eq!(lc.hide_count, 1);
    }

    #[test]
    fn missing_tray_never_strands_the_user_hidden() {
        let mut lc = Lifecycle::new(false);
        assert_eq!(lc.on_close_request(), CloseAction::ExitApp);
        assert!(!lc.hidden);
        assert!(lc.should_exit());

        // Losing tray while already hidden forces immediate restore.
        let mut lc2 = Lifecycle::new(true);
        assert_eq!(lc2.on_close_request(), CloseAction::HideToTray);
        assert!(lc2.hidden);
        assert!(lc2.on_tray_lost());
        assert!(!lc2.tray_available);
        assert!(!lc2.hidden);
    }

    #[test]
    fn explicit_exit_shutdown_and_ota_always_exit_even_when_hidden() {
        let mut explicit = Lifecycle::new(true);
        assert_eq!(explicit.on_close_request(), CloseAction::HideToTray);
        explicit.on_explicit_exit();
        assert!(explicit.should_exit());
        assert_eq!(explicit.on_close_request(), CloseAction::ExitApp);

        let mut shutdown = Lifecycle::new(true);
        assert_eq!(shutdown.on_close_request(), CloseAction::HideToTray);
        shutdown.on_session_end();
        assert!(shutdown.session_ending);
        assert!(shutdown.should_exit());
        assert!(!shutdown.hidden);
        assert_eq!(shutdown.on_close_request(), CloseAction::ExitApp);

        let mut ota = Lifecycle::new(true);
        assert_eq!(ota.on_close_request(), CloseAction::HideToTray);
        ota.on_update_install();
        assert!(ota.update_exit);
        assert!(ota.should_exit());
        assert!(!ota.hidden);
        assert_eq!(ota.on_close_request(), CloseAction::ExitApp);
    }

    #[test]
    fn repeated_hide_and_restore_cycles_stay_balanced_without_errors() {
        let mut lc = Lifecycle::new(true);
        for _ in 0..30 {
            assert_eq!(lc.on_close_request(), CloseAction::HideToTray);
            assert!(lc.hidden);
            assert!(!lc.should_exit());
            lc.on_restore();
            assert!(!lc.hidden);
            assert!(!lc.should_exit());
        }
        assert_eq!(lc.hide_count, 30);
        assert_eq!(lc.restore_count, 30);
        assert!(native::create_and_destroy_icons_once());
    }

    #[test]
    fn tray_states_distinguish_idle_connecting_streaming_and_error() {
        assert_eq!(
            TrayState::derive(false, false, false, false, false),
            TrayState::Idle
        );
        assert_eq!(
            TrayState::derive(false, false, false, false, true),
            TrayState::Connecting
        );
        assert_eq!(
            TrayState::derive(true, false, false, false, false),
            TrayState::Connecting
        );
        assert_eq!(
            TrayState::derive(true, false, true, false, false),
            TrayState::Streaming
        );
        assert_eq!(
            TrayState::derive(true, true, true, false, false),
            TrayState::Connecting
        );
        assert_eq!(
            TrayState::derive(false, false, false, true, false),
            TrayState::Error
        );
        // Recovery from error into connecting/streaming.
        assert_eq!(
            TrayState::derive(true, false, false, true, false),
            TrayState::Connecting
        );
        assert_eq!(
            TrayState::derive(true, false, true, true, false),
            TrayState::Streaming
        );
        let indices: std::collections::HashSet<_> = [
            TrayState::Idle,
            TrayState::Connecting,
            TrayState::Streaming,
            TrayState::Error,
        ]
        .into_iter()
        .map(TrayState::icon_index)
        .collect();
        assert_eq!(indices.len(), 4);
    }

    #[test]
    fn icon_bitmaps_differ_across_all_four_states() {
        let idle = render_icon_bgra(TrayState::Idle);
        let conn = render_icon_bgra(TrayState::Connecting);
        let live = render_icon_bgra(TrayState::Streaming);
        let err = render_icon_bgra(TrayState::Error);
        assert_eq!(idle.len(), 32 * 32 * 4);
        assert_ne!(idle, conn);
        assert_ne!(conn, live);
        assert_ne!(live, err);
        assert_ne!(idle, err);
    }

    #[test]
    fn ru_and_en_menu_strings_and_tooltips_are_present() {
        let ru_idle = menu_labels(true, false);
        assert_eq!(ru_idle.open, "Открыть DeckDisplay");
        assert_eq!(ru_idle.toggle, "Подключить");
        assert_eq!(ru_idle.exit, "Выйти");

        let ru_active = menu_labels(true, true);
        assert_eq!(ru_active.toggle, "Остановить");

        let en_idle = menu_labels(false, false);
        assert_eq!(en_idle.open, "Open DeckDisplay");
        assert_eq!(en_idle.toggle, "Connect");
        assert_eq!(en_idle.exit, "Quit");

        let en_active = menu_labels(false, true);
        assert_eq!(en_active.toggle, "Stop");

        for state in [
            TrayState::Idle,
            TrayState::Connecting,
            TrayState::Streaming,
            TrayState::Error,
        ] {
            for ru in [false, true] {
                let tip = state.tooltip(ru);
                assert!(!tip.is_empty());
                assert!(tip.encode_utf16().count() < 128);
            }
        }
    }
}
