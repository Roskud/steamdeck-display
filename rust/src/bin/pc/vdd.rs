// MttVDD 26.12.3 has no per-output lifetime command. Lease a dedicated,
// explicitly selected, parked target. Never change the driver's global count.
use super::*;
use windows_sys::Win32::Devices::Display::*;
type PathInfo = DISPLAYCONFIG_PATH_INFO;
type Mode = DISPLAYCONFIG_MODE_INFO;
type Node = (i32, u32, u32);
fn node(a: LUID, id: u32) -> Node {
    (a.HighPart, a.LowPart, id)
}
fn source(p: &PathInfo) -> Node {
    node(p.sourceInfo.adapterId, p.sourceInfo.id)
}
fn target(p: &PathInfo) -> Node {
    node(p.targetInfo.adapterId, p.targetInfo.id)
}
fn active(p: &PathInfo) -> bool {
    p.flags & DISPLAYCONFIG_PATH_ACTIVE != 0
}
fn check(rc: i32, stage: &str) -> Result<()> {
    if rc != 0 {
        return Err(format!("VDD {stage}: {}", io::Error::from_raw_os_error(rc)).into());
    }
    Ok(())
}
fn pack_virtual_source_mode_index(idx: usize) -> Result<u32> {
    let mode_idx = u16::try_from(idx)
        .ok()
        .filter(|&v| v < u16::MAX)
        .ok_or("VDD: mode table index overflow")?;
    // With QDC/SDC_VIRTUAL_MODE_AWARE, wingdi.h packs cloneGroupId in the
    // low 16 bits (0xFFFF = DISPLAYCONFIG_PATH_CLONE_GROUP_INVALID) and
    // sourceModeInfoIdx in the high 16 bits.
    Ok((u32::from(mode_idx) << 16) | 0xFFFF)
}
fn source_mode_index(p: &PathInfo) -> usize {
    let raw = unsafe { p.sourceInfo.Anonymous.modeInfoIdx };
    // Always high 16 bits when queried with QDC_VIRTUAL_MODE_AWARE.
    (raw >> 16) as usize
}
fn topology() -> Result<(Vec<PathInfo>, Vec<Mode>)> {
    let flags = QDC_ALL_PATHS | QDC_VIRTUAL_MODE_AWARE;
    for _ in 0..4 {
        let (mut n, mut m) = (0, 0);
        check(
            unsafe { GetDisplayConfigBufferSizes(flags, &mut n, &mut m) } as i32,
            "discovery",
        )?;
        let mut paths = vec![PathInfo::default(); n as usize];
        let mut modes = vec![Mode::default(); m as usize];
        let rc = unsafe {
            QueryDisplayConfig(
                flags,
                &mut n,
                paths.as_mut_ptr(),
                &mut m,
                modes.as_mut_ptr(),
                null_mut(),
            )
        };
        if rc == ERROR_INSUFFICIENT_BUFFER {
            continue;
        }
        check(rc as i32, "discovery")?;
        paths.truncate(n as usize);
        modes.truncate(m as usize);
        return Ok((paths, modes));
    }
    Err("VDD discovery: unstable topology".into())
}
macro_rules! info {
    ($ty:ty,$kind:expr,$end:expr) => {{
        let mut v = <$ty>::default();
        v.header = DISPLAYCONFIG_DEVICE_INFO_HEADER {
            r#type: $kind,
            size: size_of::<$ty>() as u32,
            adapterId: $end.adapterId,
            id: $end.id,
        };
        check(
            unsafe { DisplayConfigGetDeviceInfo(&mut v.header) },
            "device identity",
        )?;
        v
    }};
}
fn identity(p: &PathInfo) -> Result<String> {
    let t = p.targetInfo;
    let a = info!(
        DISPLAYCONFIG_ADAPTER_NAME,
        DISPLAYCONFIG_DEVICE_INFO_GET_ADAPTER_NAME, t
    );
    let path = string(&a.adapterDevicePath).to_ascii_lowercase();
    let mut parts = path.strip_prefix(r"\\?\").ok_or("adapter path")?.split('#');
    let instance = parts.by_ref().take(3).collect::<Vec<_>>().join("\\");
    if !instance.starts_with("root\\") {
        return Err("not a root device".into());
    }
    let key = RegKey::predef(HKEY_LOCAL_MACHINE)
        .open_subkey(format!(r"SYSTEM\CurrentControlSet\Enum\{instance}"))?;
    let ids: Vec<String> = key.get_value("HardwareID")?;
    if !ids
        .iter()
        .any(|id| id.eq_ignore_ascii_case(r"Root\MttVDD") || id.eq_ignore_ascii_case("MttVDD"))
    {
        return Err("not MttVDD".into());
    }
    let driver: String = key.get_value("Driver")?;
    let class = RegKey::predef(HKEY_LOCAL_MACHINE)
        .open_subkey(format!(r"SYSTEM\CurrentControlSet\Control\Class\{driver}"))?;
    if class.get_value::<String, _>("DriverVersion")? != "26.12.3.103" {
        return Err("untested VDD version".into());
    }
    let name = info!(
        DISPLAYCONFIG_TARGET_DEVICE_NAME,
        DISPLAYCONFIG_DEVICE_INFO_GET_TARGET_NAME, t
    );
    let monitor = string(&name.monitorDevicePath);
    if monitor.is_empty() {
        return Err("missing monitor identity".into());
    }
    Ok(format!("{instance}|{}|{monitor}", name.connectorInstance))
}
pub(crate) fn list() -> Result<()> {
    for p in topology()?.0 {
        if let Ok(id) = identity(&p) {
            log_raw(&format!(
                "DECKDISPLAY_VDD_TARGET={id} active={}",
                active(&p)
            ))
        }
    }
    Ok(())
}
fn selected_with_identity(paths: &[PathInfo]) -> Result<(PathInfo, String)> {
    let requested = std::env::var("DECKDISPLAY_VDD_TARGET").ok();
    let ids: Vec<Option<String>> = paths
        .iter()
        .map(|p| {
            if p.targetInfo.targetAvailable != 0 {
                identity(p).ok()
            } else {
                None
            }
        })
        .collect();
    let refs: Vec<Option<&str>> = ids.iter().map(|s| s.as_deref()).collect();
    let idx = display_prefs::select_owned_target_index(&refs, requested.as_deref())?;
    let p = paths[idx];
    if source(&p).0 != target(&p).0 || source(&p).1 != target(&p).1 {
        return Err("VDD discovery: multiple or ambiguous MttVDD targets".into());
    }
    let id = ids[idx]
        .clone()
        .ok_or("VDD discovery: missing verified target identity")?;
    Ok((p, id))
}
fn selected(paths: &[PathInfo]) -> Result<PathInfo> {
    Ok(selected_with_identity(paths)?.0)
}
pub(super) fn installed() -> bool {
    topology().and_then(|(p, _)| selected(&p)).is_ok()
}
pub(super) fn any_device() -> Result<bool> {
    let lm = RegKey::predef(HKEY_LOCAL_MACHINE);
    let root = match lm.open_subkey(r"SYSTEM\CurrentControlSet\Enum\ROOT") {
        Ok(root) => root,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(false),
        Err(e) => return Err(e.into()),
    };
    for class in root.enum_keys() {
        let class = root.open_subkey(class?)?;
        for instance in class.enum_keys() {
            let device = class.open_subkey(instance?)?;
            let ids: Vec<String> = match device.get_value("HardwareID") {
                Ok(ids) => ids,
                Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
                Err(e) => return Err(e.into()),
            };
            if ids.iter().any(|id| {
                id.eq_ignore_ascii_case(r"Root\MttVDD") || id.eq_ignore_ascii_case("MttVDD")
            }) {
                return Ok(true);
            }
        }
    }
    Ok(false)
}
const DETACH_SETTLE_MS: u64 = 2000;

fn unix_ms() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

fn settle_delay_ms(last_detach_ms: u64, now_ms: u64, min_gap_ms: u64) -> u64 {
    if last_detach_ms == 0 || now_ms < last_detach_ms || now_ms - last_detach_ms >= min_gap_ms {
        0
    } else {
        min_gap_ms - (now_ms - last_detach_ms)
    }
}

fn note_virtual_detach_time() {
    if let Ok(key) = RegKey::predef(HKEY_CURRENT_USER)
        .create_subkey(r"SOFTWARE\DeckDisplay")
        .map(|(k, _)| k)
    {
        let _ = key.set_value("LastVddDetachUnixMs", &unix_ms());
    }
}

fn settle_after_virtual_detach() {
    let Ok(key) = RegKey::predef(HKEY_CURRENT_USER).open_subkey(r"SOFTWARE\DeckDisplay") else {
        return;
    };
    if let Ok(last) = key.get_value::<u64, _>("LastVddDetachUnixMs") {
        let delay = settle_delay_ms(last, unix_ms(), DETACH_SETTLE_MS);
        if delay > 0 {
            log(&format!(
                "VDD layout: waiting {delay} ms after recent virtual display detach before re-attaching"
            ));
            sleep_ms(delay as u32);
        }
    }
}

fn apply(paths: &[PathInfo], modes: &[Mode], stage: &str) -> Result<()> {
    if paths.is_empty() {
        return Err("VDD: refusing to remove last screen".into());
    }
    // SDC_APPLY already validates and applies atomically. Running a separate SDC_VALIDATE
    // pass first doubles kernel-mode topology work on the GPU and IddCx drivers.
    check(
        unsafe {
            SetDisplayConfig(
                paths.len() as _,
                paths.as_ptr(),
                modes.len() as _,
                modes.as_ptr(),
                SDC_USE_SUPPLIED_DISPLAY_CONFIG | SDC_VIRTUAL_MODE_AWARE | SDC_APPLY,
            )
        },
        stage,
    )?;
    Ok(())
}
fn source_gdi_name(p: &PathInfo) -> Result<String> {
    let name = info!(
        DISPLAYCONFIG_SOURCE_DEVICE_NAME,
        DISPLAYCONFIG_DEVICE_INFO_GET_SOURCE_NAME, p.sourceInfo
    );
    Ok(string(&name.viewGdiDeviceName))
}
fn screen_rect(s: &Screen) -> display_prefs::RectI32 {
    display_prefs::RectI32 {
        x: s.x,
        y: s.y,
        w: s.w,
        h: s.h,
    }
}
fn anchor_excluding(all: &[Screen], excluded_gdi: Option<&str>) -> Option<display_prefs::RectI32> {
    let candidates = all
        .iter()
        .filter(|s| excluded_gdi.is_none_or(|name| s.name != name));
    let mut first = None;
    for s in candidates {
        if s.primary {
            return Some(screen_rect(s));
        }
        if first.is_none() {
            first = Some(screen_rect(s));
        }
    }
    first
}
fn active_layout_from_ccd(
    p: &PathInfo,
    modes: &[Mode],
    verified_identity: Option<&str>,
) -> Result<Option<display_prefs::SavedVirtualLayout>> {
    if !active(p) {
        return Ok(None);
    }
    let idx = source_mode_index(p);
    let mode = modes
        .get(idx)
        .filter(|m| m.infoType == DISPLAYCONFIG_MODE_INFO_TYPE_SOURCE)
        .ok_or("VDD layout: missing source mode")?;
    let src = unsafe { mode.Anonymous.sourceMode };
    let rotation_deg = display_prefs::ccd_to_rotation_deg(p.targetInfo.rotation as u32)
        .ok_or("VDD layout: unsupported rotation")?;
    let virt = display_prefs::RectI32 {
        x: src.position.x,
        y: src.position.y,
        w: i32::try_from(src.width).map_err(|_| "VDD layout: invalid width")?,
        h: i32::try_from(src.height).map_err(|_| "VDD layout: invalid height")?,
    };
    let gdi_name = source_gdi_name(p).ok();
    let anchor = anchor_excluding(&screens(), gdi_name.as_deref());
    let target_identity = match verified_identity {
        Some(id) => id.to_string(),
        None => identity(p)?,
    };
    let owner_instance = display_prefs::recorded_owner_instance();
    let layout = display_prefs::SavedVirtualLayout::from_observed(
        target_identity,
        owner_instance,
        virt,
        rotation_deg,
        p.targetInfo.refreshRate.Numerator,
        p.targetInfo.refreshRate.Denominator,
        anchor,
    )?;
    Ok(Some(layout))
}
pub(super) fn current_active_layout() -> Result<Option<display_prefs::SavedVirtualLayout>> {
    let (paths, modes) = topology()?;
    let (p, id) = selected_with_identity(&paths)?;
    active_layout_from_ccd(&p, &modes, Some(&id))
}
struct Activation {
    owned: PathInfo,
    initial_default: Option<display_prefs::SavedVirtualLayout>,
    used_fallback: bool,
}
fn build_applied_path_and_mode(
    template: PathInfo,
    mode_idx: usize,
    plan: &display_prefs::RestorePlan,
) -> Result<(PathInfo, Mode)> {
    let mut p = template;
    p.flags = (p.flags & DISPLAYCONFIG_PATH_SUPPORT_VIRTUAL_MODE) | DISPLAYCONFIG_PATH_ACTIVE;
    p.sourceInfo.Anonymous.modeInfoIdx = pack_virtual_source_mode_index(mode_idx)?;
    let mode = Mode {
        infoType: DISPLAYCONFIG_MODE_INFO_TYPE_SOURCE,
        id: p.sourceInfo.id,
        adapterId: p.sourceInfo.adapterId,
        Anonymous: DISPLAYCONFIG_MODE_INFO_0 {
            sourceMode: DISPLAYCONFIG_SOURCE_MODE {
                width: plan.width,
                height: plan.height,
                pixelFormat: DISPLAYCONFIG_PIXELFORMAT_32BPP,
                position: POINTL {
                    x: plan.position.0,
                    y: plan.position.1,
                },
            },
        },
    };
    p.targetInfo.Anonymous.modeInfoIdx = u32::MAX;
    p.targetInfo.rotation = display_prefs::rotation_deg_to_ccd(plan.rotation_deg)? as _;
    p.targetInfo.scaling = DISPLAYCONFIG_SCALING_IDENTITY;
    p.targetInfo.refreshRate = DISPLAYCONFIG_RATIONAL {
        Numerator: plan.refresh_num,
        Denominator: plan.refresh_den,
    };
    p.targetInfo.scanLineOrdering = DISPLAYCONFIG_SCANLINE_ORDERING_PROGRESSIVE;
    Ok((p, mode))
}
fn apply_plan_to_topology(
    base_paths: &[PathInfo],
    base_modes: &[Mode],
    template: PathInfo,
    plan: &display_prefs::RestorePlan,
    stage: &str,
) -> Result<PathInfo> {
    let mut paths = base_paths.to_vec();
    let mut modes = base_modes.to_vec();
    let (p, mode) = build_applied_path_and_mode(template, modes.len(), plan)?;
    modes.push(mode);
    paths.push(p);
    apply(&paths, &modes, stage)?;
    Ok(p)
}
fn ccd_active_physical_rects(
    paths: &[PathInfo],
    modes: &[Mode],
    template: &PathInfo,
) -> Vec<display_prefs::RectI32> {
    paths
        .iter()
        .filter(|p| {
            active(p)
                && source(p) != source(template)
                && target(p) != target(template)
                // Exclude MttVDD paths by verified hardware identity, never by a mutable
                // GDI DISPLAYn string name that Windows can reuse for a physical monitor.
                && identity(p).is_err()
        })
        .filter_map(|p| {
            let mode = modes.get(source_mode_index(p))?;
            if mode.infoType != DISPLAYCONFIG_MODE_INFO_TYPE_SOURCE {
                return None;
            }
            let src = unsafe { mode.Anonymous.sourceMode };
            let w = i32::try_from(src.width).ok()?;
            let h = i32::try_from(src.height).ok()?;
            if w <= 0 || h <= 0 {
                return None;
            }
            Some(display_prefs::RectI32 {
                x: src.position.x,
                y: src.position.y,
                w,
                h,
            })
        })
        .collect()
}
fn activate() -> Result<Activation> {
    // Never re-attach the virtual monitor immediately on top of a recent detach (including
    // orphan parking by another process). Give CCD/dxgkrnl a short settle window.
    settle_after_virtual_detach();
    let (mut paths, modes) = topology()?;
    let (template, target_identity) = selected_with_identity(&paths)?;
    let recorded_owner = display_prefs::recorded_owner_instance();
    // Collect physical monitor rects from CCD source modes before touching topology.
    // GDI DISPLAYn names of inactive sources can collide with active physical displays.
    let physical_from_ccd = ccd_active_physical_rects(&paths, &modes, &template);
    let all_screens = screens();
    let physical_rects = if physical_from_ccd.is_empty() {
        all_screens.iter().map(screen_rect).collect::<Vec<_>>()
    } else {
        physical_from_ccd
    };
    let anchor = physical_rects
        .iter()
        .copied()
        .find(|r| r.x == 0 && r.y == 0)
        .or_else(|| all_screens.iter().find(|s| s.primary).map(screen_rect))
        .ok_or("VDD: no desktop")?;
    paths.retain(active);
    if paths.is_empty()
        || paths
            .iter()
            .any(|a| target(a) == target(&template) || source(a) == source(&template))
    {
        return Err("VDD activation: target already in use or no primary".into());
    }
    let saved = display_prefs::load_saved_layout();
    let plan = display_prefs::resolve_restore_plan(
        saved.as_ref(),
        &target_identity,
        recorded_owner.as_deref(),
        anchor,
        &physical_rects,
    )?;
    match apply_plan_to_topology(&paths, &modes, template, &plan, "activation") {
        Ok(owned) => {
            let initial_default = if saved.is_none() && !plan.used_fallback {
                display_prefs::SavedVirtualLayout::from_observed(
                    target_identity,
                    recorded_owner,
                    display_prefs::RectI32 {
                        x: plan.position.0,
                        y: plan.position.1,
                        w: plan.width as i32,
                        h: plan.height as i32,
                    },
                    plan.rotation_deg,
                    plan.refresh_num,
                    plan.refresh_den,
                    Some(anchor),
                )
                .ok()
            } else {
                None
            };
            if saved.is_some() && !plan.used_fallback {
                log(&format!(
                    "VDD layout: restored {}x{} rot={}° at ({},{})",
                    plan.width, plan.height, plan.rotation_deg, plan.position.0, plan.position.1
                ));
            }
            Ok(Activation {
                owned,
                initial_default,
                used_fallback: plan.used_fallback,
            })
        }
        Err(error) if saved.is_some() && !plan.used_fallback => {
            log(&format!(
                "VDD layout: CCD rejected saved layout ({error}); applying bounded default without modifying saved preferences"
            ));
            let fallback = display_prefs::RestorePlan {
                position: display_prefs::default_right_position(&physical_rects)?,
                width: 1280,
                height: 800,
                rotation_deg: 0,
                refresh_num: 60,
                refresh_den: 1,
                used_fallback: true,
            };
            let owned = apply_plan_to_topology(&paths, &modes, template, &fallback, "activation")?;
            Ok(Activation {
                owned,
                initial_default: None,
                used_fallback: true,
            })
        }
        Err(error) => Err(error),
    }
}
fn screen(p: &PathInfo) -> Result<Screen> {
    let device = source_gdi_name(p)?;
    screens()
        .into_iter()
        .find(|s| s.name == device && !s.primary && s.id != 0)
        .ok_or_else(|| "VDD: no secondary HMONITOR".into())
}
fn detach_paths(paths: &[PathInfo], owned_target: Node) -> Vec<PathInfo> {
    paths
        .iter()
        .copied()
        .filter(|a| active(a) && target(a) != owned_target)
        .collect()
}
fn detach(owned: &PathInfo) -> Result<()> {
    let (paths, modes) = topology()?;
    let current = selected(&paths)?;
    if target(&current) != target(owned) || source(&current) != source(owned) {
        return Err("VDD cleanup: identity changed".into());
    }
    if !active(&current) {
        return Ok(());
    }
    screen(&current)?;
    let kept = detach_paths(&paths, target(owned));
    apply(&kept, &modes, "cleanup")?;
    note_virtual_detach_time();
    if active(&selected(&topology()?.0)?) {
        return Err("VDD cleanup: still active".into());
    }
    Ok(())
}
fn detach_activation(act: &Activation) -> Result<()> {
    if let Ok((paths, modes)) = topology()
        && let Ok((current, id)) = selected_with_identity(&paths)
        && target(&current) == target(&act.owned)
        && source(&current) == source(&act.owned)
        && active(&current)
        && let Ok(Some(cur_layout)) = active_layout_from_ccd(&current, &modes, Some(&id))
    {
        let existing = display_prefs::load_saved_layout();
        if display_prefs::should_save_on_detach(
            act.initial_default.as_ref(),
            act.used_fallback,
            &cur_layout,
            existing.as_ref(),
        ) {
            if let Err(error) = display_prefs::save_layout(&cur_layout) {
                log(&format!("VDD layout: failed to save on detach: {error}"));
            } else {
                log(&format!(
                    "VDD layout: saved {:?} {}x{} rot={}° at ({},{}) on stop",
                    cur_layout.placement,
                    cur_layout.width,
                    cur_layout.height,
                    cur_layout.rotation_deg,
                    cur_layout.abs_x,
                    cur_layout.abs_y
                ));
            }
        }
    }
    detach(&act.owned)
}
pub(crate) fn ready() -> Result<Screen> {
    let (p, id) = selected_with_identity(&topology()?.0)?;
    if !active(&p) {
        return Err("VDD activation pending".into());
    }
    let recorded_owner = display_prefs::recorded_owner_instance();
    let color = info!(
        DISPLAYCONFIG_GET_ADVANCED_COLOR_INFO,
        DISPLAYCONFIG_DEVICE_INFO_GET_ADVANCED_COLOR_INFO, p.targetInfo
    );
    let mut d = screen(&p)?;
    let rate = p.targetInfo.refreshRate;
    let is_sdr = unsafe { color.Anonymous.value } & 2 == 0;
    let matches_default = (d.w, d.h) == (1280, 800)
        && rate.Denominator != 0
        && rate.Denominator.checked_mul(60) == Some(rate.Numerator);
    let saved_for_target = display_prefs::load_saved_layout()
        .filter(|saved| display_prefs::identity_matches(saved, &id, recorded_owner.as_deref()));
    let mode_ok = match saved_for_target {
        Some(saved) => {
            let matches_saved = (d.w, d.h) == (saved.width as i32, saved.height as i32)
                && rate.Denominator != 0
                && u64::from(rate.Numerator) * u64::from(saved.refresh_den)
                    == u64::from(saved.refresh_num) * u64::from(rate.Denominator);
            matches_saved || matches_default
        }
        None => matches_default,
    };
    if !is_sdr || !mode_ok {
        return Err("VDD: expected 1280x800 60 Hz SDR or saved owned mode".into());
    }
    d.virtual_deck = true;
    Ok(d)
}
pub(super) fn worker() -> Result<()> {
    use std::os::windows::io::{FromRawHandle, OwnedHandle};
    use windows_sys::Win32::System::Threading::CreateMutexW;
    let handle =
        unsafe { CreateMutexW(null(), 0, wide(r"Local\DeckDisplay.MttVDD.Lease").as_ptr()) };
    let error = unsafe { GetLastError() };
    if handle.is_null() {
        return Err(io::Error::from_raw_os_error(error as i32).into());
    }
    let _guard = unsafe { OwnedHandle::from_raw_handle(handle) };
    if error == ERROR_ALREADY_EXISTS {
        return Err("VDD: another lease is in progress".into());
    }
    let mut input = io::stdin().lock();
    let mut b = [0];
    input.read_exact(&mut b)?;
    if b != [1] {
        return Ok(());
    }
    let act = match activate() {
        Ok(act) => act,
        Err(error) => {
            log(&format!("VDD worker activation failed: {error}"));
            return Err(error);
        }
    };
    let ack = if act.used_fallback { b"F\n" } else { b"1\n" };
    if io::stdout().write_all(ack).is_ok() {
        while input.read_exact(&mut b).is_ok() && b == [1] {}
    }
    detach_activation(&act)
}

fn probe(d: &Screen) -> Result<()> {
    let mut child = hidden(stream::helper())
        .args([
            "monitor",
            &d.id.to_string(),
            "1280",
            "800",
            "60",
            "18000000",
            "1",
            &d.w.to_string(),
            &d.h.to_string(),
        ])
        .stdout(Stdio::piped())
        .spawn()?;
    let mut out = child.stdout.take().unwrap();
    let (tx, rx) = std::sync::mpsc::channel();
    thread::spawn(move || {
        let mut configured = false;
        for _ in 0..16 {
            match stream::packet(&mut out) {
                Ok((0, _, _)) => configured = true,
                Ok((2, _, _)) if configured => {
                    let _ = tx.send(());
                    break;
                }
                Ok((3, _, _)) => {}
                _ => break,
            }
        }
    });
    let result = rx.recv_timeout(Duration::from_secs(8));
    let _ = child.kill();
    if !stream::wait_for_encoder_exit(
        || matches!(child.try_wait(), Ok(Some(_))),
        Instant::now,
        thread::sleep,
    ) {
        return Err("WGC failed to exit".into());
    }
    result.map_err(|_| "WGC: no configuration and keyframe".into())
}
pub(crate) fn primary_probe() -> Result<()> {
    probe(
        &screens()
            .into_iter()
            .find(|d| d.primary)
            .ok_or("no primary")?,
    )
}
pub(crate) fn cycles() -> Result<()> {
    let paths = topology()?.0;
    let original = selected(&paths)?;
    if active(&original) {
        return Err("park the dedicated output first".into());
    }
    for i in 0..=30 {
        let before = screens();
        let state = Arc::new(Signals::default());
        let mut display = Display::start(state.clone())?;
        let d = virtual_screen(&before, &mut display, &state)?.ok_or("cancelled")?;
        if i > 0 {
            probe(&d)?
        }
        drop(display);
        let after = topology()?.0;
        if state.virtual_failure.load(Ordering::Acquire)
            || active(&selected(&after)?)
            || screens().len() != before.len()
        {
            return Err("VDD cleanup failed".into());
        }
        log(&format!("cycle {i} WGC={} cleanup verified", i > 0));
    }
    Ok(())
}

pub(crate) fn network_recovery() -> Result<()> {
    if std::env::var("RUNNER_ENVIRONMENT").as_deref() != Ok("github-hosted")
        || std::env::var("GITHUB_ACTIONS").as_deref() != Ok("true")
    {
        return Err("network recovery requires a hosted MttVDD lab".into());
    }
    let listener = std::net::TcpListener::bind("127.0.0.1:0")?;
    listener.set_nonblocking(true)?;
    let address = listener.local_addr()?;
    let state = Arc::new(Signals::default());
    state.allow_resume.store(true, Ordering::Release);
    let host_state = state.clone();
    let (done_tx, done_rx) = std::sync::mpsc::channel();
    thread::spawn(move || {
        let result = stream::start(
            address,
            json!({"virtual_display": true, "allow_input": false, "touch_mode": "off"}),
            host_state,
        );
        if let Err(error) = &result {
            log(&format!("network recovery host error: {error}"));
        }
        let _ = done_tx.send(result);
    });
    fn accept(listener: &std::net::TcpListener) -> Result<TcpStream> {
        let deadline = Instant::now() + Duration::from_secs(15);
        loop {
            match listener.accept() {
                Ok((socket, _)) => {
                    socket.set_nonblocking(false)?;
                    socket.set_read_timeout(Some(Duration::from_secs(15)))?;
                    socket.set_write_timeout(Some(Duration::from_secs(3)))?;
                    return Ok(socket);
                }
                Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                    if Instant::now() >= deadline {
                        return Err("timed out waiting for the host connection".into());
                    }
                    thread::sleep(Duration::from_millis(50));
                }
                Err(error) => return Err(error.into()),
            }
        }
    }
    fn greet_instance(socket: &mut TcpStream, instance: &str) -> Result<()> {
        let (kind, _, _) = recv(socket)?;
        if kind != DD_MSG_HELLO {
            return Err("missing host HELLO".into());
        }
        let hello = format!(
            "proto=1\nrole=client\nname=LabDeck\nversion={VERSION}\nmodel=Steam Deck\nwidth=1280\nheight=800\nrefresh=60\nlink=lab\ninstance={instance}\n"
        );
        send(socket, DD_MSG_HELLO, 0, hello.as_bytes())?;
        Ok(())
    }
    fn greet(socket: &mut TcpStream) -> Result<()> {
        greet_instance(socket, "vdd-network-recovery")
    }
    fn keyframe(socket: &mut TcpStream) -> Result<()> {
        for _ in 0..8 {
            let (kind, flags, _) = recv(socket)?;
            if kind == DD_MSG_VIDEO_FRAME && flags & 1 != 0 {
                return Ok(());
            }
        }
        Err("no keyframe after connection".into())
    }
    fn stop(socket: &mut TcpStream) -> Result<()> {
        send(socket, DD_MSG_BYE, 0, b"user")?;
        Ok(())
    }

    let mut first = accept(&listener)?;
    greet(&mut first).map_err(|error| format!("initial network greeting: {error}"))?;
    keyframe(&mut first).map_err(|error| format!("initial VDD keyframe: {error}"))?;
    drop(first);
    log("network link dropped after the first VDD keyframe");
    let mut resumed = accept(&listener)?;
    greet(&mut resumed).map_err(|error| format!("resumed network greeting: {error}"))?;
    keyframe(&mut resumed).map_err(|error| format!("resumed VDD keyframe: {error}"))?;
    stop(&mut resumed)?;
    drop(resumed);
    match done_rx.recv_timeout(Duration::from_secs(20)) {
        // Explicit Deck disconnect is expected; retry and cleanup state are not.
        Ok(result) => result?,
        Err(_) => return Err("host did not stop after network recovery".into()),
    }
    if state.retryable.load(Ordering::Acquire)
        || !state.no_retry.load(Ordering::Acquire)
        || state.virtual_failure.load(Ordering::Acquire)
        || active(&selected(&topology()?.0)?)
    {
        return Err("network recovery left a retry or active VDD target".into());
    }
    log("network reconnect keyframe and VDD cleanup verified");

    // Restart as soon as the prior host has confirmed cleanup. No arbitrary
    // settling delay: encoder and display ownership must already be released.
    let restarted_state = Arc::new(Signals::default());
    let host_state = restarted_state.clone();
    let (restarted_tx, restarted_rx) = std::sync::mpsc::channel();
    thread::spawn(move || {
        let result = stream::start(
            address,
            json!({"virtual_display": true, "allow_input": false, "touch_mode": "off"}),
            host_state,
        );
        if let Err(error) = &result {
            log(&format!("rapid restart host error: {error}"));
        }
        let _ = restarted_tx.send(result);
    });
    let mut restarted = accept(&listener)?;
    greet(&mut restarted).map_err(|error| format!("rapid restart greeting: {error}"))?;
    keyframe(&mut restarted).map_err(|error| format!("rapid restart VDD keyframe: {error}"))?;
    stop(&mut restarted)?;
    drop(restarted);
    match restarted_rx.recv_timeout(Duration::from_secs(20)) {
        Ok(result) => result?,
        Err(_) => return Err("host did not stop after rapid restart".into()),
    }
    if restarted_state.retryable.load(Ordering::Acquire)
        || !restarted_state.no_retry.load(Ordering::Acquire)
        || restarted_state.virtual_failure.load(Ordering::Acquire)
        || active(&selected(&topology()?.0)?)
    {
        return Err("rapid restart left a retry or active VDD target".into());
    }
    log("network reconnect, rapid restart and VDD cleanup verified");

    // A retained desktop belongs only to the original Deck instance. A new
    // instance must fence reconnects and still release the dedicated target.
    let identity_state = Arc::new(Signals::default());
    identity_state.allow_resume.store(true, Ordering::Release);
    let host_state = identity_state.clone();
    let (identity_tx, identity_rx) = std::sync::mpsc::channel();
    thread::spawn(move || {
        let result = stream::start(
            address,
            json!({"virtual_display": true, "allow_input": false, "touch_mode": "off"}),
            host_state,
        );
        let _ = identity_tx.send(result);
    });
    let mut identity_first = accept(&listener)?;
    greet(&mut identity_first).map_err(|error| format!("identity session greeting: {error}"))?;
    keyframe(&mut identity_first)
        .map_err(|error| format!("identity session VDD keyframe: {error}"))?;
    drop(identity_first);
    let mut changed = accept(&listener)?;
    greet_instance(&mut changed, "vdd-different-deck")
        .map_err(|error| format!("changed Deck greeting: {error}"))?;
    match identity_rx.recv_timeout(Duration::from_secs(20)) {
        Ok(result) => result?,
        Err(_) => return Err("host did not reject the changed Deck identity".into()),
    }
    drop(changed);
    if !identity_state.retryable.load(Ordering::Acquire)
        || !identity_state.no_retry.load(Ordering::Acquire)
        || identity_state.virtual_failure.load(Ordering::Acquire)
        || active(&selected(&topology()?.0)?)
    {
        return Err(
            "changed Deck identity left an invalid retry state or active VDD target".into(),
        );
    }
    log("changed Deck identity rejected and VDD cleanup verified");

    // Expire the retained-display window with no listener to reconnect to.
    // EOF may use the ordinary clean-shutdown path; display ownership must
    // still be released and the lost link must remain visible in the state.
    let expired_state = Arc::new(Signals::default());
    expired_state.allow_resume.store(true, Ordering::Release);
    let host_state = expired_state.clone();
    let (expired_tx, expired_rx) = std::sync::mpsc::channel();
    thread::spawn(move || {
        let result = stream::start(
            address,
            json!({"virtual_display": true, "allow_input": false, "touch_mode": "off"}),
            host_state,
        );
        let _ = expired_tx.send(result);
    });
    let mut expired = accept(&listener)?;
    greet(&mut expired).map_err(|error| format!("expiring session greeting: {error}"))?;
    keyframe(&mut expired).map_err(|error| format!("expiring session VDD keyframe: {error}"))?;
    drop(expired);
    drop(listener);
    match expired_rx.recv_timeout(Duration::from_secs(20)) {
        Ok(result) => {
            if let Err(error) = result {
                log(&format!(
                    "expired network session transport result: {error}"
                ));
            }
        }
        Err(_) => return Err("host did not stop after the reconnect window expired".into()),
    }
    if !expired_state.retryable.load(Ordering::Acquire)
        || expired_state.no_retry.load(Ordering::Acquire)
        || expired_state.virtual_failure.load(Ordering::Acquire)
        || active(&selected(&topology()?.0)?)
    {
        return Err("expired reconnect left an invalid retry state or active VDD target".into());
    }
    log("expired reconnect window and VDD cleanup verified");
    Ok(())
}

