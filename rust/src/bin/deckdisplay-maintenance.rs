#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn release_is_newer_stable_and_has_digest() {
        let mut r = json!({"tag_name":"v3.10.0","draft": false,"prerelease":false,
          "assets":[{"name":"DeckDisplay-SteamDeck.tar.gz","size":9,"digest": format!("sha256:{}", "a".repeat(64))}]});
        assert!(select(&r, "3.9.9").unwrap().is_some());
        assert!(select(&r, "3.10.0").unwrap().is_none());
        r["assets"][0]["digest"] = json!("sha256:wrong");
        assert!(select(&r, "3.9.9").is_err());
        r["prerelease"] = json!(true);
        assert!(select(&r, "3.9.9").is_err());
    }
    fn package(entries: &[(&str, &[u8])]) -> Vec<u8> {
        let encoder = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::fast());
        let mut builder = tar::Builder::new(encoder);
        for (name, bytes) in entries {
            let mut h = tar::Header::new_gnu();
            h.set_mode(0o644);
            h.set_size(bytes.len() as u64);
            builder
                .append_data(&mut h, format!("DeckDisplay-SteamDeck/{name}"), *bytes)
                .unwrap();
        }
        builder.into_inner().unwrap().finish().unwrap()
    }

    fn members() -> Vec<(&'static str, &'static [u8])> {
        NAMES
            .into_iter()
            .map(|name| (name, &b"3.1.0\n"[..]))
            .collect()
    }

    #[test]
    fn exact_size_and_digest_are_both_required() {
        let bytes = b"release-package";
        let digest = format!("{:x}", Sha256::digest(bytes));
        let release = Release {
            version: "3.1.0",
            size: bytes.len() as u64,
            checksum: &digest,
        };
        assert_eq!(release.version, "3.1.0");
        assert!(checked_archive(bytes, &release).is_ok());
        assert!(checked_archive(b"releAse-package", &release).is_err());
        assert!(checked_archive(b"short", &release).is_err());
    }

    #[test]
    fn install_only_stages_the_desktop_client_members() {
        let mut entries = members();
        entries.extend([
            ("usb-gadget.sh", b"no".as_slice()),
            ("install.sh", b"no".as_slice()),
        ]);
        let stage = tempfile::tempdir().unwrap();
        extract(&package(&entries), stage.path(), "3.1.0").unwrap();
        assert_eq!(stage.path().read_dir().unwrap().count(), NAMES.len());
        let root = tempfile::tempdir().unwrap();
        let usb = root.path().join("usb-gadget.sh");
        fs::write(&usb, "untouched").unwrap();
        replace(root.path(), stage.path()).unwrap();
        assert_eq!(read_version(&root.path().join("VERSION")).unwrap(), "3.1.0");
        assert_eq!(fs::read_to_string(usb).unwrap(), "untouched");
        assert!(!root.path().join("install.sh").exists());
    }

    #[test]
    fn reject_missing_duplicate_and_wrong_version() {
        let stage = tempfile::tempdir().unwrap();
        assert!(extract(&package(&members()[1..]), stage.path(), "3.1.0").is_err());
        let stage = tempfile::tempdir().unwrap();
        let mut entries = members();
        entries.push(entries[0]);
        assert!(extract(&package(&entries), stage.path(), "3.1.0").is_err());
        let stage = tempfile::tempdir().unwrap();
        assert!(extract(&package(&members()), stage.path(), "3.2.0").is_err());
    }

    #[test]
    fn failure_after_partial_rename_reinstates_previous_desktop_set() {
        let root = tempfile::tempdir().unwrap();
        let stage = tempfile::tempdir().unwrap();
        for name in NAMES {
            fs::write(root.path().join(name), "old").unwrap();
        }
        // The first rename succeeds; the second reports ENOENT.
        fs::write(stage.path().join(NAMES[0]), "new").unwrap();
        assert!(replace(root.path(), stage.path()).is_err());
        for name in NAMES {
            assert_eq!(fs::read_to_string(root.path().join(name)).unwrap(), "old");
        }
    }

    #[test]
    fn reject_corrupt_gzip_trailer_even_with_complete_members() {
        let stage = tempfile::tempdir().unwrap();
        let mut archive = package(&members());
        let index = archive.len() - 8;
        archive[index] ^= 0xff;
        assert!(extract(&archive, stage.path(), "3.1.0").is_err());
    }
}

