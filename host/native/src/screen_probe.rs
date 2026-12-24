//! Independent, low-cost proof that the captured desktop is changing while WGC
//! delivers zero frames. Used only to break silent WGC event starvation; a static
//! desktop never triggers a restart.

use crate::Health;
use std::{thread, time::Duration};
use windows::Win32::{
    Foundation::HANDLE,
    Graphics::Gdi::{
        BI_RGB, BITMAPINFO, BITMAPINFOHEADER, CreateCompatibleBitmap, CreateCompatibleDC,
        DIB_RGB_COLORS, DeleteDC, DeleteObject, GetDC, GetDIBits, GetMonitorInfoW, HBITMAP, HDC,
        HGDIOBJ, MONITORINFO, ReleaseDC, SRCCOPY, SelectObject, StretchBlt,
    },
    System::StationsAndDesktops::{
        CloseDesktop, DESKTOP_ACCESS_FLAGS, DESKTOP_CONTROL_FLAGS, GetUserObjectInformationW,
        OpenInputDesktop, UOI_NAME,
    },
};

const SAMPLE_W: i32 = 64;
const SAMPLE_H: i32 = 36;
const SAMPLE_INTERVAL_MS: u64 = 2000;
// Four consecutive 2 s samples of changed desktop pixels with zero WGC frames.
const TRIGGER_STREAK: u8 = 4;

#[derive(Debug, Default)]
pub(crate) struct StarvationTracker {
    initialized: bool,
    last_captured: u64,
    last_hash: u64,
    streak: u8,
}

impl StarvationTracker {
    pub(crate) fn update(&mut self, captured: u64, hash: u64, valid: bool) -> bool {
        if !valid {
            self.initialized = false;
            self.streak = 0;
            return false;
        }
        if !self.initialized {
            self.initialized = true;
            self.last_captured = captured;
            self.last_hash = hash;
            self.streak = 0;
            return false;
        }
        if captured != self.last_captured {
            self.last_captured = captured;
            self.last_hash = hash;
            self.streak = 0;
            return false;
        }
        if hash != self.last_hash {
            self.last_hash = hash;
            self.streak = self.streak.saturating_add(1);
            if self.streak >= TRIGGER_STREAK {
                self.streak = 0;
                return true;
            }
        } else {
            self.streak = 0;
        }
        false
    }
}

struct InputDesktop(windows::Win32::System::StationsAndDesktops::HDESK);
impl Drop for InputDesktop {
    fn drop(&mut self) {
        unsafe {
            let _ = CloseDesktop(self.0);
        }
    }
}

fn on_default_input_desktop() -> bool {
    let Ok(desk) = (unsafe {
        OpenInputDesktop(
            DESKTOP_CONTROL_FLAGS(0),
            false,
            DESKTOP_ACCESS_FLAGS(0x8000_0000),
        )
    }) else {
        return false;
    };
    let _guard = InputDesktop(desk);
    let mut buf = [0u16; 256];
    let mut needed = 0u32;
    if unsafe {
        GetUserObjectInformationW(
            HANDLE(desk.0),
            UOI_NAME,
            Some(buf.as_mut_ptr().cast()),
            (buf.len() * 2) as u32,
            Some(&mut needed),
        )
    }
    .is_err()
    {
        return false;
    }
    let units = (needed as usize / 2).min(buf.len());
    let name = String::from_utf16_lossy(&buf[..units]);
    name.trim_end_matches('\0').eq_ignore_ascii_case("Default")
}

struct SampleSurface {
    screen_dc: HDC,
    mem_dc: HDC,
    bitmap: HBITMAP,
    previous: HGDIOBJ,
    info: BITMAPINFO,
    buf: Vec<u8>,
}

impl SampleSurface {
    fn new() -> Option<Self> {
        unsafe {
            let screen_dc = GetDC(None);
            if screen_dc.0.is_null() {
                return None;
            }
            let mem_dc = CreateCompatibleDC(Some(screen_dc));
            if mem_dc.0.is_null() {
                ReleaseDC(None, screen_dc);
                return None;
            }
            let bitmap = CreateCompatibleBitmap(screen_dc, SAMPLE_W, SAMPLE_H);
            if bitmap.0.is_null() {
                let _ = DeleteDC(mem_dc);
                ReleaseDC(None, screen_dc);
                return None;
            }
            let previous = SelectObject(mem_dc, HGDIOBJ(bitmap.0));
            let info = BITMAPINFO {
                bmiHeader: BITMAPINFOHEADER {
                    biSize: std::mem::size_of::<BITMAPINFOHEADER>() as u32,
                    biWidth: SAMPLE_W,
                    biHeight: -SAMPLE_H,
                    biPlanes: 1,
                    biBitCount: 32,
                    biCompression: BI_RGB.0,
                    biSizeImage: (SAMPLE_W * SAMPLE_H * 4) as u32,
                    ..Default::default()
                },
                ..Default::default()
            };
            Some(Self {
                screen_dc,
                mem_dc,
                bitmap,
                previous,
                info,
                buf: vec![0u8; (SAMPLE_W * SAMPLE_H * 4) as usize],
            })
        }
    }

