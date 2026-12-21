use super::*;
use std::os::windows::io::AsRawHandle;
use windows_sys::Win32::{
    Foundation::*,
    System::{Diagnostics::ToolHelp::*, ProcessStatus::*, Threading::*},
};
fn cpu(h: HANDLE) -> (usize, u64) {
    unsafe {
        let mut m = PROCESS_MEMORY_COUNTERS::default();
        let size = size_of::<PROCESS_MEMORY_COUNTERS>() as u32;
        GetProcessMemoryInfo(h, &mut m, size);
        let mut k = FILETIME::default();
        let mut u = k;
        GetProcessTimes(
            h,
            &mut FILETIME::default(),
            &mut FILETIME::default(),
            &mut k,
            &mut u,
        );
        let ticks = |t: FILETIME| ((t.dwHighDateTime as u64) << 32) + t.dwLowDateTime as u64;
        (m.WorkingSetSize >> 20, ticks(k) + ticks(u))
    }
}
pub struct Meter {
    prev: (u64, u64, u64),
    interval: u64,
    pub peak: u64,
    pub rtt: u32,
}
impl Meter {
    pub fn start(worker: &Child) -> Self {
        unsafe {
            Self {
                prev: (
                    us(),
                    cpu(GetCurrentProcess()).1,
                    cpu(worker.as_raw_handle()).1,
                ),
                interval: std::env::var("DECKDISPLAY_RESOURCE_INTERVAL")
                    .ok()
                    .and_then(|v| v.parse::<u64>().ok())
                    .unwrap_or(60)
                    .clamp(1, 3600)
                    * 1000000,
                peak: 0,
                rtt: 0,
            }
        }
    }
    pub fn update(&mut self, worker: &Child) {
        unsafe {
            let now = us();
            let dt = now - self.prev.0;
            if dt < self.interval {
                return;
            }
            let me = GetCurrentProcess();
            let mut handles = 0;
            GetProcessHandleCount(me, &mut handles);
            let mut count = 0;
            let snap = CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0);
            if snap != INVALID_HANDLE_VALUE {
                let mut t = THREADENTRY32::default();
                t.dwSize = size_of::<THREADENTRY32>() as u32;
                let mut more = Thread32First(snap, &mut t);
                while more != 0 {
                    if t.th32OwnerProcessID == std::process::id() {
                        count += 1
                    }
                    more = Thread32Next(snap, &mut t)
                }
                CloseHandle(snap);
            }
            let (mb, tc) = cpu(me);
            let (emb, te) = cpu(worker.as_raw_handle());
            let load = |t: u64| {
                (t as f64 * 10.
                    / dt as f64
                    / thread::available_parallelism().map_or(1, |v| v.get()) as f64)
                    .min(100.)
            };
            log(&format!(
                "resources: program {mb} MB, {handles} handles, {count} threads, GDI {}, USER {} | encoder {emb} MB | interval CPU: app {:.2} %, encoder {:.2} % | peak RTT {} us | peak send busy {} us",
                GetGuiResources(me, 0),
                GetGuiResources(me, 1),
                load(tc.saturating_sub(self.prev.1)),
                load(te.saturating_sub(self.prev.2)),
                self.rtt,
                self.peak
            ));
            self.prev = (now, tc, te);
            self.peak = 0;
            self.rtt = 0;
        }
    }
}
