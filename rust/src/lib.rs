//! DeckDisplay v1 wire protocol and shared UI.
pub mod protocol;
pub mod ui;
pub mod vdd_setup;
pub use protocol::*;
use std::{
    io::{self, Read, Write},
    net::TcpStream,
    sync::OnceLock,
    time::Instant,
};
pub const PORT: u16 = DD_DEFAULT_PORT;
pub const VERSION: &str = env!("CARGO_PKG_VERSION");
pub fn us() -> u64 {
    static BASE: OnceLock<Instant> = OnceLock::new();
    BASE.get_or_init(Instant::now).elapsed().as_micros() as u64
}
pub fn arg(key: &str) -> Option<String> {
    let mut args = std::env::args().skip(1);
    while let Some(a) = args.next() {
        if a == key {
            return args.next();
        }
        if let Some(t) = a.strip_prefix(&format!("{key}=")) {
            return Some(t.to_string());
        }
    }
    None
}
pub fn flag(key: &str) -> bool {
    std::env::args().any(|a| a == key || a.starts_with(&format!("{key}=")))
}
pub fn val<'a>(s: &'a str, k: &str) -> &'a str {
    s.lines()
        .filter_map(|l| l.split_once('='))
        .find(|(key, _)| *key == k)
        .map(|(_, v)| v.trim())
        .unwrap_or("")
}
pub fn text(s: &str) -> String {
    s.replace(['\n', '\r'], " ").chars().take(80).collect()
}
pub fn le16(b: &[u8]) -> u16 {
    u16::from_le_bytes(b[..2].try_into().unwrap())
}
pub fn le32(b: &[u8]) -> u32 {
    u32::from_le_bytes(b[..4].try_into().unwrap())
}
pub fn le64(b: &[u8]) -> u64 {
    u64::from_le_bytes(b[..8].try_into().unwrap())
}
pub fn link(ip: std::net::IpAddr) -> &'static str {
    if ip.is_loopback() {
        "local"
    } else if matches!(ip.to_string().as_str(), "10.77.77.2" | "169.254.77.2") {
        "usb"
    } else {
        "wifi"
    }
}
pub fn send(s: &mut TcpStream, t: u8, flags: u8, data: &[u8]) -> io::Result<()> {
    if data.len() > 8388608 {
        return Err(io::Error::other("packet too long"));
    }
    let mut buf = Vec::with_capacity(data.len() + 8);
    buf.extend((data.len() as u32).to_le_bytes());
    buf.extend([t, flags, 0, 0]);
    buf.extend(data);
    s.write_all(&buf)
}
pub fn recv(s: &mut TcpStream) -> io::Result<(u8, u8, Vec<u8>)> {
    let mut data = Vec::new();
    let (kind, flags, _) = recv_into(s, &mut data)?;
    Ok((kind, flags, data))
}

/// Keep initialized storage across packets, exposing only the current payload.
/// A small ping between video frames must not force zeroing the next frame.
pub fn recv_into<'a>(
    s: &mut impl Read,
    storage: &'a mut Vec<u8>,
) -> io::Result<(u8, u8, &'a mut [u8])> {
    let mut h = [0; DD_HEADER_SIZE];
    s.read_exact(&mut h)?;
    let n = le32(&h) as usize;
    if n > 8388608 {
        return Err(io::Error::other("packet too long"));
    }
    if storage.len() < n {
        storage.resize(n, 0);
    }
    let data = &mut storage[..n];
    s.read_exact(data)?;
    Ok((h[4], h[5], data))
}
pub fn screenshot(c: &mut sdl2::render::WindowCanvas, p: &str) -> Result<(), String> {
    let (w, h) = c.output_size()?;
    let fmt = sdl2::pixels::PixelFormatEnum::RGB24;
    let mut pixels = c.read_pixels(None, fmt)?;
    sdl2::surface::Surface::from_data(&mut pixels, w, h, w * 3, fmt)?.save_bmp(p)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn smaller_packets_never_expose_old_bytes_or_discard_frame_storage() {
        let mut storage = Vec::new();
        let mut growths = 0;
        for (i, n) in [65536usize, DD_PING_SIZE, 0, 17000, 65536]
            .into_iter()
            .enumerate()
        {
            let mut wire = (n as u32).to_le_bytes().to_vec();
            wire.extend([DD_MSG_VIDEO_FRAME, i as u8, 0, 0]);
            wire.resize(DD_HEADER_SIZE + n, i as u8);
            let before = storage.capacity();
            let (kind, flags, data) = recv_into(&mut wire.as_slice(), &mut storage).unwrap();
            assert_eq!((kind, flags), (DD_MSG_VIDEO_FRAME, i as u8));
            assert_eq!(data, &wire[DD_HEADER_SIZE..]);
            assert_eq!(storage.len(), 65536);
            growths += usize::from(before != storage.capacity());
        }
        assert_eq!(growths, 1);
    }

    #[test]
    fn invalid_length_or_partial_read_cannot_replay_previous_payload() {
        let mut storage = vec![42; 32];
        let mut wire = [0xff; DD_HEADER_SIZE];
        assert!(recv_into(&mut wire.as_slice(), &mut storage).is_err());
        assert_eq!(storage.len(), 32);
        wire[..4].copy_from_slice(&32u32.to_le_bytes());
        assert_eq!(
            recv_into(&mut wire.as_slice(), &mut storage)
                .unwrap_err()
                .kind(),
            io::ErrorKind::UnexpectedEof
        );
    }
}