    fn sample_hash(&mut self, rect: (i32, i32, i32, i32)) -> Option<u64> {
        let (left, top, right, bottom) = rect;
        let w = right - left;
        let h = bottom - top;
        if w <= 0 || h <= 0 {
            return None;
        }
        unsafe {
            if !StretchBlt(
                self.mem_dc,
                0,
                0,
                SAMPLE_W,
                SAMPLE_H,
                Some(self.screen_dc),
                left,
                top,
                w,
                h,
                SRCCOPY,
            )
            .as_bool()
            {
                return None;
            }
            // Flush deferred GDI batching and unselect the bitmap before GetDIBits:
            // MSDN forbids reading a DIB section while it is selected into a DC.
            let _ = windows::Win32::Graphics::Gdi::GdiFlush();
            let _ = SelectObject(self.mem_dc, self.previous);
            let copied = GetDIBits(
                self.mem_dc,
                self.bitmap,
                0,
                SAMPLE_H as u32,
                Some(self.buf.as_mut_ptr().cast()),
                &mut self.info,
                DIB_RGB_COLORS,
            );
            let _ = SelectObject(self.mem_dc, HGDIOBJ(self.bitmap.0));
            if copied != SAMPLE_H {
                return None;
            }
        }
        let mut hash = 0xcbf29ce484222325u64;
        for &byte in &self.buf {
            hash ^= u64::from(byte);
            hash = hash.wrapping_mul(0x100000001b3);
        }
        Some(hash)
    }
}

impl Drop for SampleSurface {
    fn drop(&mut self) {
        unsafe {
            let _ = SelectObject(self.mem_dc, self.previous);
            let _ = DeleteObject(HGDIOBJ(self.bitmap.0));
            let _ = DeleteDC(self.mem_dc);
            ReleaseDC(None, self.screen_dc);
        }
    }
}

pub(crate) fn start_monitor_probe(health: std::sync::Arc<Health>, hmonitor_addr: usize) {
    thread::spawn(move || {
        let hmonitor =
            windows::Win32::Graphics::Gdi::HMONITOR(hmonitor_addr as *mut core::ffi::c_void);
        let mut info = MONITORINFO {
            cbSize: std::mem::size_of::<MONITORINFO>() as u32,
            ..Default::default()
        };
        if !unsafe { GetMonitorInfoW(hmonitor, &mut info) }.as_bool() {
            return;
        }
        let rect = (
            info.rcMonitor.left,
            info.rcMonitor.top,
            info.rcMonitor.right,
            info.rcMonitor.bottom,
        );
        let Some(mut surface) = SampleSurface::new() else {
            return;
        };
        let mut tracker = StarvationTracker::default();
        loop {
            thread::sleep(Duration::from_millis(SAMPLE_INTERVAL_MS));
            let idle =
                health.wgc_stage.load(std::sync::atomic::Ordering::Acquire) == Health::WGC_IDLE;
            let captured = health.capture.load(std::sync::atomic::Ordering::Acquire);
            let hash = if idle {
                surface.sample_hash(rect)
            } else {
                None
            };
            let valid = hash.is_some() && on_default_input_desktop();
            if tracker.update(captured, hash.unwrap_or(0), valid)
                && health.wgc_stage.load(std::sync::atomic::Ordering::Acquire) == Health::WGC_IDLE
            {
                eprintln!(
                    "WGC delivered no frames for ~8 s while desktop pixels kept changing; requesting capture restart"
                );
                health.wgc_stage(Health::WGC_STARVED);
            }
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn static_desktop_and_streaming_desktop_never_trigger() {
        let mut t = StarvationTracker::default();
        for _ in 0..20 {
            assert!(!t.update(100, 55, true));
        }
        let mut streaming = StarvationTracker::default();
        for i in 0..30 {
            assert!(!streaming.update(i, i.wrapping_mul(97), true));
        }
    }

    #[test]
    fn changing_pixels_without_wgc_frames_trigger_once_per_streak() {
        let mut t = StarvationTracker::default();
        assert!(!t.update(10, 1, true));
        assert!(!t.update(10, 2, true));
        assert!(!t.update(10, 3, true));
        assert!(!t.update(10, 4, true));
        assert!(t.update(10, 5, true));
        assert!(!t.update(10, 6, true));
    }

    #[test]
    fn static_gap_and_secure_desktop_reset_streak_and_require_baseline() {
        let mut t = StarvationTracker::default();
        assert!(!t.update(10, 1, true));
        assert!(!t.update(10, 2, true));
        assert!(!t.update(10, 3, true));
        // Static sample breaks the consecutive-change streak.
        assert!(!t.update(10, 3, true));
        assert!(!t.update(10, 4, true));
        assert!(!t.update(10, 5, true));
        assert!(!t.update(10, 6, true));

        // Non-default input desktop (UAC / lock screen) invalidates baseline.
        assert!(!t.update(10, 7, false));
        assert!(!t.update(10, 8, true));
        assert!(!t.update(10, 9, true));
        assert!(!t.update(10, 10, true));
        assert!(!t.update(10, 11, true));
        assert!(t.update(10, 12, true));
    }
}