use flate2::read::MultiGzDecoder;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read};
use std::path::Path;

type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;
const ASSET: &str = "DeckDisplay-SteamDeck.tar.gz";
const LIMIT: u64 = 128 * 1024 * 1024;
const NAMES: [&str; 5] = [
    "deckdisplay-maintenance",
    "icon.png",
    "deckdisplay.sh",
    "deckdisplay-client",
    "VERSION",
];

struct Release<'a> {
    version: &'a str,
    size: u64,
    checksum: &'a str,
}

fn version(text: &str) -> Result<[u32; 3]> {
    let parse = |s: &str| -> Result<u32> {
        if s.is_empty() || s.len() > 6 || !s.bytes().all(|c| c.is_ascii_digit()) {
            return Err("invalid version".into());
        }
        Ok(s.parse()?)
    };
    let parts: Vec<_> = text.split('.').collect();
    if let [a, b, c] = parts.as_slice() {
        Ok([parse(a)?, parse(b)?, parse(c)?])
    } else {
        Err("invalid version".into())
    }
}

fn select<'a>(release: &'a Value, current: &str) -> Result<Option<Release<'a>>> {
    if release["draft"] != false || release["prerelease"] != false {
        return Err("not a stable release".into());
    }
    let tag = release["tag_name"]
        .as_str()
        .and_then(|v| v.strip_prefix('v'))
        .ok_or("missing release tag")?;
    if version(tag)? <= version(current)? {
        return Ok(None);
    }
    let mut assets = release["assets"]
        .as_array()
        .ok_or("missing release assets")?
        .iter()
        .filter(|a| a["name"] == ASSET);
    let asset = assets.next().ok_or("missing DeckDisplay package")?;
    if assets.next().is_some() {
        return Err("duplicate release packages".into());
    }
    let size = asset["size"]
        .as_u64()
        .filter(|n| (1..=LIMIT).contains(n))
        .ok_or("invalid package size")?;
    let checksum = asset["digest"]
        .as_str()
        .and_then(|s| s.strip_prefix("sha256:"))
        .filter(|s| {
            s.len() == 64
                && s.bytes()
                    .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
        })
        .ok_or("invalid package digest")?;
    Ok(Some(Release {
        version: tag,
        size,
        checksum,
    }))
}

fn checked_archive(bytes: &[u8], release: &Release) -> Result<()> {
    if bytes.len() as u64 != release.size
        || format!("{:x}", Sha256::digest(bytes)) != release.checksum
    {
        return Err("release package checksum or size mismatch".into());
    }
    Ok(())
}

fn read_version(path: &Path) -> Result<String> {
    let mut value = String::new();
    File::open(path)?.take(65).read_to_string(&mut value)?;
    if value.len() > 64 {
        return Err("oversized VERSION".into());
    }
    let value = value.trim().to_owned();
    version(&value)?;
    Ok(value)
}

fn extract(archive: &[u8], stage: &Path, expected_version: &str) -> Result<()> {
    let mut tar = tar::Archive::new(MultiGzDecoder::new(archive).take(LIMIT + 1));
    let mut names = [false; NAMES.len()];
    for entry in tar.entries()? {
        let mut entry = entry?;
        let path = entry.path()?;
        if path
            .components()
            .any(|c| !matches!(c, std::path::Component::Normal(_)))
        {
            return Err("unexpected archive path".into());
        }
        let Some((index, name)) = NAMES
            .iter()
            .enumerate()
            .find(|(_, name)| path == Path::new("DeckDisplay-SteamDeck").join(name))
        else {
            // Installer and USB files belong to manual setup only.
            continue;
        };
        let limit = match *name {
            "VERSION" => 64,
            "icon.png" => 8 * 1024 * 1024,
            "deckdisplay.sh" => 256 * 1024,
            _ => LIMIT,
        };
        let size = entry.size();
        if names[index] || !entry.header().entry_type().is_file() || !(1..=limit).contains(&size) {
            return Err("invalid or duplicate package member".into());
        }
        let mut file = OpenOptions::new()
            .create_new(true)
            .write(true)
            .open(stage.join(name))?;
        if io::copy(&mut entry, &mut file)? != size {
            return Err("truncated package member".into());
        }
        file.sync_all()?;
        names[index] = true;
    }
    // Tar stops at its first end marker; continue through gzip's checksum trailer.
    let mut tail = tar.into_inner();
    let mut buffer = [0; 8192];
    loop {
        let n = tail.read(&mut buffer)?;
        if n == 0 {
            break;
        }
        if buffer[..n].iter().any(|b| *b != 0) {
            return Err("unexpected data after end of tar archive".into());
        }
    }
    if tail.limit() == 0 {
        return Err("inflated package exceeds size limit".into());
    }
    if !names.iter().all(|v| *v) || read_version(&stage.join("VERSION"))? != expected_version {
        return Err("package is incomplete or VERSION does not match release".into());
    }
    Ok(())
}

