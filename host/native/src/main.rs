mod mf;
mod screen_probe;
use fast_image_resize::{
    FilterType, PixelType, ResizeAlg, ResizeOptions, Resizer,
    images::{Image, ImageRef},
};
use std::io::{self, Read};
use std::{
    collections::TryReserveError,
    sync::{
        Arc, Mutex,
        atomic::{AtomicU8, AtomicU32, AtomicU64, Ordering},
        mpsc::{SyncSender, sync_channel},
    },
    thread,
    time::{Duration, Instant},
};
use windows::Win32::{
    Foundation::E_OUTOFMEMORY,
    Graphics::{
        Direct3D11::*,
        Dxgi::{
            Common::DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_ERROR_DEVICE_HUNG, DXGI_ERROR_DEVICE_REMOVED,
            DXGI_ERROR_DEVICE_RESET, DXGI_ERROR_WAS_STILL_DRAWING,
        },
    },
};
use windows_capture::d3d11::StagingTexture;
use windows_capture::{
    capture::{Context, GraphicsCaptureApiError, GraphicsCaptureApiHandler},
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
// WGC must never wait for a slow resize/color conversion while holding its frame buffer.
// Copy raw BGRA out of the mapped staging texture, unmap immediately, and convert on the encoder thread.
type RawFrame = (i64, u32, Vec<u8>);
type LatestRaw = Arc<Mutex<Option<RawFrame>>>;
type RawRecycle = Arc<Mutex<Vec<u8>>>;

// Media Foundation and stdout are synchronous Windows APIs. A live process
// therefore does not prove that encoded video is still making progress.
#[derive(Default)]
struct Health {
    capture: AtomicU64,
    converted: AtomicU64,
    encoded: AtomicU64,
    stage: AtomicU8,
    stage_ms: AtomicU32,
    wgc_stage: AtomicU8,
    wgc_stage_ms: AtomicU32,
}
impl Health {
    const IDLE: u8 = 0;
    const INPUT: u8 = 1;
    const OUTPUT: u8 = 2;
    const PIPE: u8 = 3;
    pub(crate) const WGC_IDLE: u8 = 0;
    pub(crate) const WGC_ACQUIRE: u8 = 1;
    pub(crate) const WGC_COPY: u8 = 2;
    pub(crate) const WGC_RECOVERY: u8 = 3;
    pub(crate) const WGC_TEARDOWN: u8 = 4;
    pub(crate) const WGC_STARVED: u8 = 5;

    fn stage(&self, stage: u8) {
        self.stage_ms.store(0, Ordering::Release);
        self.stage.store(stage, Ordering::Release);
    }

    pub(crate) fn wgc_stage(&self, stage: u8) {
        self.wgc_stage_ms.store(0, Ordering::Release);
        self.wgc_stage.store(stage, Ordering::Release);
    }

    fn snapshot(&self) -> [u8; 32] {
        let mut out = [0; 32];
        out[..8].copy_from_slice(&self.capture.load(Ordering::Acquire).to_le_bytes());
        out[8..16].copy_from_slice(&self.converted.load(Ordering::Acquire).to_le_bytes());
        out[16..24].copy_from_slice(&self.encoded.load(Ordering::Acquire).to_le_bytes());
        out[24] = self.stage.load(Ordering::Acquire);
        let wgc_stage = self.wgc_stage.load(Ordering::Acquire);
        out[25] = wgc_stage;
        let wgc_elapsed = if wgc_stage == Self::WGC_IDLE {
            self.wgc_stage_ms.store(0, Ordering::Release);
            0
        } else {
            self.wgc_stage_ms
                .fetch_add(250, Ordering::AcqRel)
                .saturating_add(250)
        };
        let wgc_ms = u16::try_from(wgc_elapsed).unwrap_or(u16::MAX);
        out[26..28].copy_from_slice(&wgc_ms.to_le_bytes());
        let elapsed = self
            .stage_ms
            .fetch_add(250, Ordering::AcqRel)
            .saturating_add(250);
        out[28..32].copy_from_slice(&elapsed.to_le_bytes());
        out
    }
}

fn start_health(health: Arc<Health>) {
    thread::spawn(move || {
        loop {
            // The packet lock serializes this with video output. If the pipe itself
            // blocks, heartbeats stop too; a blocked WGC callback is never needed.
            if mf::packet(3, 0, &health.snapshot()).is_err() {
                break;
            }
            thread::sleep(Duration::from_millis(250));
        }
    });
}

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
const READBACK_TIMEOUT: Duration = Duration::from_millis(200);
const READBACK_POLL: Duration = Duration::from_millis(1);
// A single Map can stay busy for 200 ms while the GPU is saturated (game launch
// or a local model upload). Skipping that frame keeps the WGC session alive;
// only an uninterrupted stall of at least MAP_BUSY_STALL_LIMIT restarts capture.
// Keep it below screen_probe's ~8 s STARVED trigger and the host's 10 s timeout.
const MAP_BUSY_STALL_LIMIT: Duration = Duration::from_secs(5);
// Brief pause after skipping a busy frame so a saturated GPU and DWM are not
// hit with back-to-back CopyResource submissions for frames nobody will see.
const MAP_BUSY_SKIP_BACKOFF: Duration = Duration::from_millis(50);

#[derive(Debug)]
enum ReadbackError {
    Timeout,
    Map {
        error: windows::core::Error,
        removed: Option<windows::core::HRESULT>,
    },
    Allocation(TryReserveError),
}
impl std::fmt::Display for ReadbackError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Timeout => write!(
                f,
                "WGC staging Map stayed continuously busy for at least {MAP_BUSY_STALL_LIMIT:?}"
            ),
            Self::Map { error, removed } => {
                write!(f, "WGC staging Map failed: {error:?} (removed={removed:?})")
            }
            Self::Allocation(error) => write!(f, "WGC readback allocation failed: {error}"),
        }
    }
}
impl std::error::Error for ReadbackError {}

