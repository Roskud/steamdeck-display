use super::*;
use sha2::{Digest, Sha256};
const ASSET: &str = "DeckDisplay-Setup-x64.exe";
const RELEASES: &str = "https://github.com/Roskud/steamdeck-display/releases/latest";
const INSTALL_KEY: &str = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\{6B1F3C52-7B0A-4E0B-9D5C-DECCD15B1A20}_is1";

fn matches_install_directory(exe_dir: &std::path::Path, location: &str) -> bool {
    if location.trim().is_empty()
        || !exe_dir.join("unins000.exe").is_file()
        || !exe_dir.join("unins000.dat").is_file()
    {
        return false;
    }
    match (
        exe_dir.canonicalize(),
        std::path::Path::new(location).canonicalize(),
    ) {
        (Ok(exe_dir), Ok(location)) => exe_dir == location,
        _ => false,
    }
}

pub(super) fn installed() -> bool {
    use winreg::{RegKey, enums::*};
    if std::env::var_os("DECKDISPLAY_CONFIG_DIR").is_some() {
        return false;
    }
    let Ok(exe) = std::env::current_exe() else {
        return false;
    };
    let Some(exe_dir) = exe.parent() else {
        return false;
    };
    let lm = RegKey::predef(HKEY_LOCAL_MACHINE);
    [KEY_WOW64_32KEY, KEY_WOW64_64KEY].into_iter().any(|view| {
        lm.open_subkey_with_flags(INSTALL_KEY, KEY_READ | view)
            .and_then(|key| key.get_value::<String, _>("InstallLocation"))
            .is_ok_and(|location| matches_install_directory(exe_dir, &location))
    })
}

pub(super) fn open_releases() -> Result<()> {
    let run = win::wide("open");
    let url = win::wide(RELEASES);
    let status = unsafe {
        windows_sys::Win32::UI::Shell::ShellExecuteW(
            std::ptr::null_mut(),
            run.as_ptr(),
            url.as_ptr(),
            std::ptr::null(),
            std::ptr::null(),
            1,
        )
    };
    if status as isize <= 32 {
        return Err("could not open the DeckDisplay releases page".into());
    }
    Ok(())
}

pub(super) fn requested_update<T>(requested: bool, installed: bool, ready: Option<T>) -> Option<T> {
    if requested && installed { ready } else { None }
}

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
    if !installed() {
        return Ok(None);
    }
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
    if !installed() {
        return Err("portable DeckDisplay does not run the installer".into());
    }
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn closing_never_installs_without_explicit_consent() {
        assert_eq!(requested_update(false, true, Some("setup")), None);
        assert_eq!(requested_update(true, false, Some("setup")), None);
        assert_eq!(requested_update(true, true, None::<&str>), None);
        assert_eq!(requested_update(true, true, Some("setup")), Some("setup"));
    }

    #[test]
    fn only_a_registered_directory_with_the_uninstaller_pair_counts() {
        let temp = std::env::temp_dir().join(format!(
            "deckdisplay-install-check-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let install = temp.join("installed");
        let portable = temp.join("portable");
        fs::create_dir_all(&install).unwrap();
        fs::create_dir_all(&portable).unwrap();
        for dir in [&install, &portable] {
            fs::write(dir.join("unins000.exe"), "").unwrap();
        }
        let location = install.to_str().unwrap();
        assert!(!matches_install_directory(&install, location));
        fs::write(install.join("unins000.dat"), "").unwrap();
        fs::write(portable.join("unins000.dat"), "").unwrap();
        assert!(matches_install_directory(&install, location));
        assert!(!matches_install_directory(&portable, location));
        assert!(!matches_install_directory(&install, ""));
        for dir in [&install, &portable] {
            fs::remove_file(dir.join("unins000.exe")).unwrap();
            fs::remove_file(dir.join("unins000.dat")).unwrap();
            fs::remove_dir(dir).unwrap();
        }
        fs::remove_dir(temp).unwrap();
    }
}
