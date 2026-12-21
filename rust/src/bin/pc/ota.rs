use super::*;
use sha2::{Digest, Sha256};
const ASSET: &str = "DeckDisplay-Setup-x64.exe";
fn version(v: &str) -> Result<[u32; 3]> {
    let mut parts = [0; 3];
    let mut nums = v.split('.');
    for part in &mut parts {
        let n = nums.next().ok_or("short tag")?;
        if n.len() > 6 || !n.bytes().all(|c| c.is_ascii_digit()) {
            return Err("invalid tag".into());
        }
        *part = n.parse()?
    }
    if nums.next().is_some() {
        return Err("invalid tag".into());
    }
    Ok(parts)
}
fn get(url: &str, limit: u64) -> Result<Vec<u8>> {
    let mut child = hidden(r"C:\Windows\System32\curl.exe")
        .args([
            "-q",
            "--proto",
            "=https",
            "--proto-redir",
            "=https",
            "-fsSL",
            "--max-time",
            "60",
            "--connect-timeout",
            "8",
            "--max-filesize",
            &limit.to_string(),
            url,
        ])
        .stdout(Stdio::piped())
        .spawn()?;
    let mut data = vec![];
    child
        .stdout
        .take()
        .unwrap()
        .take(limit + 1)
        .read_to_end(&mut data)?;
    if !child.wait()?.success() || data.len() as u64 > limit {
        return Err("download failed".into());
    }
    Ok(data)
}
pub fn check() -> Result<Option<(PathBuf, String)>> {
    let release: Value = serde_json::from_slice(&get(
        "https://api.github.com/repos/Roskud/steamdeck-display/releases/latest",
        2_000_000,
    )?)?;
    let tag = release["tag_name"]
        .as_str()
        .and_then(|v| v.strip_prefix('v'))
        .ok_or("missing tag")?;
    if release["draft"] != false
        || release["prerelease"] != false
        || version(tag)? <= version(VERSION)?
    {
        return Ok(None);
    }
    let asset = release["assets"]
        .as_array()
        .and_then(|v| v.iter().find(|f| f["name"] == ASSET))
        .ok_or("no setup")?;
    let size = asset["size"]
        .as_u64()
        .filter(|v| (1..=134217728).contains(v))
        .ok_or("size")?;
    let digest = asset["digest"]
        .as_str()
        .and_then(|v| v.strip_prefix("sha256:"))
        .ok_or("no digest")?;
    let bytes = get(
        &format!("https://github.com/Roskud/steamdeck-display/releases/download/v{tag}/{ASSET}"),
        size,
    )?;
    if bytes.len() as u64 != size || format!("{:x}", Sha256::digest(&bytes)) != digest {
        return Err("invalid checksum".into());
    }
    let dir = config().join("updates");
    fs::create_dir_all(&dir)?;
    let path = dir.join(ASSET);
    fs::write(&path, bytes)?;
    Ok(Some((path, digest.into())))
}
pub fn install(path: PathBuf, digest: String) -> Result<()> {
    if format!("{:x}", Sha256::digest(fs::read(&path)?)) != digest {
        return Err("changed installer".into());
    }
    let file = win::wide(path.to_str().ok_or("invalid path")?);
    let params = win::wide("/SILENT /NORESTART /MERGETASKS=\"!virtualdisplay\"");
    let run = win::wide("open");
    let result = unsafe {
        windows_sys::Win32::UI::Shell::ShellExecuteW(
            std::ptr::null_mut(),
            run.as_ptr(),
            file.as_ptr(),
            params.as_ptr(),
            std::ptr::null(),
            1,
        )
    };
    if result as isize <= 32 {
        return Err("update cancelled".into());
    }
    Ok(())
}