pub(crate) fn crash_parent() -> Result<()> {
    if std::env::var("RUNNER_ENVIRONMENT").as_deref() != Ok("github-hosted")
        || std::env::var("GITHUB_ACTIONS").as_deref() != Ok("true")
    {
        return Err("crash parent requires a hosted MttVDD lab".into());
    }
    let before = screens();
    let state = Arc::new(Signals::default());
    let mut display = Display::start(state.clone())?;
    let screen = virtual_screen(&before, &mut display, &state)?.ok_or("cancelled")?;
    ready()?;
    log(&format!("crash parent activated HMONITOR {}", screen.id));
    let mut out = io::stdout().lock();
    out.write_all(b"ready\n")?;
    out.flush()?;
    thread::sleep(Duration::from_secs(120));
    Ok(())
}

pub(crate) fn crash_recovery() -> Result<()> {
    if std::env::var("RUNNER_ENVIRONMENT").as_deref() != Ok("github-hosted")
        || std::env::var("GITHUB_ACTIONS").as_deref() != Ok("true")
    {
        return Err("crash recovery requires a hosted MttVDD lab".into());
    }
    let original = selected(&topology()?.0)?;
    if active(&original) {
        return Err("park the dedicated output first".into());
    }
    for attempt in 1..=3 {
        let before = screens();
        let mut child = hidden(std::env::current_exe()?)
            .arg("--lab-vdd-crash-parent")
            .stdout(Stdio::piped())
            .spawn()?;
        let mut out = child.stdout.take().unwrap();
        let (tx, rx) = std::sync::mpsc::channel();
        thread::spawn(move || {
            use io::BufRead;
            let mut line = String::new();
            if io::BufReader::new(&mut out).read_line(&mut line).is_ok() {
                let _ = tx.send(line);
            }
        });
        match rx.recv_timeout(Duration::from_secs(15)) {
            Ok(line) if line == "ready\n" => (),
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!("crash parent did not activate on attempt {attempt}").into());
            }
        }
        if !active(&selected(&topology()?.0)?) {
            let _ = child.kill();
            let _ = child.wait();
            return Err("crash parent did not own an active target".into());
        }
        child.kill()?;
        child.wait()?;
        let mut cleaned = false;
        for _ in 0..100 {
            if !active(&selected(&topology()?.0)?) {
                cleaned = true;
                break;
            }
            thread::sleep(Duration::from_millis(50));
        }
        if !cleaned || screens().len() != before.len() {
            return Err(format!("VDD crash cleanup failed on attempt {attempt}").into());
        }
        log(&format!("crash cleanup attempt {attempt} verified"));
    }
    Ok(())
}

