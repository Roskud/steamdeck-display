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
fn check_inf_version(bytes: &[u8]) -> Result<()> {
    let bom = bytes
        .strip_prefix(&[0xff, 0xfe])
        .ok_or("INF must be UTF-16LE")?;
    if bytes.len() % 2 != 0 {
        return Err("Truncated UTF-16LE INF".into());
    }
    let utf16: Vec<u16> = bom
        .chunks_exact(2)
        .map(|c| u16::from_le_bytes([c[0], c[1]]))
        .collect();
    let inf = String::from_utf16(&utf16)?;
    let expected = "DriverVer=12/03/2026,26.12.3.103";
    let versions: Vec<_> = inf
        .lines()
        .map(|line| line.split(';').next().unwrap_or_default())
        .map(|line| line.split_whitespace().collect::<String>())
        .filter(|line| line.to_ascii_lowercase().starts_with("driverver="))
        .collect();
    if versions.len() != 1 || versions[0] != expected {
        return Err("Unexpected or ambiguous MttVDD DriverVer".into());
    }
    Ok(())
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

#[cfg(any(test, windows))]
fn consent_matches(title: &str, controls: &[(String, String)]) -> bool {
    (title == "Windows Security" || title == "Безопасность Windows")
        && controls
            .iter()
            .any(|(_, text)| text.contains("SignPath Foundation"))
}

#[cfg(windows)]
fn consent_trace(message: &str) {
    if std::env::var_os("GITHUB_ACTIONS").is_some() {
        println!("::notice title=VDD consent::{message}");
    } else {
        eprintln!("VDD consent: {message}");
    }
}

#[cfg(any(test, windows))]
fn install_button(class: &str, text: &str) -> bool {
    if class != "Button" {
        return false;
    }
    matches!(
        text.trim().replace('&', "").as_str(),
        "Install" | "Установить"
    )
}

#[cfg(windows)]
struct OneTimeConsent {
    stop: std::sync::Arc<std::sync::atomic::AtomicBool>,
    approved: std::sync::Arc<std::sync::atomic::AtomicBool>,
    worker: Option<std::thread::JoinHandle<()>>,
}

#[cfg(windows)]
impl OneTimeConsent {
    fn start() -> Self {
        use std::sync::{
            Arc,
            atomic::{AtomicBool, Ordering},
        };
        use std::time::{Duration, Instant};
        use windows::Win32::{
            Foundation::HWND as UiaHWND,
            System::Com::{
                CLSCTX_INPROC_SERVER, COINIT_APARTMENTTHREADED, CoCreateInstance, CoInitializeEx,
                CoUninitialize,
            },
            UI::Accessibility::{
                CUIAutomation, IUIAutomation, IUIAutomationInvokePattern, TreeScope_Descendants,
                UIA_ButtonControlTypeId, UIA_InvokePatternId,
            },
        };
        use windows_sys::Win32::{
            Foundation::{HWND, LPARAM},
            UI::WindowsAndMessaging::{EnumWindows, IsWindowVisible},
        };

        unsafe extern "system" fn top(window: HWND, data: LPARAM) -> i32 {
            unsafe {
                let windows = &mut *(data as *mut Vec<HWND>);
                if IsWindowVisible(window) != 0 {
                    windows.push(window);
                }
            }
            1
        }

        let stop = Arc::new(AtomicBool::new(false));
        let approved = Arc::new(AtomicBool::new(false));
        let worker = {
            let stop = stop.clone();
            let approved = approved.clone();
            std::thread::spawn(move || {
                unsafe {
                    if CoInitializeEx(None, COINIT_APARTMENTTHREADED).is_err() {
                        consent_trace("COM initialization failed");
                        return;
                    }
                }
                struct ComGuard;
                impl Drop for ComGuard {
                    fn drop(&mut self) {
                        unsafe { CoUninitialize() };
                    }
                }
                let _com = ComGuard;
                let automation: IUIAutomation =
                    match unsafe { CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER) } {
                        Ok(value) => value,
                        Err(_) => {
                            consent_trace("UI Automation initialization failed");
                            return;
                        }
                    };
                let condition = match unsafe { automation.CreateTrueCondition() } {
                    Ok(value) => value,
                    Err(_) => return,
                };
                let deadline = Instant::now() + Duration::from_secs(120);
                let mut title_seen = false;
                let mut publisher_seen = false;
                let mut button_seen = false;
                while !stop.load(Ordering::Acquire) && Instant::now() < deadline {
                    let mut windows = Vec::new();
                    unsafe { EnumWindows(Some(top), &mut windows as *mut _ as LPARAM) };
                    for window in windows {
                        let Ok(root) = (unsafe { automation.ElementFromHandle(UiaHWND(window)) })
                        else {
                            continue;
                        };
                        let Ok(title) = (unsafe { root.CurrentName() }) else {
                            continue;
                        };
                        let title = title.to_string();
                        if !matches!(title.as_str(), "Windows Security" | "Безопасность Windows")
                        {
                            continue;
                        }
                        if !title_seen {
                            title_seen = true;
                            consent_trace("security window found through UI Automation");
                        }
                        let Ok(elements) =
                            (unsafe { root.FindAll(TreeScope_Descendants, &condition) })
                        else {
                            continue;
                        };
                        let Ok(length) = (unsafe { elements.Length() }) else {
                            continue;
                        };
                        let mut descriptions = Vec::new();
                        let mut buttons = Vec::new();
                        for index in 0..length {
                            let Ok(element) = (unsafe { elements.GetElement(index) }) else {
                                continue;
                            };
                            let Ok(name) = (unsafe { element.CurrentName() }) else {
                                continue;
                            };
                            let name = name.to_string();
                            descriptions.push((String::new(), name.clone()));
                            if unsafe { element.CurrentControlType() }
                                == Ok(UIA_ButtonControlTypeId)
                                && install_button("Button", &name)
                            {
                                buttons.push(element);
                            }
                        }
                        if !consent_matches(&title, &descriptions) {
                            continue;
                        }
                        if !publisher_seen {
                            publisher_seen = true;
                            consent_trace("SignPath Foundation matched");
                        }
                        if let Some(button) = buttons.first() {
                            if !button_seen {
                                button_seen = true;
                                consent_trace("Install button found");
                            }
                            // Invoke only the exact publisher's Install button. Never touch
                            // Always trust or the different unsigned-driver dialog.
                            let invoke = unsafe {
                                button.GetCurrentPatternAs::<IUIAutomationInvokePattern>(
                                    UIA_InvokePatternId,
                                )
                            };
                            if invoke.is_ok_and(|pattern| unsafe { pattern.Invoke() }.is_ok()) {
                                consent_trace("UIA Invoke completed");
                                approved.store(true, Ordering::Release);
                                return;
                            }
                        }
                    }
                    std::thread::sleep(Duration::from_millis(250));
                }
                if !stop.load(Ordering::Acquire) && !approved.load(Ordering::Acquire) {
                    consent_trace("watch expired without approval");
                }
            })
        };
        Self {
            stop,
            approved,
            worker: Some(worker),
        }
    }
}

