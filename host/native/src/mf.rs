//! Synchronous Microsoft H.264 transform. COM objects stay on this thread.
use crate::{Config, Result};
use std::{
    io::{self, Write},
    mem::ManuallyDrop,
    ptr,
};
use windows::{
    Win32::{
        Media::MediaFoundation::*,
        System::{Com::*, Variant::VARIANT},
    },
    core::Interface,
};

struct BufferLock<'a>(&'a IMFMediaBuffer);
impl Drop for BufferLock<'_> {
    fn drop(&mut self) {
        let _ = unsafe { self.0.Unlock() };
    }
}

fn packet_header(kind: u8, pts: u32, len: usize) -> [u8; 9] {
    let mut header = [0u8; 9];
    header[0] = kind;
    header[1..5].copy_from_slice(&pts.to_le_bytes());
    header[5..9].copy_from_slice(&(len as u32).to_le_bytes());
    header
}

fn packet(kind: u8, pts: u32, data: &[u8]) -> Result<()> {
    let header = packet_header(kind, pts, data.len());
    let mut out = io::stdout().lock();
    out.write_all(&header)?;
    out.write_all(data)?;
    out.flush()?;
    Ok(())
}

pub fn run(cfg: Config, rx: impl IntoIterator<Item = (i64, Vec<u8>)>) -> Result<()> {
    let mut iter = rx.into_iter();
    run_with(cfg, |frame| {
        let (ticks, pixels) = iter.next()?;
        *frame = pixels;
        Some(ticks)
    })
}

pub fn run_with(cfg: Config, next_frame: impl FnMut(&mut Vec<u8>) -> Option<i64>) -> Result<()> {
    unsafe {
        CoInitializeEx(None, COINIT_MULTITHREADED).ok()?;
        MFStartup(MF_VERSION, MFSTARTUP_FULL)?;
        let result = encode(cfg, next_frame);
        MFShutdown()?;
        CoUninitialize();
        result
    }
}

fn configure_encoder(cfg: &Config, cabac: bool) -> Result<(IMFTransform, Vec<u8>)> {
    unsafe {
        let enc: IMFTransform =
            CoCreateInstance(&CLSID_MSH264EncoderMFT, None, CLSCTX_INPROC_SERVER)?;
        let codec: ICodecAPI = enc.cast()?;
        codec.SetValue(&CODECAPI_AVLowLatencyMode, &VARIANT::from(true))?;
        let _ = codec.SetValue(&CODECAPI_AVEncCommonRealTime, &VARIANT::from(true));
        let _ = codec.SetValue(&CODECAPI_AVEncMPVGOPSize, &VARIANT::from(cfg.fps));
        if cabac {
            // Keep the stream live: no frame reordering, even in Main profile.
            codec.SetValue(&CODECAPI_AVEncMPVDefaultBPictureCount, &VARIANT::from(0u32))?;
            codec.SetValue(&CODECAPI_AVEncH264CABACEnable, &VARIANT::from(true))?;
        }
        for output in [true, false] {
            let mt = MFCreateMediaType()?;
            mt.SetGUID(&MF_MT_MAJOR_TYPE, &MFMediaType_Video)?;
            mt.SetGUID(
                &MF_MT_SUBTYPE,
                if output {
                    &MFVideoFormat_H264
                } else {
                    &MFVideoFormat_NV12
                },
            )?;
            mt.SetUINT64(&MF_MT_FRAME_SIZE, ((cfg.w as u64) << 32) | cfg.h as u64)?;
            mt.SetUINT64(&MF_MT_FRAME_RATE, ((cfg.fps as u64) << 32) | 1)?;
            mt.SetUINT64(&MF_MT_PIXEL_ASPECT_RATIO, (1u64 << 32) | 1)?;
            mt.SetUINT32(&MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive.0 as u32)?;
            if output {
                mt.SetUINT32(&MF_MT_AVG_BITRATE, cfg.bitrate)?;
                mt.SetUINT32(&MF_MT_MPEG2_PROFILE, if cabac { 77 } else { 66 })?;
                enc.SetOutputType(0, &mt, 0)?;
            } else {
                enc.SetInputType(0, &mt, 0)?;
            }
        }
        let format = enc.GetOutputCurrentType(0)?;
        let mut extra = vec![0; format.GetBlobSize(&MF_MT_MPEG_SEQUENCE_HEADER)? as usize];
        format.GetBlob(&MF_MT_MPEG_SEQUENCE_HEADER, &mut extra, None)?;
        Ok((enc, extra))
    }
}

fn submit_input_with_retry<E: std::error::Error + Send + Sync + 'static>(
    mut submit: impl FnMut() -> std::result::Result<(), E>,
    mut drain: impl FnMut() -> Result<()>,
    is_not_accepting: impl Fn(&E) -> bool,
) -> Result<()> {
    if let Err(err) = submit() {
        if is_not_accepting(&err) {
            drain()?;
            submit()?;
        } else {
            return Err(err.into());
        }
    }
    Ok(())
}

