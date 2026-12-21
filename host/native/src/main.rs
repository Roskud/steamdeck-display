mod mf;
use fast_image_resize::{
    FilterType, PixelType, ResizeAlg, ResizeOptions, Resizer,
    images::{Image, ImageRef},
};
use std::io::Read;
use std::{
    sync::{
        Arc, Mutex,
        mpsc::{SyncSender, sync_channel},
    },
    time::Instant,
};
use windows::Win32::Graphics::{Direct3D11::*, Dxgi::Common::DXGI_FORMAT_B8G8R8A8_UNORM};
use windows_capture::d3d11::StagingTexture;
use windows_capture::{
    capture::{Context, GraphicsCaptureApiHandler},
    frame::Frame,
    graphics_capture_api::InternalCaptureControl,
    monitor::Monitor,
    settings::*,
    window::Window,
};
use yuv::*;

// The mapped slice is valid only on the capture thread, up to Unmap.
struct Readback<'a>(&'a ID3D11DeviceContext, &'a ID3D11Texture2D);
impl Drop for Readback<'_> {
    fn drop(&mut self) {
        unsafe { self.0.Unmap(self.1, 0) }
    }
}
type Result<T> = std::result::Result<T, Box<dyn std::error::Error + Send + Sync>>;
#[derive(Clone, Copy)]
struct Config {
    w: u32,
    h: u32,
    fps: u32,
    bitrate: u32,
    sw: u32,
    sh: u32,
}
// WGC must never wait for a slow transform. Only replace unencoded images.
type Latest = Arc<Mutex<Option<(i64, Vec<u8>)>>>;
// Older Windows releases cannot set a target WGC callback interval. Skip
// excess callbacks before touching the staging texture or converting pixels.
struct SoftwarePacer {
    period: i64,
    next_tick: i64,
}
impl SoftwarePacer {
    fn new(fps: u32) -> Self {
        Self {
            period: 10_000_000 / i64::from(fps),
            next_tick: 0,
        }
    }

