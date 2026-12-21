//! Host status reflects completed socket writes, not decoder acknowledgments.
#[derive(Clone, Copy, Default, PartialEq, Debug)]
pub enum Stage {
    #[default]
    Client,
    Display,
    FirstFrame,
    Live,
    Quiet,
}

#[derive(Clone, Copy, Default)]
pub struct Progress {
    phase: Stage,
    pub size: (u16, u16),
    pub fps: Option<u64>,
    last_frame: u64,
    sample: u64,
    count: u64,
}
impl Progress {
    pub fn preparing(&mut self) {
        self.phase = Stage::Display;
    }
    pub fn capturing(&mut self, w: u16, h: u16, now: u64) {
        *self = Self {
            phase: Stage::FirstFrame,
            size: (w, h),
            sample: now,
            ..Self::default()
        };
    }
    pub fn sent(&mut self, now: u64) {
        self.phase = Stage::Live;
        self.last_frame = now;
        self.count += 1;
        let elapsed = now.saturating_sub(self.sample);
        if elapsed >= 1_000_000 {
            self.fps = Some((self.count * 1_000_000 + elapsed / 2) / elapsed);
            self.count = 0;
            self.sample = now;
        }
    }
    pub fn stage(&self, now: u64) -> Stage {
        // WGC can legitimately go quiet on a static desktop. Report the gap
        // without assuming a crash or automatically tearing down the display.
        if self.phase == Stage::Live && now.saturating_sub(self.last_frame) >= 3_000_000 {
            Stage::Quiet
        } else {
            self.phase
        }
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn only_a_sent_frame_goes_live_and_quiet_capture_is_visible() {
        let mut p = Progress::default();
        assert_eq!(p.stage(0), Stage::Client);
        p.preparing();
        assert_eq!(p.stage(0), Stage::Display);
        p.capturing(1280, 800, 0);
        assert_eq!(p.stage(4_000_000), Stage::FirstFrame);
        for n in 1..=60 {
            p.sent(n * 1_000_000 / 60);
        }
        assert_eq!(p.fps, Some(60));
        assert_eq!(p.stage(1_000_000), Stage::Live);
        assert_eq!(p.stage(4_000_000), Stage::Quiet);
        p.sent(4_000_001);
        assert_eq!(p.stage(4_000_001), Stage::Live);
        p.capturing(1280, 720, 5_000_000);
        assert_eq!(p.stage(5_000_000), Stage::FirstFrame);
        assert_eq!(p.fps, None);
        assert_eq!(p.size, (1280, 720));
    }
}