/// Every installed member is replaced by a same-filesystem rename. Keep links to the old
/// set until VERSION is committed last, restoring it if a rename reports an error.
fn replace(root: &Path, stage: &Path) -> Result<()> {
    let backup = tempfile::Builder::new()
        .prefix(".ota-backup-")
        .tempdir_in(root)?;
    for name in NAMES {
        let target = root.join(name);
        match target.symlink_metadata() {
            Ok(meta) if meta.is_file() => fs::hard_link(target, backup.path().join(name))?,
            Ok(_) => return Err("existing installation member is not a regular file".into()),
            Err(e) if e.kind() == io::ErrorKind::NotFound => {}
            Err(e) => return Err(e.into()),
        }
    }
    for (index, name) in NAMES.iter().enumerate() {
        if let Err(e) = fs::rename(stage.join(name), root.join(name)) {
            let mut rollback_error = None;
            for restored in NAMES[..index].iter().rev() {
                let old = backup.path().join(restored);
                let target = root.join(restored);
                let result = if old.exists() {
                    fs::rename(old, target)
                } else {
                    fs::remove_file(target)
                };
                if let Err(err) = result {
                    rollback_error = Some(err);
                }
            }
            if let Some(err) = rollback_error {
                return Err(format!(
                    "update failed: {e}; rollback failed: {err}; backup retained at {}",
                    backup.keep().display()
                )
                .into());
            }
            return Err(e.into());
        }
    }
    Ok(())
}

#[cfg(target_os = "linux")]
mod linux {
    use super::*;
    use std::fs::Permissions;
    use std::io::Write;
    use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
    use std::process::{Command, Stdio};
    use std::time::{Duration, Instant, SystemTime};

    const REPO: &str = "Roskud/steamdeck-display";