#[derive(Debug)]
struct SizeChanged {
    width: u32,
    height: u32,
}
impl std::fmt::Display for SizeChanged {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "size changed {}x{}", self.width, self.height)
    }
}
impl std::error::Error for SizeChanged {}

// Returns Ok(None) on a bounded busy timeout. Other failures are returned
// immediately, and a successful map never waits for the deadline.
fn map_with_timeout<T, E>(
    timeout: Duration,
    mut map: impl FnMut() -> std::result::Result<T, E>,
    is_busy: impl Fn(&E) -> bool,
    mut now: impl FnMut() -> Instant,
    mut pause: impl FnMut(Duration),
) -> std::result::Result<Option<T>, E> {
    let started = now();
    loop {
        match map() {
            Ok(mapped) => return Ok(Some(mapped)),
            Err(error) if !is_busy(&error) => return Err(error),
            Err(_) => {}
        }
        let elapsed = now().saturating_duration_since(started);
        if elapsed >= timeout {
            return Ok(None);
        }
        pause(READBACK_POLL.min(timeout - elapsed));
    }
}

// Counts consecutive bounded Map timeouts. busy_for sums only time actually
// spent polling Map (never inter-frame waits or sleeps), so reaching
// MAP_BUSY_STALL_LIMIT proves at least that much real continuous GPU busyness.
#[derive(Default)]
struct MapBusyTracker {
    busy_for: Duration,
    skipped: u64,
}
impl MapBusyTracker {
    // Returns true only when the session must fail for capture-only recovery;
    // false means skip just this frame and keep the WGC session alive.
    fn on_busy_timeout(&mut self) -> bool {
        self.busy_for = self.busy_for.saturating_add(READBACK_TIMEOUT);
        self.skipped = self.skipped.saturating_add(1);
        self.busy_for >= MAP_BUSY_STALL_LIMIT
    }

    fn on_mapped(&mut self) -> u64 {
        self.busy_for = Duration::ZERO;
        std::mem::take(&mut self.skipped)
    }
}

fn resize_readback(buffer: &mut Vec<u8>, len: usize) -> Result<()> {
    if len > buffer.len() {
        buffer
            .try_reserve_exact(len - buffer.len())
            .map_err(ReadbackError::Allocation)?;
    }
    buffer.resize(len, 0);
    Ok(())
}

struct WgcCopyGuard<'a>(&'a Health);
impl Drop for WgcCopyGuard<'_> {
    fn drop(&mut self) {
        if self.0.wgc_stage.load(Ordering::Acquire) != Health::WGC_RECOVERY {
            self.0.wgc_stage(Health::WGC_IDLE);
        }
    }
}

struct Capture {
    cfg: Config,
    tx: SyncSender<()>,
    latest: LatestRaw,
    recycle: RawRecycle,
    staging: StagingTexture,
    pacer: Option<SoftwarePacer>,
    start: Instant,
    health: Arc<Health>,
    map_busy: MapBusyTracker,
}
impl GraphicsCaptureApiHandler for Capture {
    type Flags = (
        Config,
        SyncSender<()>,
        LatestRaw,
        RawRecycle,
        bool,
        Arc<Health>,
    );
    type Error = Box<dyn std::error::Error + Send + Sync>;
    fn on_frame_acquisition_started(&mut self) {
        self.health.wgc_stage(Health::WGC_ACQUIRE);
    }

    fn on_frame_acquisition_finished(&mut self, failed: bool) {
        self.health.wgc_stage(if failed {
            Health::WGC_RECOVERY
        } else {
            Health::WGC_IDLE
        });
    }

    fn on_capture_ready(&mut self) {
        self.health.wgc_stage(Health::WGC_IDLE);
    }

    fn on_capture_teardown_started(&mut self) {
        self.health.wgc_stage(Health::WGC_TEARDOWN);
    }

