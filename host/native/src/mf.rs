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

fn packet(kind: u8, pts: u32, data: &[u8]) -> Result<()> {
    let mut out = io::stdout().lock();
    out.write_all(&[kind])?;
    out.write_all(&pts.to_le_bytes())?;
    out.write_all(&(data.len() as u32).to_le_bytes())?;
    out.write_all(data)?;
    out.flush()?;
    Ok(())
}

pub fn run(cfg: Config, rx: impl IntoIterator<Item = (i64, Vec<u8>)>) -> Result<()> {
    unsafe {
        CoInitializeEx(None, COINIT_MULTITHREADED).ok()?;
        MFStartup(MF_VERSION, MFSTARTUP_FULL)?;
        let result = encode(cfg, rx);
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

fn encode(cfg: Config, rx: impl IntoIterator<Item = (i64, Vec<u8>)>) -> Result<()> {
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
        for (ticks, frame) in rx {
            let input = MFCreateSample()?;
            let src = MFCreateMemoryBuffer(frame.len() as u32)?;
            let mut addr = ptr::null_mut();
            src.Lock(&mut addr, None, None)?;
            ptr::copy_nonoverlapping(frame.as_ptr(), addr, frame.len());
            src.Unlock()?;
            src.SetCurrentLength(frame.len() as u32)?;
            input.AddBuffer(&src)?;
            input.SetSampleTime(ticks)?;
            input.SetSampleDuration(10_000_000 / cfg.fps as i64)?;
            enc.ProcessInput(0, &input, 0)?;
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
                if len == 0 {
                    buf.Unlock()?;
                    break;
                }
                let bytes = std::slice::from_raw_parts(addr, len as usize);
                let idr = bytes
                    .windows(4)
                    .any(|p| p[..3] == [0, 0, 1] && p[3] & 31 == 5);
                let result = packet(if idr { 2 } else { 1 }, ts, bytes);
                buf.Unlock()?;
                result?;
            }
        }
        Ok(())
    }
}