unsafe fn drain_output(enc: &IMFTransform, sample: &IMFSample, dst: &IMFMediaBuffer) -> Result<()> {
    let mut addr = ptr::null_mut();
    unsafe {
        loop {
            dst.SetCurrentLength(0)?;
            let mut out = MFT_OUTPUT_DATA_BUFFER {
                pSample: ManuallyDrop::new(Some(sample.clone())),
                ..Default::default()
            };
            let res = enc.ProcessOutput(0, std::slice::from_mut(&mut out), &mut 0);
            ManuallyDrop::drop(&mut out.pEvents);
            let produced = ManuallyDrop::take(&mut out.pSample);
            if let Err(e) = res {
                if e.code() == MF_E_TRANSFORM_NEED_MORE_INPUT {
                    break;
                }
                return Err(e.into());
            }
            let s = produced.ok_or("encoder did not return a sample")?;
            let buf = s.ConvertToContiguousBuffer()?;
            let ts = (s.GetSampleTime()? / 10_000) as u32;
            let mut len = 0;
            buf.Lock(&mut addr, None, Some(&mut len))?;
            let _lock = BufferLock(&buf);
            if len == 0 {
                break;
            }
            let bytes = std::slice::from_raw_parts(addr, len as usize);
            let idr = bytes
                .windows(4)
                .any(|p| p[..3] == [0, 0, 1] && p[3] & 31 == 5);
            packet(if idr { 2 } else { 1 }, ts, bytes)?;
        }
    }
    Ok(())
}

fn encode(cfg: Config, mut next_frame: impl FnMut(&mut Vec<u8>) -> Option<i64>) -> Result<()> {
    // Fallback uses a fresh transform. Do not retry after emitting a codec
    // header, because a peer must not see the stream's profile change silently.
    let (enc, extra) = match configure_encoder(&cfg, true) {
        Ok(configured) => configured,
        Err(err) => {
            eprintln!("Media Foundation Main/CABAC unavailable, using Baseline: {err}");
            configure_encoder(&cfg, false)?
        }
    };
    unsafe {
        packet(0, 0, &extra)?;
        enc.ProcessMessage(MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0)?;
        enc.ProcessMessage(MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0)?;
        let cap = enc.GetOutputStreamInfo(0)?.cbSize.max(cfg.w * cfg.h * 2);
        let sample = MFCreateSample()?;
        let dst = MFCreateMemoryBuffer(cap)?;
        sample.AddBuffer(&dst)?;
        let mut frame = Vec::new();
        while let Some(ticks) = next_frame(&mut frame) {
            let input = MFCreateSample()?;
            let src = MFCreateMemoryBuffer(frame.len() as u32)?;
            {
                let mut addr = ptr::null_mut();
                src.Lock(&mut addr, None, None)?;
                let _lock = BufferLock(&src);
                ptr::copy_nonoverlapping(frame.as_ptr(), addr, frame.len());
            }
            src.SetCurrentLength(frame.len() as u32)?;
            input.AddBuffer(&src)?;
            input.SetSampleTime(ticks)?;
            input.SetSampleDuration(10_000_000 / cfg.fps as i64)?;
            submit_input_with_retry(
                || enc.ProcessInput(0, &input, 0),
                || drain_output(&enc, &sample, &dst),
                |err| err.code() == MF_E_NOTACCEPTING,
            )?;
            drain_output(&enc, &sample, &dst)?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn packet_header_preserves_9_byte_wire_format() {
        let header = packet_header(2, 0x1122_3344, 0x0102_0304);
        assert_eq!(header, [2, 0x44, 0x33, 0x22, 0x11, 0x04, 0x03, 0x02, 0x01]);
    }

    #[test]
    fn submit_input_retries_once_after_draining_on_not_accepting() {
        let mut attempts = 0;
        let mut drains = 0;
        submit_input_with_retry(
            || {
                attempts += 1;
                if attempts == 1 {
                    Err(io::Error::new(io::ErrorKind::WouldBlock, "not accepting"))
                } else {
                    Ok(())
                }
            },
            || {
                drains += 1;
                Ok(())
            },
            |err| err.kind() == io::ErrorKind::WouldBlock,
        )
        .unwrap();
        assert_eq!(attempts, 2);
        assert_eq!(drains, 1);

        let err = submit_input_with_retry(
            || Err(io::Error::new(io::ErrorKind::Other, "fatal")),
            || {
                drains += 1;
                Ok(())
            },
            |err| err.kind() == io::ErrorKind::WouldBlock,
        )
        .unwrap_err();
        assert_eq!(err.to_string(), "fatal");
        assert_eq!(drains, 1);
    }
}