#[cfg(windows)]
impl Drop for OneTimeConsent {
    fn drop(&mut self) {
        self.stop.store(true, std::sync::atomic::Ordering::Release);
        if let Some(worker) = self.worker.take() {
            let _ = worker.join();
        }
    }
}

#[cfg(windows)]
fn install_driver(inf: &Path) -> Result<bool> {
    use std::{
        io,
        mem::size_of,
        ptr::{null, null_mut},
    };
    use windows_sys::Win32::{
        Devices::DeviceAndDriverInstallation::{
            DICD_GENERATE_ID, DIF_REGISTERDEVICE, HDEVINFO, SP_DEVINFO_DATA, SPDRP_HARDWAREID,
            SetupDiCallClassInstaller, SetupDiCreateDeviceInfoList, SetupDiCreateDeviceInfoW,
            SetupDiDestroyDeviceInfoList, SetupDiGetINFClassW, SetupDiSetDeviceRegistryPropertyW,
            UpdateDriverForPlugAndPlayDevicesW,
        },
        Foundation::INVALID_HANDLE_VALUE,
    };

    fn wide(value: impl AsRef<std::ffi::OsStr>) -> Vec<u16> {
        use std::os::windows::ffi::OsStrExt;
        value.as_ref().encode_wide().chain([0]).collect()
    }
    fn error(stage: &str) -> Box<dyn std::error::Error> {
        let error = io::Error::last_os_error();
        let code = error.raw_os_error().unwrap_or_default();
        if code as u32 == 0xe0000242 {
            return format!(
                "{stage}: publisher approval was not granted (0x{code:08x}); restore the VM snapshot"
            )
            .into();
        }
        format!("{stage}: {error} (0x{:08x})", code as u32).into()
    }
    struct DeviceSet(HDEVINFO);
    impl Drop for DeviceSet {
        fn drop(&mut self) {
            unsafe { SetupDiDestroyDeviceInfoList(self.0) };
        }
    }

    // This is the documented root-enumerated devcon sequence, without FORCE.
    // The watcher below can approve only the already verified SignPath prompt once.
    // It does not alter publisher trust, driver-signature policy, or Secure Boot.
    let inf = wide(inf.as_os_str());
    let mut class = [0u16; 256];
    let mut guid = unsafe { std::mem::zeroed() };
    if unsafe { SetupDiGetINFClassW(inf.as_ptr(), &mut guid, class.as_mut_ptr(), 256, null_mut()) }
        == 0
    {
        return Err(error("SetupDiGetINFClassW"));
    }
    let raw = unsafe { SetupDiCreateDeviceInfoList(&guid, null_mut()) };
    if raw == INVALID_HANDLE_VALUE as isize {
        return Err(error("SetupDiCreateDeviceInfoList"));
    }
    let set = DeviceSet(raw);
    let mut device: SP_DEVINFO_DATA = unsafe { std::mem::zeroed() };
    device.cbSize = size_of::<SP_DEVINFO_DATA>() as u32;
    if unsafe {
        SetupDiCreateDeviceInfoW(
            set.0,
            class.as_ptr(),
            &guid,
            null(),
            null_mut(),
            DICD_GENERATE_ID,
            &mut device,
        )
    } == 0
    {
        return Err(error("SetupDiCreateDeviceInfoW"));
    }
    let hardware_id: Vec<u16> = r"Root\MttVDD".encode_utf16().chain([0, 0]).collect();
    if unsafe {
        SetupDiSetDeviceRegistryPropertyW(
            set.0,
            &mut device,
            SPDRP_HARDWAREID,
            hardware_id.as_ptr().cast(),
            (hardware_id.len() * size_of::<u16>()) as u32,
        )
    } == 0
    {
        return Err(error("SetupDiSetDeviceRegistryPropertyW"));
    }
    if unsafe { SetupDiCallClassInstaller(DIF_REGISTERDEVICE, set.0, &device) } == 0 {
        return Err(error("SetupDiCallClassInstaller(DIF_REGISTERDEVICE)"));
    }
    let consent = OneTimeConsent::start();
    let mut reboot = 0;
    let installed = unsafe {
        UpdateDriverForPlugAndPlayDevicesW(
            null_mut(),
            hardware_id.as_ptr(),
            inf.as_ptr(),
            0,
            &mut reboot,
        )
    };
    let approved = consent.approved.load(std::sync::atomic::Ordering::Acquire);
    drop(consent);
    if installed == 0 {
        return Err(error("UpdateDriverForPlugAndPlayDevicesW"));
    }
    if approved {
        eprintln!("Approved SignPath Foundation once; persistent trust was not changed.");
    }
    Ok(reboot != 0)
}

