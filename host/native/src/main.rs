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
use windows_capture::{
    capture::{Context, GraphicsCaptureApiHandler},
    frame::Frame,
    graphics_capture_api::InternalCaptureControl,
    monitor::Monitor,
    settings::*,
    window::Window,
};
use yuv::*;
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
struct Capture {
    cfg: Config,
    tx: SyncSender<()>,
    latest: Latest,
    next_tick: i64,
    start: Instant,
    resize: Resizer,
}
impl GraphicsCaptureApiHandler for Capture {
    type Flags = (Config, SyncSender<()>, Latest);
    type Error = Box<dyn std::error::Error + Send + Sync>;
    fn new(ctx: Context<Self::Flags>) -> Result<Self> {
        Ok(Self {
            cfg: ctx.flags.0,
            tx: ctx.flags.1,
            latest: ctx.flags.2,
            next_tick: 0,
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
        if ticks + 5000 < self.next_tick {
            return Ok(());
        }
        let period = 10_000_000 / self.cfg.fps as i64;
        self.next_tick = (self.next_tick + period).max(ticks + period / 2);
        let mut buffer = frame.buffer()?;
        let stride = buffer.row_pitch();
        let pixels = convert(self.cfg, buffer.as_raw_buffer(), stride, &mut self.resize)?;
        drop(buffer);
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
    let settings=Settings::new(item,cursor,DrawBorderSettings::WithoutBorder,SecondaryWindowSettings::Default,if cfg.fps<60 && windows_capture::graphics_capture_api::GraphicsCaptureApi::is_minimum_update_interval_supported().unwrap_or(false) { MinimumUpdateIntervalSettings::Custom(std::time::Duration::from_secs_f64(1.0/cfg.fps as f64)) } else {MinimumUpdateIntervalSettings::Default},DirtyRegionSettings::Default,ColorFormat::Bgra8,(cfg,tx,latest));
    Capture::start(settings).map_err(|e| format!("{e:?}"))?;
    Ok(())
}