    fn get(url: &str, limit: u64) -> Result<Vec<u8>> {
        let mut curl = Command::new("/usr/bin/curl")
            .args([
                "-q",
                "--proto",
                "=https",
                "--proto-redir",
                "=https",
                "-fsSL",
                "--max-redirs",
                "5",
                "--connect-timeout",
                "8",
                "--max-time",
                "75",
                "--max-filesize",
                &limit.to_string(),
                "--user-agent",
                "DeckDisplay-Updater",
                url,
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .spawn()?;
        let mut bytes = Vec::new();
        let read = curl
            .stdout
            .take()
            .ok_or("missing curl stdout")?
            .take(limit + 1)
            .read_to_end(&mut bytes);
        if read.is_err() || bytes.len() as u64 > limit {
            let _ = curl.kill();
        }
        let status = curl.wait()?;
        read?;
        if !status.success() || bytes.len() as u64 > limit {
            return Err("release download failed".into());
        }
        Ok(bytes)
    }

    fn validate_binary(stage: &Path, expected_version: &str) -> Result<()> {
        for name in [
            "deckdisplay-maintenance",
            "deckdisplay.sh",
            "deckdisplay-client",
        ] {
            fs::set_permissions(stage.join(name), Permissions::from_mode(0o755))?;
        }
        for name in ["deckdisplay-client", "deckdisplay-maintenance"] {
            let stdout = tempfile::tempfile_in(stage)?;
            let mut output = stdout.try_clone()?;
            let mut child = Command::new(stage.join(name))
                .arg("--version")
                .stdin(Stdio::null())
                .stdout(stdout)
                .spawn()?;
            let timeout = Instant::now() + Duration::from_secs(8);
            let status = loop {
                match child.try_wait() {
                    Ok(Some(status)) => break status,
                    Ok(None) if Instant::now() < timeout => {
                        std::thread::sleep(Duration::from_millis(25))
                    }
                    error => {
                        let _ = child.kill();
                        let _ = child.wait();
                        return Err(format!(
                            "{name} did not complete its version check: {error:?}"
                        )
                        .into());
                    }
                }
            };
            use std::io::{Seek, SeekFrom};
            output.seek(SeekFrom::Start(0))?;
            let mut text = String::new();
            output.take(65).read_to_string(&mut text)?;
            if !status.success() || text.trim() != expected_version {
                return Err(format!("{name} reports the wrong version").into());
            }
        }
        Ok(())
    }

    #[cfg(test)]
    #[test]
    fn self_check_executes_staged_clients_and_rejects_mismatched_binary() {
        let stage = tempfile::tempdir().unwrap();
        for name in [
            "deckdisplay-maintenance",
            "deckdisplay.sh",
            "deckdisplay-client",
        ] {
            fs::write(
                stage.path().join(name),
                "#!/bin/sh\n[ \"$1\" = --version ] || exit 3\nprintf '3.1.0\\n'\n",
            )
            .unwrap();
        }
        assert!(validate_binary(stage.path(), "3.1.0").is_ok());
        fs::write(
            stage.path().join("deckdisplay-client"),
            "#!/bin/sh\nprintf '2.5.4\\n'\n",
        )
        .unwrap();
        assert!(validate_binary(stage.path(), "3.1.0").is_err());
    }
    pub fn run() -> Result<()> {
        // This path is strictly a desktop-user update; manual installation owns USB.
        if unsafe { libc::geteuid() } == 0 {
            return Ok(());
        }
        let exe = std::env::current_exe()?.canonicalize()?;
        let root = exe.parent().ok_or("no installed application directory")?;
        if root.join("no-auto-update").exists() {
            return Ok(());
        }
        let lock = OpenOptions::new()
            .create(true)
            .append(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(root.join(".update-lock"))?;
        match lock.try_lock() {
            Ok(()) => {}
            Err(std::fs::TryLockError::WouldBlock) => return Ok(()),
            Err(err) => return Err(err.into()),
        }
        let stamp = root.join(".last-check");
        if stamp
            .metadata()
            .ok()
            .and_then(|m| m.modified().ok())
            .and_then(|modified| SystemTime::now().duration_since(modified).ok())
            .is_some_and(|age| age < Duration::from_secs(86400))
        {
            return Ok(());
        }
        let current = read_version(&root.join("VERSION"))?;
        let url = format!("https://api.github.com/repos/{REPO}/releases/latest");
        let metadata: Value = serde_json::from_slice(&get(&url, 1024 * 1024)?)?;
        if let Some(release) = select(&metadata, &current)? {
            let url = format!(
                "https://github.com/{REPO}/releases/download/v{}/{ASSET}",
                release.version
            );
            let package = get(&url, release.size)?;
            checked_archive(&package, &release)?;
            let stage = tempfile::Builder::new()
                .prefix(".ota-stage-")
                .tempdir_in(root)?;
            extract(&package, stage.path(), release.version)?;
            validate_binary(stage.path(), release.version)?;
            replace(root, stage.path())?;
        }
        let mut marker = OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(stamp)?;
        marker.write_all(b"checked\n")?;
        Ok(())
    }
}

#[cfg(target_os = "linux")]
fn main() {
    match std::env::args_os()
        .nth(1)
        .as_deref()
        .and_then(|a| a.to_str())
    {
        Some("--version") => println!("{}", env!("CARGO_PKG_VERSION")),
        None => {
            if let Err(err) = linux::run() {
                eprintln!("DeckDisplay update skipped: {err}");
            }
        }
        _ => {
            eprintln!("Usage: deckdisplay-maintenance [--version]");
            std::process::exit(2);
        }
    }
}

#[cfg(not(target_os = "linux"))]
fn main() {}