    fn new(ctx: Context<Self::Flags>) -> Result<Self> {
        Ok(Self {
            cfg: ctx.flags.0,
            tx: ctx.flags.1,
            latest: ctx.flags.2,
            recycle: ctx.flags.3,
            staging: StagingTexture::new(
                &ctx.device,
                ctx.flags.0.sw,
                ctx.flags.0.sh,
                DXGI_FORMAT_B8G8R8A8_UNORM,
            )?,
            pacer: ctx.flags.4.then(|| SoftwarePacer::new(ctx.flags.0.fps)),
            start: Instant::now(),
            health: ctx.flags.5,
            map_busy: MapBusyTracker::default(),
        })
    }
    fn on_frame_arrived(&mut self, frame: &mut Frame, _: InternalCaptureControl) -> Result<()> {
        let (fw, fh) = (frame.width(), frame.height());
        if (fw, fh) != (self.cfg.sw, self.cfg.sh) {
            return Err(SizeChanged {
                width: fw,
                height: fh,
            }
            .into());
        }
        let ticks = (self.start.elapsed().as_nanos() / 100) as i64;
        if self
            .pacer
            .as_mut()
            .is_some_and(|pacer| !pacer.accept(ticks))
        {
            return Ok(());
        }
        // Allocate one staging resource per session instead of one per presentation.
        // Release the mapped staging readback before any resize or YUV conversion.
        self.health.wgc_stage(Health::WGC_COPY);
        let _wgc_copy = WgcCopyGuard(&self.health);
        let context = frame.device_context();
        let target = self.staging.texture();
        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        let mut raw = std::mem::take(&mut *self.recycle.lock().unwrap());
        let raw_tex = frame.as_raw_texture();
        let pitch = unsafe {
            let mut src_desc = D3D11_TEXTURE2D_DESC::default();
            raw_tex.GetDesc(&mut src_desc);
            if src_desc.Width != self.cfg.sw || src_desc.Height != self.cfg.sh {
                return Err(SizeChanged {
                    width: src_desc.Width,
                    height: src_desc.Height,
                }
                .into());
            }
            if src_desc.Format != DXGI_FORMAT_B8G8R8A8_UNORM {
                return Err(format!(
                    "WGC texture format mismatch: {} (expected format={})",
                    src_desc.Format.0, DXGI_FORMAT_B8G8R8A8_UNORM.0
                )
                .into());
            }
            context.CopyResource(target, raw_tex);
            // A blocking Map with flags=0 can leave the WGC callback forever in
            // driver I/O under GPU/memory pressure. Poll only the documented
            // nonblocking form; a short busy timeout skips just this frame.
            let mapped_result = map_with_timeout(
                READBACK_TIMEOUT,
                || {
                    context.Map(
                        target,
                        0,
                        D3D11_MAP_READ,
                        D3D11_MAP_FLAG_DO_NOT_WAIT.0 as u32,
                        Some(&mut mapped),
                    )
                },
                |error| error.code() == DXGI_ERROR_WAS_STILL_DRAWING,
                Instant::now,
                thread::sleep,
            );
            match mapped_result {
                Ok(Some(())) => {
                    let skipped = self.map_busy.on_mapped();
                    if skipped > 0 {
                        eprintln!("WGC readback resumed after skipping {skipped} busy frames");
                    }
                }
                Ok(None) => {
                    *self.recycle.lock().unwrap() = raw;
                    if !self.map_busy.on_busy_timeout() {
                        // Keep the WGC session, D3D11 device and frame pool
                        // alive. Returning Ok(()) never halts the vendor loop;
                        // `frame` drops normally and its surface returns to the
                        // pool, guard Drop restores WGC_IDLE, and the encoder
                        // keeps waiting on its blocking channel for fresh data.
                        thread::sleep(MAP_BUSY_SKIP_BACKOFF);
                        return Ok(());
                    }
                    self.health.wgc_stage(Health::WGC_RECOVERY);
                    return Err(ReadbackError::Timeout.into());
                }
                Err(error) => {
                    let removed = context.GetDevice().ok().and_then(|device| {
                        device
                            .GetDeviceRemovedReason()
                            .err()
                            .map(|reason| reason.code())
                    });
                    if recoverable_hresult(error.code()) {
                        self.health.wgc_stage(Health::WGC_RECOVERY);
                    }
                    return Err(ReadbackError::Map { error, removed }.into());
                }
            }
            let _guard = Readback(context, target);
            if mapped.pData.is_null() || mapped.RowPitch < fw * 4 {
                return Err("invalid WGC texture pitch".into());
            }
            let len = mapped.RowPitch as usize * fh as usize;
            if raw.len() != len {
                if let Err(error) = resize_readback(&mut raw, len) {
                    self.health.wgc_stage(Health::WGC_RECOVERY);
                    return Err(error.into());
                }
            }
            let source = std::slice::from_raw_parts(mapped.pData.cast::<u8>(), len);
            raw.copy_from_slice(source);
            mapped.RowPitch
        };
        if let Some((_, _, old)) = self.latest.lock().unwrap().replace((ticks, pitch, raw)) {
            *self.recycle.lock().unwrap() = old;
        }
        self.health.capture.fetch_add(1, Ordering::AcqRel);
        if let Err(std::sync::mpsc::TrySendError::Disconnected(_)) = self.tx.try_send(()) {
            return Err("encoder stopped".into());
        }
        Ok(())
    }
}
// The BGRA scratch never crosses threads. Only the owned NV12 output can
// outlive a conversion or be replaced in the latest-frame slot.
struct Converter {
    cfg: Config,
    resize: Resizer,
    packed: Vec<u8>,
    scaled: Option<Image<'static>>,
}
impl Converter {
    fn new(cfg: Config) -> Self {
        Self {
            cfg,
            resize: Resizer::new(),
            packed: Vec::new(),
            scaled: None,
        }
    }

