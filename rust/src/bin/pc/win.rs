use super::*;
use sha2::{Digest, Sha256};
use std::ptr::{null, null_mut};
use windows_sys::{
    Win32::{
        Devices::DeviceAndDriverInstallation::*, Foundation::*, Graphics::Gdi::*,
        Storage::FileSystem::*, System::IO::*,
    },
    core::GUID,
};
use winreg::{RegKey, enums::*};
#[derive(Clone, Debug, Default)]
pub struct Screen {
    pub id: usize,
    pub name: String,
    pub x: i32,
    pub y: i32,
    pub w: i32,
    pub h: i32,
    pub primary: bool,
    pub virtual_deck: bool,
}
pub fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain([0]).collect()
}
fn string(s: &[u16]) -> String {
    String::from_utf16_lossy(s.split(|v| *v == 0).next().unwrap())
}
pub fn screens() -> Vec<Screen> {
    unsafe extern "system" fn visit(m: HMONITOR, _: HDC, _: *mut RECT, ptr: isize) -> i32 {
        unsafe {
            let mut info = MONITORINFOEXW::default();
            info.monitorInfo.cbSize = size_of::<MONITORINFOEXW>() as u32;
            if GetMonitorInfoW(m, &mut info.monitorInfo) != 0 {
                let r = info.monitorInfo.rcMonitor;
                let mut d = DISPLAY_DEVICEW::default();
                d.cb = size_of::<DISPLAY_DEVICEW>() as u32;
                let mut parsec = false;
                for index in 0..64 {
                    if EnumDisplayDevicesW(null(), index, &mut d, 0) == 0 {
                        break;
                    }
                    if string(&d.DeviceName) == string(&info.szDevice) {
                        parsec = string(&d.DeviceString).to_lowercase().contains("parsec");
                        break;
                    }
                }
                if EnumDisplayDevicesW(info.szDevice.as_ptr(), 0, &mut d, 0) != 0 {
                    parsec |= string(&d.DeviceString).to_lowercase().contains("parsec")
                }
                (*(ptr as *mut Vec<Screen>)).push(Screen {
                    id: m as usize,
                    name: string(&info.szDevice),
                    x: r.left,
                    y: r.top,
                    w: r.right - r.left,
                    h: r.bottom - r.top,
                    primary: info.monitorInfo.dwFlags & 1 != 0,
                    virtual_deck: parsec,
                });
            }
            1
        }
    }
    let mut v = vec![];
    unsafe {
        EnumDisplayMonitors(null_mut(), null(), Some(visit), &mut v as *mut _ as isize);
    }
    v
}
pub fn virtual_screen(before: &[Screen]) -> Result<Screen> {
    for _ in 0..80 {
        if let Some(d) = screens()
            .into_iter()
            .find(|d| d.virtual_deck && !d.primary && !before.iter().any(|b| b.name == d.name))
        {
            let name = wide(&d.name);
            unsafe {
                let mut m = DEVMODEW::default();
                m.dmSize = size_of::<DEVMODEW>() as u16;
                if EnumDisplaySettingsW(name.as_ptr(), ENUM_CURRENT_SETTINGS, &mut m) != 0 {
                    if (m.dmPelsWidth, m.dmPelsHeight, m.dmDisplayFrequency) == (1280, 800, 60) {
                        sleep_ms(350);
                        if let Some(new) = screens()
                            .into_iter()
                            .find(|s| s.name == d.name && s.w == 1280 && s.h == 800)
                        {
                            return Ok(new);
                        }
                    } else {
                        m.dmFields = DM_PELSWIDTH | DM_PELSHEIGHT | DM_DISPLAYFREQUENCY;
                        m.dmPelsWidth = 1280;
                        m.dmPelsHeight = 800;
                        m.dmDisplayFrequency = 60;
                        let result =
                            ChangeDisplaySettingsExW(name.as_ptr(), &m, null_mut(), 0, null());
                        if result != 0 {
                            log(&format!("mode change: {result}"))
                        }
                        sleep_ms(350);
                    }
                }
            }
        }
        sleep_ms(150);
    }
    Err("Parsec 1280x800 unavailable".into())
}
fn adapter() -> Result<HANDLE> {
    unsafe {
        let guid = GUID::from_u128(0x00b41627_04c4_429e_a26e_0265cf50c8fa);
        let set = SetupDiGetClassDevsW(
            &guid,
            null(),
            null_mut(),
            DIGCF_PRESENT | DIGCF_DEVICEINTERFACE,
        );
        if set as isize == -1 {
            return Err(io::Error::last_os_error().into());
        }
        let mut data = SP_DEVICE_INTERFACE_DATA::default();
        data.cbSize = size_of::<SP_DEVICE_INTERFACE_DATA>() as u32;
        let mut found = INVALID_HANDLE_VALUE;
        for i in 0..32 {
            if SetupDiEnumDeviceInterfaces(set, null(), &guid, i, &mut data) == 0 {
                break;
            }
            let mut buf = [0u32; 1024];
            buf[0] = size_of::<SP_DEVICE_INTERFACE_DETAIL_DATA_W>() as u32;
            if SetupDiGetDeviceInterfaceDetailW(
                set,
                &data,
                buf.as_mut_ptr().cast(),
                4096,
                null_mut(),
                null_mut(),
            ) == 0
            {
                continue;
            }
            found = CreateFileW(
                buf.as_ptr().add(1).cast(),
                GENERIC_READ | GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                null(),
                OPEN_EXISTING,
                FILE_ATTRIBUTE_NORMAL,
                null_mut(),
            );
            if found != INVALID_HANDLE_VALUE {
                break;
            }
        }
        SetupDiDestroyDeviceInfoList(set);
        if found == INVALID_HANDLE_VALUE {
            return Err("Parsec driver unavailable".into());
        }
        Ok(found)
    }
}
pub fn worker() -> Result<()> {
    let h = adapter()?;
    let ctl = |code: u32, index: u16| -> io::Result<u32> {
        let mut data = [0u8; 32];
        data[..2].copy_from_slice(&index.to_be_bytes());
        let mut out = 0u32;
        let mut len = 0;
        if unsafe {
            DeviceIoControl(
                h,
                code,
                data.as_ptr().cast(),
                32,
                (&mut out as *mut u32).cast(),
                4,
                &mut len,
                null_mut(),
            )
        } == 0
        {
            return Err(io::Error::last_os_error());
        }
        Ok(out)
    };
    let index = u16::try_from(ctl(0x22e004, 0)?)?;
    let mut b = [0];
    let mut stdin = io::stdin().lock();
    while ctl(0x22a00c, 0).is_ok() && stdin.read_exact(&mut b).is_ok() && b[0] == 1 {}
    let _ = ctl(0x22a008, index);
    let _ = ctl(0x22a00c, 0);
    unsafe {
        CloseHandle(h);
    }
    Ok(())
}
pub struct Display(pub Child, Arc<AtomicBool>);
impl Display {
    pub fn start() -> Result<Self> {
        let mut child = hidden(std::env::current_exe()?)
            .arg("--display-worker")
            .stdin(Stdio::piped())
            .spawn()?;
        let mut pipe = child.stdin.take().unwrap();
        let flag = Arc::new(AtomicBool::new(false));
        let stop = flag.clone();
        thread::spawn(move || {
            while !stop.load(Ordering::Acquire) && pipe.write_all(&[1]).is_ok() {
                sleep_ms(80)
            }
        });
        Ok(Self(child, flag))
    }
}
impl Drop for Display {
    fn drop(&mut self) {
        self.1.store(true, Ordering::Release);
        for _ in 0..30 {
            if let Ok(Some(_)) = self.0.try_wait() {
                return;
            }
            sleep_ms(50)
        }
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}
fn checked(name: &str, digest: &str, args: &[&str]) -> Result<()> {
    let exe = directory().join("drivers").join(name);
    if format!("{:X}", Sha256::digest(std::fs::read(&exe)?)) != digest {
        return Err("driver hash mismatch".into());
    }
    if !matches!(hidden(exe).args(args).status()?.code(), Some(0 | 3010)) {
        return Err("driver installer failed".into());
    }
    Ok(())
}
pub fn installed() -> bool {
    let lm = RegKey::predef(HKEY_LOCAL_MACHINE);
    [KEY_WOW64_32KEY, KEY_WOW64_64KEY].iter().any(|f| {
        lm.open_subkey_with_flags(
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\ParsecVDD",
            KEY_READ | f,
        )
        .is_ok()
    })
}
pub fn setup(install: bool) -> Result<&'static str> {
    let (key, _) = RegKey::predef(HKEY_LOCAL_MACHINE).create_subkey(r"SOFTWARE\DeckDisplay")?;
    let has = |s: &str| key.get_value::<u32, _>(s).unwrap_or_default() != 0;
    if has("VirtualDisplay") {
        checked(
            "vdd/nefconc.exe",
            "99ED0D588A1EB7C4306AC59AA5BC47F7458FB70D2870957829962203C7FB989D",
            &[
                "--remove-device-node",
                "--hardware-id",
                r"Root\MttVDD",
                "--class-guid",
                "4d36e968-e325-11ce-bfc1-08002be10318",
            ],
        )?;
        if has("VirtualDisplaySettings") {
            for ext in ["", ".deckdisplay-backup"] {
                let _ =
                    std::fs::remove_file(format!(r"C:\VirtualDisplayDriver\vdd_settings.xml{ext}"));
            }
        }
        for mark in key
            .get_value::<Vec<String>, _>("VirtualDisplayCertificates")
            .unwrap_or_default()
        {
            if mark.len() == 40 && mark.bytes().all(|c| c.is_ascii_hexdigit()) {
                hidden(r"C:\Windows\System32\certutil.exe")
                    .args(["-delstore", "TrustedPublisher", &mark])
                    .status()?;
            }
        }
        for k in [
            "VirtualDisplay",
            "VirtualDisplayCertificates",
            "VirtualDisplaySettings",
        ] {
            let _ = key.delete_value(k);
        }
    }
    let k = "ParsecVirtualDisplay";
    if install {
        if installed() {
            return Ok("present");
        }
        checked(
            "parsec-vdd-0.45.0.0.exe",
            "E23332448FDAF5AA017CB308DB5EF6855FAC526A7DED05D80C039404126D5362",
            &["/S"],
        )?;
        if !installed() {
            return Err("Parsec installation failed".into());
        }
        log("Verified pinned package signed by Parsec Cloud");
        key.set_value(k, &1u32)?;
        Ok("installed")
    } else {
        if !has(k) {
            return Ok("not_ours");
        }
        if installed() {
            let path = PathBuf::from(std::env::var_os("ProgramFiles").ok_or("ProgramFiles")?)
                .join(r"Parsec Virtual Display Driver\uninstall.exe");
            hidden(path).arg("/S").status()?;
            for _ in 0..100 {
                if !installed() {
                    break;
                }
                sleep_ms(200)
            }
            if installed() {
                return Err("Parsec uninstall failed".into());
            }
        }
        key.delete_value(k)?;
        Ok("removed")
    }
}