static ORPHAN_PARK_PENDING: AtomicBool = AtomicBool::new(false);

pub(crate) fn orphan_park_pending() -> bool {
    ORPHAN_PARK_PENDING.load(Ordering::Acquire)
}

pub(super) fn park() -> Result<()> {
    let p = selected(&topology()?.0)?;
    if active(&p) {
        detach(&p)?;
    }
    ORPHAN_PARK_PENDING.store(false, Ordering::Release);
    Ok(())
}

fn should_retry_park_selection(reason: &str) -> bool {
    matches!(
        reason,
        "helper loss" | "forced helper stop" | "quarantined worker exit" | "retry"
    )
}

fn should_retry_when_lease_held(reason: &str) -> bool {
    matches!(
        reason,
        "forced helper stop" | "startup" | "helper loss" | "quarantined worker exit"
    )
}

/// Park an owned MttVDD output only when no live `--display-worker` holds
/// `Local\DeckDisplay.MttVDD.Lease`. Non-saving so user layout prefs are kept.
/// Sets `orphan_park_pending()` if parking fails (e.g. `ERROR_ACCESS_DENIED`
/// while locked or transitioning to sleep) so the host retries later.
pub(crate) fn park_if_orphaned(reason: &str) -> Result<bool> {
    use std::os::windows::io::{FromRawHandle, OwnedHandle};
    use windows_sys::Win32::System::Threading::CreateMutexW;
    let handle =
        unsafe { CreateMutexW(null(), 0, wide(r"Local\DeckDisplay.MttVDD.Lease").as_ptr()) };
    let error = unsafe { GetLastError() };
    if handle.is_null() {
        ORPHAN_PARK_PENDING.store(true, Ordering::Release);
        return Err(io::Error::from_raw_os_error(error as i32).into());
    }
    let _guard = unsafe { OwnedHandle::from_raw_handle(handle) };
    if error == ERROR_ALREADY_EXISTS {
        // A live worker owns the display lease; never touch it.
        // If called after a forced kill or on startup (e.g. exiting previous
        // instance after an upgrade), retry once the lease is released.
        if should_retry_when_lease_held(reason) {
            ORPHAN_PARK_PENDING.store(true, Ordering::Release);
            if reason == "startup" {
                log("VDD cleanup on startup deferred: display lease is held; will retry");
            }
        }
        return Ok(false);
    }
    let paths = match topology() {
        Ok((paths, _)) => paths,
        Err(error) => {
            ORPHAN_PARK_PENDING.store(should_retry_park_selection(reason), Ordering::Release);
            return Err(error);
        }
    };
    let p = match selected(&paths) {
        Ok(p) => p,
        Err(error) => {
            ORPHAN_PARK_PENDING.store(should_retry_park_selection(reason), Ordering::Release);
            return Err(error);
        }
    };
    if !active(&p) {
        ORPHAN_PARK_PENDING.store(false, Ordering::Release);
        return Ok(false);
    }
    match detach(&p) {
        Ok(()) => {
            ORPHAN_PARK_PENDING.store(false, Ordering::Release);
            log(&format!(
                "VDD cleanup: parked orphaned owned virtual display ({reason})"
            ));
            Ok(true)
        }
        Err(e) => {
            ORPHAN_PARK_PENDING.store(true, Ordering::Release);
            Err(e)
        }
    }
}