    fn convert_into(&mut self, source: &[u8], pitch: u32, pixels: &mut Vec<u8>) -> Result<()> {
        let Config { w, h, sw, sh, .. } = self.cfg;
        let (bgra, stride) = if (sw, sh) == (w, h) {
            (source, pitch)
        } else {
            let row_bytes = (sw * 4) as usize;
            let source_pitch = pitch as usize;
            let bytes = if source_pitch != row_bytes {
                if source_pitch < row_bytes || source.len() < source_pitch * sh as usize {
                    return Err("invalid padded pixel source".into());
                }
                self.packed.resize(row_bytes * sh as usize, 0);
                for (src, dst) in source
                    .chunks_exact(source_pitch)
                    .zip(self.packed.chunks_exact_mut(row_bytes))
                {
                    dst.copy_from_slice(&src[..row_bytes]);
                }
                self.packed.as_slice()
            } else {
                source
            };
            let src = ImageRef::new(sw, sh, bytes, PixelType::U8x4)?;
            let dst = self
                .scaled
                .get_or_insert_with(|| Image::new(w, h, PixelType::U8x4));
            self.resize.resize(
                &src,
                dst,
                &ResizeOptions::new()
                    .use_alpha(false)
                    .resize_alg(ResizeAlg::Convolution(FilterType::Bilinear)),
            )?;
            (dst.buffer(), w * 4)
        };
        let n = (w * h) as usize;
        let expected = n + n / 2;
        if pixels.len() != expected {
            pixels.resize(expected, 0);
        }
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
        Ok(())
    }

    #[cfg(test)]
    fn convert(&mut self, source: &[u8], pitch: u32) -> Result<Vec<u8>> {
        let mut pixels = Vec::new();
        self.convert_into(source, pitch, &mut pixels)?;
        Ok(pixels)
    }
}

// A finite raw input may end between frames, but not inside a BGRA frame.
fn read_raw_frame(mut input: impl Read, mut frame: &mut [u8]) -> io::Result<bool> {
    let len = frame.len();
    while !frame.is_empty() {
        match input.read(frame) {
            Ok(0) if frame.len() == len => return Ok(false),
            Ok(0) => {
                return Err(io::Error::new(
                    io::ErrorKind::UnexpectedEof,
                    "incomplete raw BGRA frame",
                ));
            }
            Ok(n) => frame = &mut frame[n..],
            Err(err) if err.kind() == io::ErrorKind::Interrupted => continue,
            Err(err) => return Err(err),
        }
    }
    Ok(true)
}

fn recoverable_hresult(code: windows::core::HRESULT) -> bool {
    matches!(
        code,
        E_OUTOFMEMORY
            | DXGI_ERROR_DEVICE_REMOVED
            | DXGI_ERROR_DEVICE_HUNG
            | DXGI_ERROR_DEVICE_RESET
            | DXGI_ERROR_WAS_STILL_DRAWING
    )
}

fn recoverable_readback(error: &ReadbackError) -> bool {
    match error {
        ReadbackError::Timeout | ReadbackError::Allocation(_) => true,
        ReadbackError::Map { error, .. } => recoverable_hresult(error.code()),
    }
}

fn recoverable_capture_error(
    error: &GraphicsCaptureApiError<Box<dyn std::error::Error + Send + Sync>>,
) -> bool {
    use windows_capture::{d3d11, graphics_capture_api};
    match error {
        GraphicsCaptureApiError::FrameHandlerError(error) => error
            .downcast_ref::<ReadbackError>()
            .is_some_and(recoverable_readback),
        GraphicsCaptureApiError::NewHandlerError(error) => error
            .downcast_ref::<d3d11::Error>()
            .is_some_and(|error| match error {
                d3d11::Error::WindowsError(error) => recoverable_hresult(error.code()),
                _ => false,
            }),
        GraphicsCaptureApiError::DirectXError(d3d11::Error::WindowsError(error)) => {
            recoverable_hresult(error.code())
        }
        GraphicsCaptureApiError::GraphicsCaptureApiError(
            graphics_capture_api::Error::WindowsError(error),
        ) => recoverable_hresult(error.code()),
        GraphicsCaptureApiError::GraphicsCaptureApiError(
            graphics_capture_api::Error::DirectXError(d3d11::Error::WindowsError(error)),
        ) => recoverable_hresult(error.code()),
        _ => false,
    }
}