#[cfg(windows)]
fn main() -> Result<()> {
    use std::io::Write;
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
    let inf = checked(
        &package.join("MttVDD.inf"),
        "2cb2bbf71a3174bc37e5e12be245eb8b767b6b3aac0ab2b36da55ccc61f943b9",
    )?;
    check_inf_version(&inf)?;
    let mut files = Vec::new();
    for (name, hash) in [
        (
            "MttVDD.cat",
            "ee3501e3120210e16cf198b57cac55b23f4ad41a58f597199d99c47d6a5f5ac8",
        ),
        (
            "MttVDD.dll",
            "b0e39e6ea01171f1dca7b047d09100400f40883ce6a4fe1b37eb80ac095d7828",
        ),
    ] {
        files.push((name, checked(&package.join(name), hash)?));
    }
    files.push(("MttVDD.inf", inf));
    let dir = Path::new(r"C:\VirtualDisplayDriver");
    fs::create_dir(dir)?;
    eprintln!("Provisioning lab VM. Restore its snapshot after testing or any failure.");
    files.push(("vdd_settings.xml", xml.into_bytes()));
    for (name, bytes) in files {
        fs::File::create_new(dir.join(name))?.write_all(&bytes)?;
    }
    if install_driver(&dir.join("MttVDD.inf"))? {
        return Err("Restart the VM before verification".into());
    }
    println!("Installer finished. Verify the adapter and SDR mode before testing.");
    Ok(())
}

#[cfg(not(windows))]
fn main() {
    eprintln!("Windows x64 disposable VM required");
    std::process::exit(1);
}

#[cfg(test)]
fn utf16le(text: &str) -> Vec<u8> {
    [0xff, 0xfe]
        .into_iter()
        .chain(text.encode_utf16().flat_map(u16::to_le_bytes))
        .collect()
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

#[test]
fn accepts_only_the_selected_inf_version() {
    let selected = utf16le("[Version]\r\nDriverVer = 12/03/2026,26.12.3.103\r\n");
    assert!(check_inf_version(&selected).is_ok());
    assert!(check_inf_version(&utf16le("DriverVer=12/03/2026,26.12.2.100")).is_err());
    assert!(
        check_inf_version(&utf16le(
            "DriverVer=12/03/2026,26.12.3.103\nDriverVer=12/03/2026,26.12.3.103"
        ))
        .is_err()
    );
    assert!(check_inf_version(b"[Version]").is_err());
}

#[test]
fn consent_is_limited_to_the_selected_signed_publisher() {
    let signed = vec![("Static".into(), "Publisher: SignPath Foundation".into())];
    assert!(consent_matches("Windows Security", &signed));
    assert!(consent_matches("Безопасность Windows", &signed));
    let linked = vec![("SysLink".into(), "Publisher: SignPath Foundation".into())];
    assert!(consent_matches("Windows Security", &linked));
    assert!(!consent_matches(
        "Windows can't verify the publisher",
        &signed
    ));
    assert!(!consent_matches("Windows Security", &[]));
    let unknown = vec![("Static".into(), "Publisher: Unknown".into())];
    assert!(!consent_matches("Windows Security", &unknown));
    assert!(install_button("Button", "&Install"));
    assert!(install_button("Button", "I&nstall"));
    assert!(install_button("Button", "Установить"));
    assert!(!install_button("Button", "Always trust software"));
    assert!(!install_button("Button", "Don't Install"));
    assert!(!install_button("Static", "Install"));
}