// Called exclusively by the disposable lab workflow after fresh provisioning.
pub(crate) fn park_lab() -> Result<()> {
    if std::env::var("RUNNER_ENVIRONMENT").as_deref() != Ok("github-hosted")
        || std::env::var("GITHUB_ACTIONS").as_deref() != Ok("true")
    {
        return Err("initial parking requires a hosted lab".into());
    }
    park()
}

fn parse_xml_tag_value<'a>(xml: &'a str, tag: &str) -> Option<&'a str> {
    let open = format!("<{tag}>");
    let close = format!("</{tag}>");
    let start = xml.find(&open)? + open.len();
    let end = start + xml[start..].find(&close)?;
    let val = xml[start..end].trim();
    if val.is_empty() { None } else { Some(val) }
}

/// Read-only diagnostic summary of the owned MttVDD target, CCD flags,
/// `HKLM\SOFTWARE\DeckDisplay\MttVDDDevice` match, and key `vdd_settings.xml`
/// flags. Performs no mutations and exposes no secrets.
#[allow(dead_code)]
pub(crate) fn diag_info() -> Result<String> {
    let (paths, _modes) = topology()?;
    let (p, id) = selected_with_identity(&paths)?;
    let owned_instance = display_prefs::identity_parts(&id)
        .map(|(inst, _, _)| inst)
        .unwrap_or("unknown");
    let recorded_owner = display_prefs::recorded_owner_instance();
    let owner_matches = match recorded_owner.as_deref() {
        Some(owner) => {
            if display_prefs::normalize_instance(owner)
                == display_prefs::normalize_instance(owned_instance)
            {
                "true"
            } else {
                "false"
            }
        }
        None => "absent",
    };
    let is_active = active(&p);
    let source_idx = if is_active {
        source_mode_index(&p).to_string()
    } else {
        "inactive".to_string()
    };
    let xml = fs::read_to_string(r"C:\VirtualDisplayDriver\vdd_settings.xml").ok();
    let xml_flag = |tag: &str| {
        xml.as_deref()
            .and_then(|s| parse_xml_tag_value(s, tag))
            .unwrap_or("unknown")
    };
    Ok(format!(
        "owned_instance={owned_instance}\n\
         target_identity={id}\n\
         active={is_active}\n\
         ccd_flags=0x{:08x}\n\
         source_mode_idx={source_idx}\n\
         recorded_owner={}\n\
         owner_matches={owner_matches}\n\
         D3D12SwapChain={}\n\
         HardwareCursor={}\n\
         fp16_surface_support={}",
        p.flags,
        recorded_owner.as_deref().unwrap_or("absent"),
        xml_flag("D3D12SwapChain"),
        xml_flag("HardwareCursor"),
        xml_flag("fp16_surface_support"),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn virtual_mode_source_index_packs_high_16_bits_and_invalid_clone_group() {
        let packed = pack_virtual_source_mode_index(5).unwrap();
        assert_eq!(packed, (5u32 << 16) | 0xFFFF);
        let mut path = PathInfo::default();
        path.sourceInfo.Anonymous.modeInfoIdx = packed;
        assert_eq!(source_mode_index(&path), 5);
        assert!(pack_virtual_source_mode_index(0xFFFF).is_err());
    }

    #[test]
    fn lease_held_retry_policy_covers_forced_stop_and_startup() {
        assert!(should_retry_when_lease_held("forced helper stop"));
        assert!(should_retry_when_lease_held("startup"));
        assert!(should_retry_when_lease_held("helper loss"));
        assert!(should_retry_when_lease_held("quarantined worker exit"));
        assert!(!should_retry_when_lease_held("retry"));
        assert!(!should_retry_when_lease_held("before extend"));
        assert!(!should_retry_when_lease_held("power resume"));
        assert!(should_retry_park_selection("helper loss"));
        assert!(should_retry_park_selection("quarantined worker exit"));
        assert!(should_retry_park_selection("retry"));
        assert!(!should_retry_park_selection("startup"));
        assert!(!should_retry_park_selection("before extend"));
        assert!(!should_retry_park_selection("power resume"));
    }

    #[test]
    fn build_applied_path_handles_saved_modes_and_preserves_virtual_mode_flag() {
        let mut template = PathInfo::default();
        template.flags = DISPLAYCONFIG_PATH_SUPPORT_VIRTUAL_MODE | 0x0000_0008;
        template.sourceInfo.adapterId = LUID {
            LowPart: 10,
            HighPart: 0,
        };
        template.sourceInfo.id = 2;

        for (w, h, pos, rot, num, den) in [
            (1280, 800, (2560, 0), 0, 60, 1),
            (1920, 1080, (-1920, 0), 90, 60, 1),
            (1600, 900, (480, -900), 180, 60, 1),
            (1280, 800, (0, 1440), 270, 59940, 1000),
        ] {
            let plan = display_prefs::RestorePlan {
                position: pos,
                width: w,
                height: h,
                rotation_deg: rot,
                refresh_num: num,
                refresh_den: den,
                used_fallback: false,
            };
            let (p, m) = build_applied_path_and_mode(template, 7, &plan).unwrap();
            assert_eq!(
                p.flags,
                DISPLAYCONFIG_PATH_SUPPORT_VIRTUAL_MODE | DISPLAYCONFIG_PATH_ACTIVE
            );
            assert_eq!(source_mode_index(&p), 7);
            assert_eq!(
                unsafe { p.sourceInfo.Anonymous.modeInfoIdx } & 0xFFFF,
                0xFFFF
            );
            assert_eq!(unsafe { p.targetInfo.Anonymous.modeInfoIdx }, u32::MAX);
            assert_eq!(p.targetInfo.refreshRate.Numerator, num);
            assert_eq!(p.targetInfo.refreshRate.Denominator, den);
            let src = unsafe { m.Anonymous.sourceMode };
            assert_eq!((src.width, src.height), (w, h));
            assert_eq!((src.position.x, src.position.y), pos);
        }
    }

    #[test]
    #[test]
    fn virtual_detach_settle_gap_handles_normal_and_clock_jump_cases() {
        assert_eq!(settle_delay_ms(0, 10_000, 2000), 0);
        assert_eq!(settle_delay_ms(1000, 1000, 2000), 2000);
        assert_eq!(settle_delay_ms(1000, 1999, 2000), 1001);
        assert_eq!(settle_delay_ms(1000, 3000, 2000), 0);
        assert_eq!(settle_delay_ms(1000, 3500, 2000), 0);
        // Wall clock jumped backwards (NTP correction) must never produce a long sleep.
        assert_eq!(settle_delay_ms(5000, 1000, 2000), 0);
    }

    fn detach_paths_preserves_physical_virtual_mode_flags_and_mode_index() {
        let mut phys = PathInfo::default();
        phys.flags = DISPLAYCONFIG_PATH_ACTIVE | DISPLAYCONFIG_PATH_SUPPORT_VIRTUAL_MODE;
        phys.targetInfo.adapterId = LUID {
            LowPart: 1,
            HighPart: 0,
        };
        phys.targetInfo.id = 100;
        phys.sourceInfo.Anonymous.modeInfoIdx = pack_virtual_source_mode_index(3).unwrap();

        let mut owned = PathInfo::default();
        owned.flags = DISPLAYCONFIG_PATH_ACTIVE | DISPLAYCONFIG_PATH_SUPPORT_VIRTUAL_MODE;
        owned.targetInfo.adapterId = LUID {
            LowPart: 2,
            HighPart: 0,
        };
        owned.targetInfo.id = 256;

        let mut inactive = PathInfo::default();
        inactive.targetInfo.id = 300;

        let kept = detach_paths(&[phys, owned, inactive], target(&owned));
        assert_eq!(kept.len(), 1);
        assert_eq!(target(&kept[0]), target(&phys));
        assert_eq!(
            kept[0].flags,
            DISPLAYCONFIG_PATH_ACTIVE | DISPLAYCONFIG_PATH_SUPPORT_VIRTUAL_MODE
        );
        assert_eq!(
            unsafe { kept[0].sourceInfo.Anonymous.modeInfoIdx },
            pack_virtual_source_mode_index(3).unwrap()
        );
    }

    #[test]
    fn parses_vdd_settings_xml_flags_cleanly() {
        let xml = r#"
            <vdd_settings>
                <cursor><HardwareCursor>true</HardwareCursor></cursor>
                <iddcx><D3D12SwapChain> false </D3D12SwapChain></iddcx>
                <bit_depth_management><fp16_surface_support>true</fp16_surface_support></bit_depth_management>
            </vdd_settings>
        "#;
        assert_eq!(parse_xml_tag_value(xml, "HardwareCursor"), Some("true"));
        assert_eq!(parse_xml_tag_value(xml, "D3D12SwapChain"), Some("false"));
        assert_eq!(
            parse_xml_tag_value(xml, "fp16_surface_support"),
            Some("true")
        );
        assert_eq!(parse_xml_tag_value(xml, "MissingTag"), None);
    }
}