const RESOURCE_EXIT_CODE: i32 = 41;
const MODE_EXIT_CODE: i32 = 42;

fn is_mode_change(error: &(dyn std::error::Error + Send + Sync + 'static)) -> bool {
    let Some(error) =
        error.downcast_ref::<windows_capture::capture::GraphicsCaptureApiError<
            Box<dyn std::error::Error + Send + Sync>,
        >>()
    else {
        return false;
    };
    matches!(error, windows_capture::capture::GraphicsCaptureApiError::FrameHandlerError(e)
        if e.downcast_ref::<SizeChanged>().is_some())
}

fn is_out_of_memory(error: &(dyn std::error::Error + Send + Sync + 'static)) -> bool {
    use windows_capture::{capture::GraphicsCaptureApiError, d3d11, graphics_capture_api};
    type DynError = dyn std::error::Error + 'static;
    fn visit(error: &DynError, depth: u8) -> bool {
        if depth > 16 {
            return false;
        }
        if let Some(win) = error.downcast_ref::<windows::core::Error>()
            && win.code() == E_OUTOFMEMORY
        {
            return true;
        }
        if let Some(rb) = error.downcast_ref::<ReadbackError>()
            && let ReadbackError::Map { error, .. } = rb
        {
            return visit(error, depth + 1);
        }
        if let Some(capture) = error
            .downcast_ref::<GraphicsCaptureApiError<Box<dyn std::error::Error + Send + Sync>>>()
        {
            match capture {
                GraphicsCaptureApiError::DirectXError(inner) => {
                    return visit(inner, depth + 1);
                }
                GraphicsCaptureApiError::GraphicsCaptureApiError(inner) => {
                    return visit(inner, depth + 1);
                }
                GraphicsCaptureApiError::NewHandlerError(inner)
                | GraphicsCaptureApiError::FrameHandlerError(inner) => {
                    return visit(&**inner, depth + 1);
                }
                _ => {}
            }
        }
        if let Some(api) = error.downcast_ref::<graphics_capture_api::Error>() {
            match api {
                graphics_capture_api::Error::DirectXError(inner) => {
                    return visit(inner, depth + 1);
                }
                graphics_capture_api::Error::WindowsError(inner) => {
                    return visit(inner, depth + 1);
                }
                _ => {}
            }
        }
        if let Some(d3d) = error.downcast_ref::<d3d11::Error>()
            && let d3d11::Error::WindowsError(inner) = d3d
        {
            return visit(inner, depth + 1);
        }
        match error.source() {
            Some(next) => visit(next, depth + 1),
            None => false,
        }
    }
    visit(error, 0)
}

fn main() {
    if let Err(error) = run_main() {
        eprintln!("deckdisplay-video: {error:?}");
        let code = if is_out_of_memory(&*error) {
            RESOURCE_EXIT_CODE
        } else if is_mode_change(&*error) {
            MODE_EXIT_CODE
        } else {
            1
        };
        std::process::exit(code);
    }
}

fn run_main() -> Result<()> {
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
    let health = Arc::new(Health::default());
    if matches!(args[0].as_str(), "pattern" | "monitor" | "window") {
        start_health(health.clone());
    }
    if args[0] == "monitor" {
        screen_probe::start_monitor_probe(health.clone(), handle as usize);
    }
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
        return mf::run(cfg, rx, health);
    }
    if args[0] == "raw" {
        let (recycle_tx, recycle_rx) = sync_channel::<Vec<u8>>(1);
        let reader = std::thread::spawn(move || -> Result<()> {
            let mut input = std::io::stdin().lock();
            let mut buf = vec![0; (cfg.sw * cfg.sh * 4) as usize];
            let mut converter = Converter::new(cfg);
            let start = Instant::now();
            loop {
                if !read_raw_frame(&mut input, &mut buf)? {
                    return Ok(());
                }
                let mut pixels = recycle_rx.try_recv().unwrap_or_default();
                converter.convert_into(&buf, cfg.sw * 4, &mut pixels)?;
                tx.send(((start.elapsed().as_nanos() / 100) as i64, pixels))?;
            }
        });
        let mut iter = rx.into_iter();
        mf::run_with(
            cfg,
            |out| {
                let (ticks, pixels) = iter.next()?;
                let prev = std::mem::replace(out, pixels);
                if !prev.is_empty() {
                    let _ = recycle_tx.try_send(prev);
                }
                Some(ticks)
            },
            health,
            false,
        )?;
        return reader.join().map_err(|_| "reader panicked")?;
    }
    if handle.is_null() {
        return Err("invalid display".into());
    }
    drop((tx, rx));
    let latest = LatestRaw::default();
    let recycle = RawRecycle::default();
    let pending = latest.clone();
    let return_buf = recycle.clone();
    let (tx, rx) = sync_channel(1);
    let encoder_health = health.clone();
    std::thread::spawn(move || {
        const MAX_CONSECUTIVE_CONVERT_ERRORS: u32 = 30;
        let mut converter = Converter::new(cfg);
        let mut consecutive_errors = 0u32;
        let next_frame = |out: &mut Vec<u8>| -> Option<i64> {
            loop {
                rx.recv().ok()?;
                let Some((ticks, pitch, raw)) = pending.lock().unwrap().take() else {
                    continue;
                };
                let converted = converter.convert_into(&raw, pitch, out);
                *return_buf.lock().unwrap() = raw;
                match converted {
                    Ok(()) => {
                        encoder_health.converted.fetch_add(1, Ordering::AcqRel);
                        consecutive_errors = 0;
                        return Some(ticks);
                    }
                    Err(err) => {
                        consecutive_errors += 1;
                        eprintln!(
                            "convert ({consecutive_errors}/{MAX_CONSECUTIVE_CONVERT_ERRORS}): {err:?}"
                        );
                        if consecutive_errors >= MAX_CONSECUTIVE_CONVERT_ERRORS {
                            eprintln!("too many consecutive convert errors; stopping");
                            std::process::exit(1);
                        }
                    }
                }
            }
        };
        if let Err(err) = mf::run_with(cfg, next_frame, encoder_health.clone(), false) {
            eprintln!("H264: {err:?}");
            let code = if is_out_of_memory(&*err) {
                RESOURCE_EXIT_CODE
            } else {
                1
            };
            std::process::exit(code);
        }
    });
    let cursor = if args[6] == "1" {
        CursorCaptureSettings::WithCursor
    } else {
        CursorCaptureSettings::WithoutCursor
    };
    if !matches!(args[0].as_str(), "monitor" | "window") {
        return Err("unknown source".into());
    }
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
    let border =
        if windows_capture::graphics_capture_api::GraphicsCaptureApi::is_border_settings_supported()
            .unwrap_or(false)
        {
            DrawBorderSettings::WithoutBorder
        } else {
            DrawBorderSettings::Default
        };
    let mut retry_delay = Duration::from_millis(250);
    loop {
        // Rebuild the item, D3D11 device, frame pool and dispatcher together.
        // Media Foundation and its already-emitted codec header stay alive.
        let item: GraphicsCaptureItemType = match args[0].as_str() {
            "monitor" => Monitor::from_raw_hmonitor(handle).try_into()?,
            "window" => Window::from_raw_hwnd(handle).try_into()?,
            _ => unreachable!(),
        };
        let settings = Settings::new(
            item,
            cursor,
            border,
            SecondaryWindowSettings::Default,
            interval,
            DirtyRegionSettings::Default,
            ColorFormat::Bgra8,
            (
                cfg,
                tx.clone(),
                latest.clone(),
                recycle.clone(),
                !native_pacing,
                health.clone(),
            ),
        );
        match Capture::start(settings) {
            Ok(()) => return Ok(()),
            Err(error) if recoverable_capture_error(&error) => {
                health.wgc_stage(Health::WGC_RECOVERY);
                eprintln!(
                    "WGC/D3D11 capture interrupted by resource pressure; restarting capture only: {error:?}"
                );
                // Do not encode a stale pre-failure image after recovery or keep
                // an extra full-frame allocation alive while memory is scarce.
                latest.lock().unwrap().take();
                thread::sleep(retry_delay);
                retry_delay = (retry_delay * 2).min(Duration::from_secs(2));
            }
            Err(error) => return Err(error.into()),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cfg(sw: u32, sh: u32, w: u32, h: u32) -> Config {
        Config {
            w,
            h,
            sw,
            sh,
            fps: 60,
            bitrate: 18_000_000,
        }
    }

    fn frame(row_bytes: usize, height: usize, salt: usize) -> Vec<u8> {
        (0..row_bytes * height)
            .map(|i| (i * 13 + (i / row_bytes) * 31 + salt * 17) as u8)
            .collect()
    }

    fn pad(source: &[u8], row_bytes: usize, pitch: usize) -> Vec<u8> {
        let mut pixels = vec![0xE7; source.len() / row_bytes * pitch];
        for (src, dst) in source
            .chunks_exact(row_bytes)
            .zip(pixels.chunks_exact_mut(pitch))
        {
            dst[..row_bytes].copy_from_slice(src);
        }
        pixels
    }

    #[test]
    fn padded_scaled_frames_match_tight_frames_with_reused_scratch() {
        let config = cfg(30, 18, 18, 10);
        let mut padded_converter = Converter::new(config);
        let mut packed_address = None;
        let mut scaled_address = None;
        let mut previous = None;
        for salt in 0..4 {
            let tight = frame(120, 18, salt);
            let padded = pad(&tight, 120, 160);
            let nv12 = padded_converter.convert(&padded, 160).unwrap();
            let mut tight_converter = Converter::new(config);
            assert_eq!(nv12, tight_converter.convert(&tight, 120).unwrap());
            assert!(tight_converter.packed.is_empty());
            assert!(previous.as_ref().is_none_or(|v| v != &nv12));
            previous = Some(nv12);
            let packed = padded_converter.packed.as_ptr();
            let scaled = padded_converter.scaled.as_ref().unwrap().buffer().as_ptr();
            assert_eq!(*packed_address.get_or_insert(packed), packed);
            assert_eq!(*scaled_address.get_or_insert(scaled), scaled);
        }
    }

    #[test]
    fn straight_conversion_uses_stride_without_allocating_bgra_scratch() {
        let mut converter = Converter::new(cfg(30, 18, 30, 18));
        let tight = frame(120, 18, 3);
        let padded = pad(&tight, 120, 160);
        assert_eq!(
            converter.convert(&tight, 120).unwrap(),
            converter.convert(&padded, 160).unwrap(),
        );
        assert_eq!(converter.packed.capacity(), 0);
        assert!(converter.scaled.is_none());
    }

    #[test]
    fn raw_input_distinguishes_clean_eof_from_a_truncated_frame() {
        let all = [1, 2, 3, 4, 5, 6, 7, 8];
        let mut frame = [0; 4];
        let mut complete = io::Cursor::new(all);
        assert!(read_raw_frame(&mut complete, &mut frame).unwrap());
        assert_eq!(frame, [1, 2, 3, 4]);
        assert!(read_raw_frame(&mut complete, &mut frame).unwrap());
        assert_eq!(frame, [5, 6, 7, 8]);
        assert!(!read_raw_frame(&mut complete, &mut frame).unwrap());

        let mut truncated = io::Cursor::new(&all[..5]);
        assert!(read_raw_frame(&mut truncated, &mut frame).unwrap());
        assert_eq!(
            read_raw_frame(&mut truncated, &mut frame)
                .unwrap_err()
                .kind(),
            io::ErrorKind::UnexpectedEof,
        );
    }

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

    #[test]
    fn nonblocking_readback_retries_busy_gpu_and_then_succeeds() {
        use std::cell::Cell;
        let now = Cell::new(Instant::now());
        let started = now.get();
        let mut attempts = 0;
        let mapped = map_with_timeout(
            Duration::from_millis(20),
            || {
                attempts += 1;
                if attempts <= 2 { Err("busy") } else { Ok(42) }
            },
            |error| *error == "busy",
            || now.get(),
            |pause| now.set(now.get() + pause),
        );
        assert_eq!(mapped.unwrap(), Some(42));
        assert_eq!(attempts, 3);
        assert_eq!(now.get() - started, Duration::from_millis(2));
    }

    #[test]
    fn readback_busy_timeout_and_fatal_errors_never_wait_forever() {
        use std::cell::Cell;
        let now = Cell::new(Instant::now());
        let started = now.get();
        let timed_out = map_with_timeout(
            Duration::from_millis(10),
            || Err::<(), _>("busy"),
            |_| true,
            || now.get(),
            |pause| now.set(now.get() + pause),
        );
        assert_eq!(timed_out.unwrap(), None);
        assert_eq!(now.get() - started, Duration::from_millis(10));

        let mut attempts = 0;
        let fatal = map_with_timeout(
            Duration::from_secs(5),
            || {
                attempts += 1;
                Err::<(), _>("fatal")
            },
            |_| false,
            Instant::now,
            |_| panic!("fatal map must not sleep"),
        );
        assert_eq!(fatal.unwrap_err(), "fatal");
        assert_eq!(attempts, 1);
    }

    #[test]
    fn busy_map_skips_short_gpu_spikes_and_fails_only_sustained_stalls() {
        let mut tracker = MapBusyTracker::default();
        let mut skips = 0u64;
        while !tracker.on_busy_timeout() {
            skips += 1;
        }
        // 5 s at 200 ms per bounded attempt: 24 skips fit under the limit, the
        // 25th timeout reaches 5 s and fails the session for recovery.
        assert_eq!(skips, 24);
        assert_eq!(MAP_BUSY_STALL_LIMIT, Duration::from_secs(5));

        // A sub-5 s burst only skips frames, and a single successful Map resets
        // the run so an unrelated later burst cannot inherit old busy time.
        let mut tracker = MapBusyTracker::default();
        for expected_skipped in 1..=10 {
            assert!(!tracker.on_busy_timeout());
            assert_eq!(tracker.skipped, expected_skipped);
        }
        assert_eq!(tracker.on_mapped(), 10);
        assert_eq!(tracker.busy_for, Duration::ZERO);
        assert_eq!(tracker.skipped, 0);
        for _ in 0..24 {
            assert!(!tracker.on_busy_timeout());
        }
        assert!(tracker.on_busy_timeout());
    }

    #[test]
    fn oom_exit_classification_is_specific_to_out_of_memory() {
        let oom: Box<dyn std::error::Error + Send + Sync> =
            Box::new(windows::core::Error::from_hresult(E_OUTOFMEMORY));
        let fatal: Box<dyn std::error::Error + Send + Sync> = Box::new(
            windows::core::Error::from_hresult(windows::core::HRESULT(0x80070057u32 as i32)),
        );
        assert!(is_out_of_memory(&*oom));
        assert!(!is_out_of_memory(&*fatal));

        let inner: Box<dyn std::error::Error + Send + Sync> = Box::new(SizeChanged {
            width: 1600,
            height: 900,
        });
        let wrapped: Box<dyn std::error::Error + Send + Sync> =
            Box::new(GraphicsCaptureApiError::FrameHandlerError(inner));
        assert!(is_mode_change(&*wrapped));
        assert!(!is_out_of_memory(&*wrapped));
    }

    #[test]
    fn oom_exit_classification_unwraps_nested_capture_errors() {
        use windows_capture::{d3d11, graphics_capture_api};
        let win_oom = || windows::core::Error::from_hresult(E_OUTOFMEMORY);

        let pool_err: GraphicsCaptureApiError<Box<dyn std::error::Error + Send + Sync>> =
            windows_capture::capture::GraphicsCaptureApiError::GraphicsCaptureApiError(
                graphics_capture_api::Error::WindowsError(win_oom()),
            );
        let from_pool: Box<dyn std::error::Error + Send + Sync> = Box::new(pool_err);
        assert!(is_out_of_memory(&*from_pool));

        type CaptureError = windows_capture::capture::GraphicsCaptureApiError<
            Box<dyn std::error::Error + Send + Sync>,
        >;
        let from_map: CaptureError =
            GraphicsCaptureApiError::FrameHandlerError(Box::new(ReadbackError::Map {
                error: win_oom(),
                removed: None,
            }));
        assert!(is_out_of_memory(&from_map));

        let from_device: CaptureError = GraphicsCaptureApiError::NewHandlerError(Box::new(
            d3d11::Error::WindowsError(win_oom()),
        ));
        assert!(is_out_of_memory(&from_device));

        let fatal_map: CaptureError =
            GraphicsCaptureApiError::FrameHandlerError(Box::new(ReadbackError::Map {
                error: windows::core::Error::from_hresult(windows::core::HRESULT(
                    0x80070057u32 as i32,
                )),
                removed: None,
            }));
        assert!(!is_out_of_memory(&fatal_map));
    }

    #[test]
    fn wgc_teardown_stage_is_reported_and_resets_on_idle() {
        let health = Health::default();
        health.wgc_stage(Health::WGC_TEARDOWN);
        let first = health.snapshot();
        assert_eq!(first[25], Health::WGC_TEARDOWN);
        assert_eq!(u16::from_le_bytes([first[26], first[27]]), 250);
        let second = health.snapshot();
        assert_eq!(u16::from_le_bytes([second[26], second[27]]), 500);
        health.wgc_stage(Health::WGC_IDLE);
        let idle = health.snapshot();
        assert_eq!(idle[25], Health::WGC_IDLE);
        assert_eq!(u16::from_le_bytes([idle[26], idle[27]]), 0);
    }

    #[test]
    fn only_resource_pressure_and_device_loss_trigger_capture_recovery() {
        assert!(recoverable_hresult(E_OUTOFMEMORY));
        assert!(recoverable_hresult(DXGI_ERROR_DEVICE_REMOVED));
        assert!(recoverable_hresult(DXGI_ERROR_DEVICE_HUNG));
        assert!(recoverable_hresult(DXGI_ERROR_DEVICE_RESET));
        assert!(!recoverable_hresult(windows::core::HRESULT(0)));
        assert!(recoverable_readback(&ReadbackError::Timeout));
        assert!(!recoverable_readback(&ReadbackError::Map {
            error: windows::core::Error::from_hresult(windows::core::HRESULT(0x80070057u32 as i32)),
            removed: None,
        }));

        let timeout: Box<dyn std::error::Error + Send + Sync> = Box::new(ReadbackError::Timeout);
        assert!(recoverable_capture_error(
            &GraphicsCaptureApiError::FrameHandlerError(timeout)
        ));
        let fatal: Box<dyn std::error::Error + Send + Sync> = From::from("size changed");
        assert!(!recoverable_capture_error(
            &GraphicsCaptureApiError::FrameHandlerError(fatal)
        ));
    }

    #[test]
    fn convert_into_reuses_nv12_output_buffer_without_reallocating() {
        let config = cfg(30, 18, 18, 10);
        let mut converter = Converter::new(config);
        let mut out = Vec::new();
        let mut out_ptr = None;
        for salt in 0..4 {
            let tight = frame(120, 18, salt);
            converter.convert_into(&tight, 120, &mut out).unwrap();
            let ptr = out.as_ptr();
            assert_eq!(*out_ptr.get_or_insert(ptr), ptr);
            let mut reference = Converter::new(config);
            assert_eq!(out, reference.convert(&tight, 120).unwrap());
        }
    }
}