    fn accept(&mut self, ticks: i64) -> bool {
        if ticks + 5_000 < self.next_tick {
            return false;
        }
        // Keep phase when the source's cadence is uneven. After a long static
        // desktop, start a fresh interval rather than catching up old frames.
        self.next_tick = if ticks >= self.next_tick + self.period {
            ticks + self.period
        } else {
            self.next_tick + self.period
        };
        true
    }
}
struct Capture {
    cfg: Config,
    tx: SyncSender<()>,
    latest: Latest,
    staging: StagingTexture,
    pacer: Option<SoftwarePacer>,
    start: Instant,
    resize: Resizer,
}
impl GraphicsCaptureApiHandler for Capture {
    type Flags = (Config, SyncSender<()>, Latest, bool);
    type Error = Box<dyn std::error::Error + Send + Sync>;
    fn new(ctx: Context<Self::Flags>) -> Result<Self> {
        Ok(Self {
            cfg: ctx.flags.0,
            tx: ctx.flags.1,
            latest: ctx.flags.2,
            staging: StagingTexture::new(
                &ctx.device,
                ctx.flags.0.sw,
                ctx.flags.0.sh,
                DXGI_FORMAT_B8G8R8A8_UNORM,
            )?,
            pacer: ctx.flags.3.then(|| SoftwarePacer::new(ctx.flags.0.fps)),
            start: Instant::now(),
            resize: Resizer::new(),
        })
    }
    fn on_frame_arrived(&mut self, frame: &mut Frame, _: InternalCaptureControl) -> Result<()> {
        let (fw, fh) = (frame.width(), frame.height());
        if (fw, fh) != (self.cfg.sw, self.cfg.sh) {
            return Err(format!("size changed {fw}x{fh}").into());
        }
        let ticks = (self.start.elapsed().as_nanos() / 100) as i64;
        if self.pacer.as_mut().is_some_and(|pacer| !pacer.accept(ticks)) {
            return Ok(());
        }
        // Allocate one staging resource per session instead of one per presentation.
        let context = frame.device_context();
        let target = self.staging.texture();
        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        let pixels = unsafe {
            context.CopyResource(target, frame.as_raw_texture());
            context.Map(target, 0, D3D11_MAP_READ, 0, Some(&mut mapped))?;
            let _guard = Readback(context, target);
            if mapped.pData.is_null() || mapped.RowPitch < fw * 4 {
                return Err("invalid WGC texture pitch".into());
            }
            let len = mapped.RowPitch as usize * fh as usize;
            let source = std::slice::from_raw_parts(mapped.pData.cast::<u8>(), len);
            convert(self.cfg, source, mapped.RowPitch, &mut self.resize)?
        };
        *self.latest.lock().unwrap() = Some((ticks, pixels));
        if let Err(std::sync::mpsc::TrySendError::Disconnected(_)) = self.tx.try_send(()) {
            return Err("encoder stopped".into());
        }
        Ok(())
    }
}
fn convert(cfg: Config, source: &[u8], pitch: u32, resize: &mut Resizer) -> Result<Vec<u8>> {
    let Config { w, h, sw, sh, .. } = cfg;
    let packed;
    let scaled;
    let (bgra, stride) = if (sw, sh) == (w, h) {
        (source, pitch)
    } else {
        let bytes = if pitch != sw * 4 {
            packed = source
                .chunks_exact(pitch as usize)
                .take(sh as usize)
                .flat_map(|row| &row[..(sw * 4) as usize])
                .copied()
                .collect::<Vec<_>>();
            &packed[..]
        } else {
            source
        };
        let src = ImageRef::new(sw, sh, bytes, PixelType::U8x4)?;
        let mut dst = Image::new(w, h, PixelType::U8x4);
        resize.resize(
            &src,
            &mut dst,
            &ResizeOptions::new()
                .use_alpha(false)
                .resize_alg(ResizeAlg::Convolution(FilterType::Bilinear)),
        )?;
        scaled = dst;
        (scaled.buffer(), w * 4)
    };
    let n = (w * h) as usize;
    let mut pixels = vec![0; n + n / 2];
    let (y, uv) = pixels.split_at_mut(n);
    let mut image = YuvBiPlanarImageMut {
        y_plane: BufferStoreMut::Borrowed(y),
        uv_plane: BufferStoreMut::Borrowed(uv),
        width: w,
        height: h,
        y_stride: w,
        uv_stride: w,
    };
    bgra_to_yuv_nv12(
        &mut image,
        bgra,
        stride,
        YuvRange::Limited,
        YuvStandardMatrix::Bt709,
        YuvConversionMode::Balanced,
    )?;
    Ok(pixels)
}
fn main() -> Result<()> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    if args.len() != 9 {
        return Err(
            "expected mode handle width height fps bitrate cursor source_width source_height"
                .into(),
        );
    }
    let cfg = Config {
        w: args[2].parse()?,
        h: args[3].parse()?,
        fps: args[4].parse()?,
        bitrate: args[5].parse()?,
        sw: args[7].parse()?,
        sh: args[8].parse()?,
    };
    if cfg.sw == 0
        || cfg.sh == 0
        || cfg.sw > 8192
        || cfg.sh > 8192
        || cfg.w < 2
        || cfg.h < 2
        || cfg.w > 8192
        || cfg.h > 8192
        || cfg.w % 2 != 0
        || cfg.h % 2 != 0
        || !(1..=60).contains(&cfg.fps)
    {
        return Err("invalid size/fps".into());
    }
    let handle = args[1].parse::<usize>()? as *mut std::ffi::c_void;
    let (tx, rx) = sync_channel(1);
    if args[0] == "test" || args[0] == "pattern" {
        let pace = args[0] == "pattern";
        std::thread::spawn(move || {
            let start = Instant::now();
            for i in 0..if pace { 36000 } else { 60 } {
                if pace {
                    std::thread::sleep(
                        std::time::Duration::from_secs_f64(i as f64 / cfg.fps as f64)
                            .saturating_sub(start.elapsed()),
                    );
                }
                let mut buf = vec![128; (cfg.w * cfg.h * 3 / 2) as usize];
                buf[..(cfg.w * cfg.h) as usize].fill(16 + (i % 60) as u8 * 3);
                if pace {
                    let w = cfg.w as usize;
                    for y in 0..cfg.h as usize {
                        let x = (y + i * 4) % w;
                        buf[y * w + x..y * w + (x + 64).min(w)].fill(224);
                    }
                }
                if tx
                    .send((i as i64 * 10_000_000 / cfg.fps as i64, buf))
                    .is_err()
                {
                    break;
                }
            }
        });
        return mf::run(cfg, rx);
    }
    if args[0] == "raw" {
        let reader = std::thread::spawn(move || -> Result<()> {
            let mut input = std::io::stdin().lock();
            let mut buf = vec![0; (cfg.sw * cfg.sh * 4) as usize];
            let mut resizer = Resizer::new();
            let start = Instant::now();
            loop {
                if let Err(e) = input.read_exact(&mut buf) {
                    if e.kind() == std::io::ErrorKind::UnexpectedEof {
                        return Ok(());
                    }
                    return Err(e.into());
                }
                let pixels = convert(cfg, &buf, cfg.sw * 4, &mut resizer)?;
                tx.send(((start.elapsed().as_nanos() / 100) as i64, pixels))?;
            }
        });
        mf::run(cfg, rx)?;
        return reader.join().map_err(|_| "reader panicked")?;
    }
    if handle.is_null() {
        return Err("invalid display".into());
    }
    drop((tx, rx));
    let latest = Latest::default();
    let pending = latest.clone();
    let (tx, rx) = sync_channel(1);
    std::thread::spawn(move || {
        let frames = rx
            .into_iter()
            .filter_map(move |()| pending.lock().unwrap().take());
        if let Err(err) = mf::run(cfg, frames) {
            eprintln!("H264: {err:?}");
            std::process::exit(1);
        }
    });
    let cursor = if args[6] == "1" {
        CursorCaptureSettings::WithCursor
    } else {
        CursorCaptureSettings::WithoutCursor
    };
    let item: GraphicsCaptureItemType = match args[0].as_str() {
        "monitor" => Monitor::from_raw_hmonitor(handle).try_into()?,
        "window" => Window::from_raw_hwnd(handle).try_into()?,
        _ => return Err("unknown source".into()),
    };
    let native_pacing = windows_capture::graphics_capture_api::GraphicsCaptureApi::is_minimum_update_interval_supported()
        .unwrap_or(false);
    let interval = if native_pacing {
        MinimumUpdateIntervalSettings::Custom(std::time::Duration::from_secs_f64(
            1.0 / f64::from(cfg.fps),
        ))
    } else {
        MinimumUpdateIntervalSettings::Default
    };
    // Windows 10 can control cursor capture but not the newer border property.
    let border = if windows_capture::graphics_capture_api::GraphicsCaptureApi::is_border_settings_supported()
        .unwrap_or(false)
    {
        DrawBorderSettings::WithoutBorder
    } else {
        DrawBorderSettings::Default
    };
    let settings = Settings::new(
        item,
        cursor,
        border,
        SecondaryWindowSettings::Default,
        interval,
        DirtyRegionSettings::Default,
        ColorFormat::Bgra8,
        (cfg, tx, latest, !native_pacing),
    );
    Capture::start(settings).map_err(|e| format!("{e:?}"))?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::SoftwarePacer;

    #[test]
    fn caps_a_high_refresh_source_without_delaying_the_first_frame() {
        let mut pacer = SoftwarePacer::new(30);
        assert!(pacer.accept(0));
        let accepted = (1..144)
            .filter(|&frame| pacer.accept(frame * 10_000_000 / 144))
            .count();
        assert_eq!(accepted + 1, 30);
    }

    #[test]
    fn resumes_after_an_idle_desktop_without_a_catchup_burst() {
        let mut pacer = SoftwarePacer::new(30);
        assert!(pacer.accept(0));
        assert!(pacer.accept(10_000_000));
        assert!(!pacer.accept(10_000_001));
    }
}
