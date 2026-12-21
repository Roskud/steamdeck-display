//! One-time provisioning in a clean disposable Windows VM. See docs/vdd-audit.md.
#[cfg(any(test, windows))]
use sha2::{Digest, Sha256};
#[cfg(any(test, windows))]
use std::{fs, path::Path};

#[cfg(any(test, windows))]
type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;

#[cfg(any(test, windows))]
fn checked(path: &Path, expected: &str) -> Result<Vec<u8>> {
    let bytes = fs::read(path)?;
    if format!("{:x}", Sha256::digest(&bytes)) != expected {
        return Err(format!("Unexpected SHA-256 for {}", path.display()).into());
    }
    Ok(bytes)
}

#[cfg(any(test, windows))]
fn add_mode(xml: &str) -> Result<String> {
    let marker = "<resolutions>";
    if xml.matches(marker).count() != 1 {
        return Err("Missing or ambiguous resolutions section".into());
    }
    Ok(xml.replacen(
        marker,
        concat!(
            "<resolutions>\r\n        <resolution>",
            "<width>1280</width><height>800</height>",
            "<refresh_rate>60</refresh_rate></resolution>"
        ),
        1,
    ))
}

#[cfg(windows)]
fn require_clean_vm() -> Result<()> {
    use winreg::{RegKey, enums::HKEY_LOCAL_MACHINE};
    let lm = RegKey::predef(HKEY_LOCAL_MACHINE);
    for path in [
        r"SOFTWARE\MikeTheTech\VirtualDisplayDriver",
        r"SYSTEM\CurrentControlSet\Services\MttVDD",
        r"SYSTEM\CurrentControlSet\Enum\ROOT\MttVDD",
    ] {
        match lm.open_subkey(path) {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => (),
            Err(e) => return Err(e.into()),
            Ok(_) => return Err(format!("Existing configuration or device at {path}").into()),
        }
    }
    // Root-enumerated nodes can live under ROOT\DISPLAY rather than ROOT\MttVDD.
    let root = lm.open_subkey(r"SYSTEM\CurrentControlSet\Enum\ROOT")?;
    for class in root.enum_keys() {
        let class = root.open_subkey(class?)?;
        for instance in class.enum_keys() {
            let device = class.open_subkey(instance?)?;
            let ids: Vec<String> = match device.get_value("HardwareID") {
                Ok(ids) => ids,
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => continue,
                Err(e) => return Err(e.into()),
            };
            if ids.iter().any(|id| {
                id.eq_ignore_ascii_case(r"Root\MttVDD") || id.eq_ignore_ascii_case("MttVDD")
            }) {
                return Err("Existing MttVDD node, including offline devices".into());
            }
        }
    }
    Ok(())
}

#[cfg(windows)]
fn main() -> Result<()> {
    use std::{io::Write, process::Command};
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    if args.len() != 2 || args[0] != "--install-in-disposable-vm" || !cfg!(target_arch = "x86_64") {
        return Err("Usage on x64: vdd_lab --install-in-disposable-vm <package-directory>".into());
    }
    require_clean_vm()?;
    let package = Path::new(&args[1]);
    let xml = checked(
        &package.join("vdd_settings.xml"),
        "f2d9d56cb62ab7f406b47b0c351aebe8b22486e7567953d591f69d439e03a535",
    )?;
    let xml = add_mode(std::str::from_utf8(&xml)?)?;
    let mut files = Vec::new();
    for (name, hash) in [
        (
            "nefconc.exe",
            "99ed0d588a1eb7c4306ac59aa5bc47f7458fb70d2870957829962203c7fb989d",
        ),
        (
            "MttVDD.cat",
            "ee3501e3120210e16cf198b57cac55b23f4ad41a58f597199d99c47d6a5f5ac8",
        ),
        (
            "MttVDD.dll",
            "b0e39e6ea01171f1dca7b047d09100400f40883ce6a4fe1b37eb80ac095d7828",
        ),
        (
            "MttVDD.inf",
            "2cb2bbf71a3174bc37e5e12be245eb8b767b6b3aac0ab2b36da55ccc61f943b9",
        ),
    ] {
        files.push((name, checked(&package.join(name), hash)?));
    }
    let dir = Path::new(r"C:\VirtualDisplayDriver");
    fs::create_dir(dir)?;
    eprintln!("Provisioning lab VM. Restore its snapshot after testing or any failure.");
    files.push(("vdd_settings.xml", xml.into_bytes()));
    for (name, bytes) in files {
        fs::File::create_new(dir.join(name))?.write_all(&bytes)?;
    }
    let mut child = Command::new(dir.join("nefconc.exe"))
        .current_dir(dir)
        .arg("install")
        .arg(dir.join("MttVDD.inf"))
        .arg(r"Root\MttVDD")
        .spawn()?;
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(90);
    let status = loop {
        if let Some(status) = child.try_wait()? {
            break status;
        }
        if std::time::Instant::now() >= deadline {
            // Detect an interactive security prompt without touching it. Do not
            // collect window titles, device instance paths, or raw SetupAPI logs.
            use windows_sys::Win32::UI::WindowsAndMessaging::FindWindowW;
            let title: Vec<u16> = "Windows Security".encode_utf16().chain([0]).collect();
            let prompt = unsafe { !FindWindowW(std::ptr::null(), title.as_ptr()).is_null() };
            eprintln!("Windows Security window detected: {prompt}");
            if let Ok(bytes) = fs::read(r"C:\Windows\INF\setupapi.dev.log") {
                let log = String::from_utf8_lossy(&bytes).to_ascii_lowercase();
                if let Some((_, tail)) = log.rsplit_once("mttvdd.inf") {
                    for marker in [
                        "untrusted publisher",
                        "not trusted",
                        "0x800b0109",
                        "0x800b0100",
                        "0xe0000247",
                        "0xe0000242",
                        "0xe000024b",
                        "0xe000022f",
                        "0x800b010c",
                        "authenticode",
                        "interactive",
                        "prompt",
                    ] {
                        if tail.contains(marker) {
                            eprintln!("SetupAPI marker: {marker}")
                        }
                    }
                }
            }
            let _ = child.kill();
            return Err(
                "VDD creation timed out. Discard VM. No changes to publisher trust are permitted."
                    .into(),
            );
        }
        std::thread::sleep(std::time::Duration::from_millis(250));
    };
    match status.code() {
        Some(0) => println!("Installer finished. Verify the adapter and SDR mode before testing."),
        Some(3010) => return Err("Restart the VM before verification".into()),
        _ => return Err(format!("Driver installation failed ({status})").into()),
    }
    Ok(())
}

#[cfg(not(windows))]
fn main() {
    eprintln!("Windows x64 disposable VM required");
    std::process::exit(1);
}

#[test]
fn inserts_one_mode_without_changing_other_settings() {
    let xml = "<count>1</count><resolutions><resolution/></resolutions>";
    let upgraded = add_mode(xml).unwrap();
    assert!(upgraded.starts_with("<count>1</count><resolutions>"));
    assert!(
        upgraded.contains("<width>1280</width><height>800</height><refresh_rate>60</refresh_rate>")
    );
    assert!(upgraded.ends_with("<resolution/></resolutions>"));
    assert!(add_mode("").is_err());
    assert!(add_mode(&xml.repeat(2)).is_err());
}

#[test]
fn rejects_unpinned_input() {
    assert!(
        checked(Path::new("Cargo.toml"), &"0".repeat(64))
            .unwrap_err()
            .to_string()
            .contains("SHA-256")
    );
}
