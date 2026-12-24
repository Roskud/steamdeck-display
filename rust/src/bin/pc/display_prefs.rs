//! Event-driven persistence for the user-configured layout of the owned MttVDD
//! virtual monitor (position, resolution, rotation/orientation, and refresh rate).
//!
//! Design invariants:
//! - Never stores unstable HMONITOR, LUID, source/target IDs, or path order.
//! - Binds strictly to the verified MttVDD target identity and (when recorded)
//!   `HKLM\SOFTWARE\DeckDisplay\MttVDDDevice` instance ID.
//! - Never alters physical monitors or foreign virtual display adapters.
//! - Never polls Display Configuration; capture runs only on `WM_DISPLAYCHANGE`
//!   or clean detach after an Extend session.
//! - Uses atomic writes (`flush` + `sync_all` + `MoveFileExW` replace) so crashes
//!   cannot corrupt `settings.json`.
//! - Suppresses self-triggered restore/activation events and fallback positions
//!   so no feedback loop or transient overwrite can replace the user's layout.

use super::*;
use serde::{Deserialize, Serialize};
use std::path::Path;
use std::sync::{Mutex, OnceLock};

pub const LAYOUT_SCHEMA_VERSION: u32 = 1;
pub const LAYOUT_SETTINGS_KEY: &str = "virtual_display_layout";

const MAX_IDENTITY_LEN: usize = 512;
const MAX_INSTANCE_LEN: usize = 256;
const MIN_WIDTH: u32 = 320;
const MAX_WIDTH: u32 = 7680;
const MIN_HEIGHT: u32 = 200;
const MAX_HEIGHT: u32 = 4320;
const MIN_REFRESH_HZ: u32 = 24;
const MAX_REFRESH_HZ: u32 = 240;
const MIN_COORD: i32 = -32768;
const MAX_COORD: i32 = 32768;
const SUPPRESS_WINDOW: Duration = Duration::from_secs(2);

static SETTINGS_LOCK: Mutex<()> = Mutex::new(());

fn capture_guard() -> &'static Mutex<CaptureGuard> {
    static GUARD: OnceLock<Mutex<CaptureGuard>> = OnceLock::new();
    GUARD.get_or_init(|| Mutex::new(CaptureGuard::default()))
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RelativePlacement {
    Right,
    Left,
    Above,
    Below,
    Custom,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct RectI32 {
    pub x: i32,
    pub y: i32,
    pub w: i32,
    pub h: i32,
}

impl RectI32 {
    pub fn right(self) -> i32 {
        self.x.saturating_add(self.w)
    }

    pub fn bottom(self) -> i32 {
        self.y.saturating_add(self.h)
    }

    pub fn intersects(self, other: Self) -> bool {
        self.x < other.right()
            && self.right() > other.x
            && self.y < other.bottom()
            && self.bottom() > other.y
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct SavedVirtualLayout {
    pub schema_version: u32,
    /// Owned MttVDD target identity: `{instance}|{connector}|{monitor_device_path}`
    pub target_identity: String,
    /// Recorded `HKLM\SOFTWARE\DeckDisplay\MttVDDDevice` instance ID, if present.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub owner_instance: Option<String>,
    /// Source mode width in logical desktop pixels (in the active orientation).
    pub width: u32,
    /// Source mode height in logical desktop pixels (in the active orientation).
    pub height: u32,
    /// Clockwise rotation in degrees: 0, 90, 180, or 270.
    pub rotation_deg: u32,
    /// Placement relative to the anchor/primary display.
    pub placement: RelativePlacement,
    /// Top-left offset from the anchor display's top-left corner.
    pub offset_x: i32,
    pub offset_y: i32,
    /// Anchor display rect captured at save time for exact edge preservation.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub anchor_rect: Option<RectI32>,
    /// Refresh rate rational numerator.
    pub refresh_num: u32,
    /// Refresh rate rational denominator (nonzero).
    pub refresh_den: u32,
    /// Absolute desktop coordinates at save time.
    pub abs_x: i32,
    pub abs_y: i32,
}

impl SavedVirtualLayout {
    pub fn same_geometry(&self, other: &Self) -> bool {
        self.width == other.width
            && self.height == other.height
            && self.rotation_deg == other.rotation_deg
            && self.abs_x == other.abs_x
            && self.abs_y == other.abs_y
            && self.refresh_num == other.refresh_num
            && self.refresh_den == other.refresh_den
    }

    pub fn from_observed(
        target_identity: String,
        owner_instance: Option<String>,
        virt: RectI32,
        rotation_deg: u32,
        refresh_num: u32,
        refresh_den: u32,
        anchor: Option<RectI32>,
    ) -> Result<Self> {
        let (placement, offset_x, offset_y) = match anchor {
            Some(a) => (classify_placement(virt, a), virt.x - a.x, virt.y - a.y),
            None => (RelativePlacement::Custom, virt.x, virt.y),
        };
        let layout = Self {
            schema_version: LAYOUT_SCHEMA_VERSION,
            target_identity,
            owner_instance,
            width: u32::try_from(virt.w).map_err(|_| "invalid virtual display width")?,
            height: u32::try_from(virt.h).map_err(|_| "invalid virtual display height")?,
            rotation_deg,
            placement,
            offset_x,
            offset_y,
            anchor_rect: anchor,
            refresh_num,
            refresh_den,
            abs_x: virt.x,
            abs_y: virt.y,
        };
        validate_layout(&layout)?;
        Ok(layout)
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RestorePlan {
    pub position: (i32, i32),
    pub width: u32,
    pub height: u32,
    pub rotation_deg: u32,
    pub refresh_num: u32,
    pub refresh_den: u32,
    pub used_fallback: bool,
}

pub(super) fn normalize_instance(s: &str) -> String {
    s.trim().replace('/', "\\").to_ascii_lowercase()
}

pub(super) fn identity_parts(identity: &str) -> Option<(&str, &str, &str)> {
    let mut parts = identity.split('|');
    let instance = parts.next()?;
    let connector = parts.next()?;
    let monitor = parts.next()?;
    if parts.next().is_some() || instance.is_empty() || connector.is_empty() || monitor.is_empty() {
        return None;
    }
    Some((instance, connector, monitor))
}

fn has_control_chars(s: &str) -> bool {
    s.chars().any(|c| c.is_control())
}

pub(super) fn validate_identity(identity: &str) -> Result<()> {
    if identity.len() > MAX_IDENTITY_LEN || has_control_chars(identity) {
        return Err("invalid MttVDD target identity".into());
    }
    let Some((instance, connector, _monitor)) = identity_parts(identity) else {
        return Err("malformed MttVDD target identity".into());
    };
    if !normalize_instance(instance).starts_with("root\\") {
        return Err("target identity is not a root device".into());
    }
    if connector.parse::<u32>().is_err() {
        return Err("invalid MttVDD connector instance".into());
    }
    Ok(())
}

pub(super) fn validate_owner_instance(instance: &str) -> Result<()> {
    if instance.is_empty()
        || instance.len() > MAX_INSTANCE_LEN
        || has_control_chars(instance)
        || !normalize_instance(instance).starts_with("root\\")
    {
        return Err("invalid recorded MttVDD owner instance".into());
    }
    Ok(())
}

pub(super) fn validate_layout(layout: &SavedVirtualLayout) -> Result<()> {
    if layout.schema_version != LAYOUT_SCHEMA_VERSION {
        return Err("unsupported virtual display layout schema version".into());
    }
    validate_identity(&layout.target_identity)?;
    if let Some(owner) = layout.owner_instance.as_deref() {
        validate_owner_instance(owner)?;
    }
    if !(MIN_WIDTH..=MAX_WIDTH).contains(&layout.width)
        || !(MIN_HEIGHT..=MAX_HEIGHT).contains(&layout.height)
    {
        return Err("virtual display dimensions out of range".into());
    }
    if !matches!(layout.rotation_deg, 0 | 90 | 180 | 270) {
        return Err("invalid virtual display rotation".into());
    }
    if layout.refresh_den == 0 || layout.refresh_num == 0 {
        return Err("invalid virtual display refresh rate".into());
    }
    let num = u64::from(layout.refresh_num);
    let den = u64::from(layout.refresh_den);
    if num < u64::from(MIN_REFRESH_HZ) * den || num > u64::from(MAX_REFRESH_HZ) * den {
        return Err("virtual display refresh rate out of range".into());
    }
    for coord in [layout.abs_x, layout.abs_y, layout.offset_x, layout.offset_y] {
        if !(MIN_COORD..=MAX_COORD).contains(&coord) {
            return Err("virtual display coordinates out of range".into());
        }
    }
    if let Some(a) = layout.anchor_rect {
        if a.w <= 0
            || a.h <= 0
            || !(MIN_COORD..=MAX_COORD).contains(&a.x)
            || !(MIN_COORD..=MAX_COORD).contains(&a.y)
        {
            return Err("invalid anchor display rect".into());
        }
    }
    Ok(())
}

pub(super) fn identity_matches(
    saved: &SavedVirtualLayout,
    current_identity: &str,
    recorded_owner: Option<&str>,
) -> bool {
    let (Some((s_inst, s_conn, s_mon)), Some((c_inst, c_conn, c_mon))) = (
        identity_parts(&saved.target_identity),
        identity_parts(current_identity),
    ) else {
        return false;
    };
    let s_inst_norm = normalize_instance(s_inst);
    let c_inst_norm = normalize_instance(c_inst);
    if s_inst_norm != c_inst_norm || s_conn != c_conn || !s_mon.eq_ignore_ascii_case(c_mon) {
        return false;
    }
    if let Some(saved_owner) = saved.owner_instance.as_deref() {
        if normalize_instance(saved_owner) != c_inst_norm {
            return false;
        }
    }
    if let Some(owner) = recorded_owner {
        let owner_norm = normalize_instance(owner);
        if c_inst_norm != owner_norm {
            return false;
        }
        if let Some(saved_owner) = saved.owner_instance.as_deref() {
            if normalize_instance(saved_owner) != owner_norm {
                return false;
            }
        }
    }
    true
}

pub(super) fn select_owned_target_index(
    identities: &[Option<&str>],
    requested: Option<&str>,
) -> Result<usize> {
    let mut matched = identities.iter().enumerate().filter_map(|(idx, id)| {
        let id = (*id)?;
        if requested.is_none_or(|wanted| wanted == id) {
            Some(idx)
        } else {
            None
        }
    });
    let first = matched.next().ok_or_else(|| {
        if requested.is_some() {
            "VDD discovery: selected monitor unavailable"
        } else {
            "VDD discovery: no compatible MttVDD 26.12.3.103 target"
        }
    })?;
    if matched.next().is_some() {
        return Err("VDD discovery: multiple or ambiguous MttVDD targets".into());
    }
    Ok(first)
}

pub(super) fn classify_placement(virt: RectI32, anchor: RectI32) -> RelativePlacement {
    let overlap_x = virt.x < anchor.right() && virt.right() > anchor.x;
    let overlap_y = virt.y < anchor.bottom() && virt.bottom() > anchor.y;
    if virt.y >= anchor.bottom() && overlap_x {
        RelativePlacement::Below
    } else if virt.bottom() <= anchor.y && overlap_x {
        RelativePlacement::Above
    } else if virt.right() <= anchor.x && overlap_y {
        RelativePlacement::Left
    } else if virt.x >= anchor.right() && overlap_y {
        RelativePlacement::Right
    } else {
        RelativePlacement::Custom
    }
}

fn clamp_i32(value: i32, min: i32, max: i32) -> i32 {
    if min <= max {
        value.clamp(min, max)
    } else {
        min
    }
}

pub(super) fn compute_restore_position(
    layout: &SavedVirtualLayout,
    anchor: RectI32,
    physical: &[RectI32],
) -> Result<(i32, i32)> {
    validate_layout(layout)?;
    let virt_w = layout.width as i32;
    let virt_h = layout.height as i32;
    let (x, y) = if layout.anchor_rect == Some(anchor) {
        (
            anchor.x.saturating_add(layout.offset_x),
            anchor.y.saturating_add(layout.offset_y),
        )
    } else {
        match layout.placement {
            RelativePlacement::Below => {
                let desired_x = anchor.x.saturating_add(layout.offset_x);
                let x = clamp_i32(
                    desired_x,
                    anchor.x.saturating_sub(virt_w).saturating_add(1),
                    anchor.right().saturating_sub(1),
                );
                (x, anchor.bottom())
            }
            RelativePlacement::Above => {
                let desired_x = anchor.x.saturating_add(layout.offset_x);
                let x = clamp_i32(
                    desired_x,
                    anchor.x.saturating_sub(virt_w).saturating_add(1),
                    anchor.right().saturating_sub(1),
                );
                (x, anchor.y.saturating_sub(virt_h))
            }
            RelativePlacement::Left => {
                let desired_y = anchor.y.saturating_add(layout.offset_y);
                let y = clamp_i32(
                    desired_y,
                    anchor.y.saturating_sub(virt_h).saturating_add(1),
                    anchor.bottom().saturating_sub(1),
                );
                (anchor.x.saturating_sub(virt_w), y)
            }
            RelativePlacement::Right => {
                let desired_y = anchor.y.saturating_add(layout.offset_y);
                let y = clamp_i32(
                    desired_y,
                    anchor.y.saturating_sub(virt_h).saturating_add(1),
                    anchor.bottom().saturating_sub(1),
                );
                (anchor.right(), y)
            }
            RelativePlacement::Custom => (
                anchor.x.saturating_add(layout.offset_x),
                anchor.y.saturating_add(layout.offset_y),
            ),
        }
    };
    if !(MIN_COORD..=MAX_COORD).contains(&x) || !(MIN_COORD..=MAX_COORD).contains(&y) {
        return Err("restored virtual display position out of range".into());
    }
    let candidate = RectI32 {
        x,
        y,
        w: virt_w,
        h: virt_h,
    };
    if let Some(p) = physical.iter().find(|p| candidate.intersects(**p)) {
        return Err(format!(
            "saved virtual display position ({},{},{}x{}) overlaps an active physical monitor ({},{},{}x{})",
            candidate.x, candidate.y, candidate.w, candidate.h, p.x, p.y, p.w, p.h
        )
        .into());
    }
    Ok((x, y))
}

pub(super) fn default_right_position(physical: &[RectI32]) -> Result<(i32, i32)> {
    let right = physical
        .iter()
        .map(|d| d.right())
        .max()
        .filter(|x| *x > 0)
        .ok_or("VDD: no desktop")?;
    Ok((right, 0))
}

/// Final safety gate before any plan reaches SetDisplayConfig: never place the virtual
/// monitor on top of any active physical monitor rectangle and never out of CCD bounds.
pub(super) fn resolve_restore_plan(
    saved: Option<&SavedVirtualLayout>,
    current_identity: &str,
    recorded_owner: Option<&str>,
    anchor: RectI32,
    physical: &[RectI32],
) -> Result<RestorePlan> {
    let plan = restore_plan_for_layout(saved, current_identity, recorded_owner, anchor, physical)?;
    enforce_non_overlapping_plan(plan, physical)
}

fn enforce_non_overlapping_plan(
    mut plan: RestorePlan,
    physical: &[RectI32],
) -> Result<RestorePlan> {
    let candidate = RectI32 {
        x: plan.position.0,
        y: plan.position.1,
        w: plan.width as i32,
        h: plan.height as i32,
    };
    let in_bounds = (MIN_COORD..=MAX_COORD).contains(&candidate.x)
        && (MIN_COORD..=MAX_COORD).contains(&candidate.y);
    let overlaps = physical.iter().any(|p| candidate.intersects(*p));
    if !in_bounds || overlaps {
        log(&format!(
            "VDD layout: candidate ({},{},{}x{}) is out of bounds or overlaps a physical monitor; using collision-free right-of-all position",
            candidate.x, candidate.y, candidate.w, candidate.h
        ));
        plan.position = default_right_position(physical)?;
        plan.width = 1280;
        plan.height = 800;
        plan.rotation_deg = 0;
        plan.refresh_num = 60;
        plan.refresh_den = 1;
        plan.used_fallback = true;
    }
    Ok(plan)
}

pub(super) fn rotation_deg_to_ccd(deg: u32) -> Result<u32> {
    match deg {
        0 => Ok(1),   // DISPLAYCONFIG_ROTATION_IDENTITY
        90 => Ok(2),  // DISPLAYCONFIG_ROTATION_ROTATE90
        180 => Ok(3), // DISPLAYCONFIG_ROTATION_ROTATE180
        270 => Ok(4), // DISPLAYCONFIG_ROTATION_ROTATE270
        _ => Err("unsupported display rotation".into()),
    }
}

pub(super) fn ccd_to_rotation_deg(rot: u32) -> Option<u32> {
    match rot {
        1 => Some(0),   // DISPLAYCONFIG_ROTATION_IDENTITY
        2 => Some(90),  // DISPLAYCONFIG_ROTATION_ROTATE90
        3 => Some(180), // DISPLAYCONFIG_ROTATION_ROTATE180
        4 => Some(270), // DISPLAYCONFIG_ROTATION_ROTATE270
        _ => None,
    }
}

fn restore_plan_for_layout(
    saved: Option<&SavedVirtualLayout>,
    current_identity: &str,
    recorded_owner: Option<&str>,
    anchor: RectI32,
    physical: &[RectI32],
) -> Result<RestorePlan> {
    if let Some(layout) = saved {
        if !identity_matches(layout, current_identity, recorded_owner) {
            log(
                "VDD layout: saved layout belongs to a different monitor/instance; using bounded default",
            );
            return Ok(RestorePlan {
                position: default_right_position(physical)?,
                width: 1280,
                height: 800,
                rotation_deg: 0,
                refresh_num: 60,
                refresh_den: 1,
                used_fallback: true,
            });
        }
        match compute_restore_position(layout, anchor, physical) {
            Ok(position) => {
                return Ok(RestorePlan {
                    position,
                    width: layout.width,
                    height: layout.height,
                    rotation_deg: layout.rotation_deg,
                    refresh_num: layout.refresh_num,
                    refresh_den: layout.refresh_den,
                    used_fallback: false,
                });
            }
            Err(error) => {
                log(&format!(
                    "VDD layout: saved layout inapplicable ({error}); using bounded default without modifying saved preferences"
                ));
                return Ok(RestorePlan {
                    position: default_right_position(physical)?,
                    width: 1280,
                    height: 800,
                    rotation_deg: 0,
                    refresh_num: 60,
                    refresh_den: 1,
                    used_fallback: true,
                });
            }
        }
    }
    Ok(RestorePlan {
        position: default_right_position(physical)?,
        width: 1280,
        height: 800,
        rotation_deg: 0,
        refresh_num: 60,
        refresh_den: 1,
        used_fallback: false,
    })
}

pub(super) fn should_save_on_detach(
    initial_default: Option<&SavedVirtualLayout>,
    used_fallback: bool,
    current: &SavedVirtualLayout,
    existing_saved: Option<&SavedVirtualLayout>,
) -> bool {
    if used_fallback {
        return false;
    }
    if existing_saved.is_some_and(|saved| {
        saved.same_geometry(current) && saved.target_identity == current.target_identity
    }) {
        return false;
    }
    if initial_default.is_some_and(|def| def.same_geometry(current)) {
        return false;
    }
    true
}

#[derive(Default)]
struct CaptureGuard {
    last_applied: Option<SavedVirtualLayout>,
    last_saved: Option<SavedVirtualLayout>,
    initial_default: Option<SavedVirtualLayout>,
    waiting_for_initial_default: bool,
    suppress_until: Option<Instant>,
    fallback_active: bool,
    fallback_rect: Option<RectI32>,
}

impl CaptureGuard {
    fn begin_activation(&mut self, expected: Option<SavedVirtualLayout>, now: Instant) {
        self.waiting_for_initial_default = expected.is_none();
        self.initial_default = None;
        self.last_applied = expected;
        self.suppress_until = Some(now + SUPPRESS_WINDOW);
        self.fallback_active = false;
        self.fallback_rect = None;
    }

    fn note_initial_default(&mut self, observed: Option<SavedVirtualLayout>) {
        if self.waiting_for_initial_default {
            self.waiting_for_initial_default = false;
            self.initial_default = observed.clone();
            if self.last_applied.is_none() {
                self.last_applied = observed;
            }
        }
    }

    fn note_fallback(&mut self, active_rect: Option<RectI32>, now: Instant) {
        self.waiting_for_initial_default = false;
        self.initial_default = None;
        self.fallback_active = true;
        self.fallback_rect = active_rect;
        self.suppress_until = Some(now + SUPPRESS_WINDOW);
    }

    fn end_activation(&mut self) {
        self.last_applied = None;
        self.initial_default = None;
        self.waiting_for_initial_default = false;
        self.suppress_until = None;
        self.fallback_active = false;
        self.fallback_rect = None;
    }

    fn should_save_event(
        &mut self,
        extend_active: bool,
        observed: &SavedVirtualLayout,
        now: Instant,
    ) -> bool {
        if !extend_active {
            return false;
        }
        // Never overwrite saved preferences with the fallback position itself.
        if self.fallback_active {
            let observed_rect = RectI32 {
                x: observed.abs_x,
                y: observed.abs_y,
                w: observed.width as i32,
                h: observed.height as i32,
            };
            if self.fallback_rect == Some(observed_rect) {
                return false;
            }
            // User explicitly moved away from the fallback position; clear fallback suppression.
            self.fallback_active = false;
            self.fallback_rect = None;
        }
        // On first-ever launch (no saved layout), keep suppressing unmoved default-right
        // even if the initial WM_DISPLAYCHANGE arrives after SUPPRESS_WINDOW.
        // Once the user moves it elsewhere, clear initial_default so returning to right later IS saved.
        if let Some(def) = self.initial_default.as_ref() {
            if def.same_geometry(observed) {
                return false;
            }
            self.initial_default = None;
        }
        if self.last_saved.as_ref().is_some_and(|saved| {
            saved.same_geometry(observed) && saved.target_identity == observed.target_identity
        }) {
            return false;
        }
        if self.suppress_until.is_some_and(|until| now < until) {
            match self.last_applied.as_ref() {
                Some(applied) if applied.same_geometry(observed) => return false,
                None => return false,
                _ => {}
            }
        }
        self.last_saved = Some(observed.clone());
        true
    }
}

pub(super) fn atomic_write_bytes(dest: &Path, bytes: &[u8]) -> Result<()> {
    let parent = dest.parent().ok_or("settings path missing parent")?;
    fs::create_dir_all(parent)?;
    let tmp = parent.join(format!("settings.{}.tmp", std::process::id()));
    let write_result = (|| -> Result<()> {
        let mut file = fs::File::create(&tmp)?;
        file.write_all(bytes)?;
        file.flush()?;
        file.sync_all()?;
        drop(file);
        replace_file_atomic(&tmp, dest)?;
        Ok(())
    })();
    if write_result.is_err() {
        let _ = fs::remove_file(&tmp);
    }
    write_result
}

#[cfg(windows)]
fn replace_file_atomic(tmp: &Path, dest: &Path) -> Result<()> {
    use std::os::windows::ffi::OsStrExt;
    use windows_sys::Win32::Storage::FileSystem::{
        MOVEFILE_REPLACE_EXISTING, MOVEFILE_WRITE_THROUGH, MoveFileExW,
    };
    let tmp_w: Vec<u16> = tmp.as_os_str().encode_wide().chain([0]).collect();
    let dest_w: Vec<u16> = dest.as_os_str().encode_wide().chain([0]).collect();
    if unsafe {
        MoveFileExW(
            tmp_w.as_ptr(),
            dest_w.as_ptr(),
            MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH,
        )
    } == 0
    {
        return Err(io::Error::last_os_error().into());
    }
    Ok(())
}

#[cfg(not(windows))]
fn replace_file_atomic(tmp: &Path, dest: &Path) -> Result<()> {
    fs::rename(tmp, dest)?;
    Ok(())
}

pub(super) fn read_settings_object(path: &Path) -> Result<Value> {
    let bytes = match fs::read(path) {
        Ok(bytes) => bytes,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(json!({})),
        Err(e) => return Err(e.into()),
    };
    if bytes.is_empty() {
        return Err("settings.json is empty".into());
    }
    let val: Value = serde_json::from_slice(&bytes)?;
    if !val.is_object() {
        return Err("settings.json root must be a JSON object".into());
    }
    Ok(val)
}

pub(super) fn load_layout_from_path(path: &Path) -> Result<Option<SavedVirtualLayout>> {
    let bytes = match fs::read(path) {
        Ok(bytes) => bytes,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(e.into()),
    };
    parse_layout_from_bytes(&bytes)
}

pub(super) fn save_layout_to_path(path: &Path, layout: &SavedVirtualLayout) -> Result<()> {
    validate_layout(layout)?;
    let _lock = SETTINGS_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let mut root = read_settings_object(path)?;
    root[LAYOUT_SETTINGS_KEY] = serde_json::to_value(layout)?;
    let encoded = serde_json::to_vec_pretty(&root)?;
    atomic_write_bytes(path, &encoded)
}

pub(super) fn save_settings_atomic_to_path(path: &Path, cfg: &mut Value) -> Result<()> {
    if !cfg.is_object() {
        return Err("settings root must be a JSON object".into());
    }
    let _lock = SETTINGS_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    // Preserve the latest valid virtual_display_layout written to disk so
    // stale in-memory UI state or Mirror switches never overwrite it.
    // Fail loudly on transient I/O errors instead of silently clobbering disk state.
    let existing = match fs::read(path) {
        Ok(bytes) => Some(bytes),
        Err(e) if e.kind() == io::ErrorKind::NotFound => None,
        Err(e) => {
            log(&format!(
                "VDD layout: failed to read settings.json before atomic save: {e}"
            ));
            return Err(e.into());
        }
    };
    if let Some(bytes) = existing {
        match parse_layout_from_bytes(&bytes) {
            Ok(Some(saved_layout)) => {
                cfg[LAYOUT_SETTINGS_KEY] = serde_json::to_value(saved_layout)?;
            }
            Ok(None) => {}
            Err(error) => {
                log(&format!(
                    "VDD layout: could not preserve saved layout during settings save: {error}"
                ));
            }
        }
    }
    let encoded = serde_json::to_vec_pretty(cfg)?;
    atomic_write_bytes(path, &encoded)
}

fn parse_layout_from_bytes(bytes: &[u8]) -> Result<Option<SavedVirtualLayout>> {
    if bytes.is_empty() {
        return Err("settings.json is empty".into());
    }
    let root: Value = serde_json::from_slice(bytes)?;
    if !root.is_object() {
        return Err("settings.json root must be a JSON object".into());
    }
    let Some(raw) = root.get(LAYOUT_SETTINGS_KEY) else {
        return Ok(None);
    };
    if raw.is_null() {
        return Ok(None);
    }
    let layout: SavedVirtualLayout = serde_json::from_value(raw.clone())?;
    validate_layout(&layout)?;
    Ok(Some(layout))
}

pub(super) fn settings_path() -> PathBuf {
    config().join("settings.json")
}

pub(super) fn recorded_owner_instance() -> Option<String> {
    let key = RegKey::predef(HKEY_LOCAL_MACHINE)
        .open_subkey(r"SOFTWARE\DeckDisplay")
        .ok()?;
    let value: String = key.get_value("MttVDDDevice").ok()?;
    validate_owner_instance(&value).ok()?;
    Some(value)
}

pub(super) fn load_saved_layout() -> Option<SavedVirtualLayout> {
    match load_layout_from_path(&settings_path()) {
        Ok(layout) => layout,
        Err(error) => {
            log(&format!(
                "VDD layout: ignoring invalid saved layout: {error}"
            ));
            None
        }
    }
}

pub(super) fn save_layout(layout: &SavedVirtualLayout) -> Result<()> {
    save_layout_to_path(&settings_path(), layout)
}

/// Atomically persist `settings.json` while preserving the latest saved
/// `virtual_display_layout` on disk (used by `gui.rs`).
pub fn save_settings_atomic(cfg: &mut Value) -> Result<()> {
    save_settings_atomic_to_path(&settings_path(), cfg)
}

pub(super) fn begin_activation_guard() {
    let saved = load_saved_layout();
    let mut guard = capture_guard().lock().unwrap_or_else(|e| e.into_inner());
    guard.begin_activation(saved, Instant::now());
}

pub(super) fn note_activation_complete(used_fallback: bool) {
    let observed = vdd::current_active_layout().ok().flatten();
    let mut guard = capture_guard().lock().unwrap_or_else(|e| e.into_inner());
    if used_fallback {
        let active_rect = observed.map(|l| RectI32 {
            x: l.abs_x,
            y: l.abs_y,
            w: l.width as i32,
            h: l.height as i32,
        });
        guard.note_fallback(active_rect, Instant::now());
    } else {
        guard.note_initial_default(observed);
        guard.suppress_until = Some(Instant::now() + SUPPRESS_WINDOW);
    }
}

pub(super) fn end_activation_guard() {
    let mut guard = capture_guard().lock().unwrap_or_else(|e| e.into_inner());
    guard.end_activation();
}

/// Event-driven handler for `WM_DISPLAYCHANGE` (0x007E).
///
/// Captures genuine user changes to the owned MttVDD virtual monitor when
/// Extend mode is actively streaming. Safe no-op in Mirror mode, when idle,
/// or for self-triggered restore/activation events.
pub fn on_display_change(extend_stream_active: bool) {
    if !extend_stream_active {
        return;
    }
    let observed = match vdd::current_active_layout() {
        Ok(Some(layout)) => layout,
        Ok(None) => return,
        Err(error) => {
            log(&format!(
                "VDD layout: skipped WM_DISPLAYCHANGE capture: {error}"
            ));
            return;
        }
    };
    let should_save = {
        let mut guard = capture_guard().lock().unwrap_or_else(|e| e.into_inner());
        guard.should_save_event(extend_stream_active, &observed, Instant::now())
    };
    if !should_save {
        return;
    }
    if let Err(error) = save_layout(&observed) {
        log(&format!("VDD layout: failed to save layout: {error}"));
    } else {
        log(&format!(
            "VDD layout: saved {:?} {}x{} rot={}° at ({},{})",
            observed.placement,
            observed.width,
            observed.height,
            observed.rotation_deg,
            observed.abs_x,
            observed.abs_y
        ));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const SAMPLE_ID: &str = r"root\display\0001|0|\\?\DISPLAY#MTT1337#1&15ecd195&0&UID256#{e6f07b5f-ee97-4a90-b076-33f57bf4eaa7}";
    const SAMPLE_OWNER: &str = r"ROOT\DISPLAY\0001";
    const PRIMARY: RectI32 = RectI32 {
        x: 0,
        y: 0,
        w: 2560,
        h: 1440,
    };

    fn sample_layout(virt: RectI32, rotation_deg: u32) -> SavedVirtualLayout {
        SavedVirtualLayout::from_observed(
            SAMPLE_ID.into(),
            Some(SAMPLE_OWNER.into()),
            virt,
            rotation_deg,
            60,
            1,
            Some(PRIMARY),
        )
        .unwrap()
    }

    fn temp_settings_path(tag: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "deckdisplay-display-prefs-{tag}-{}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir.join("settings.json")
    }

    #[test]
    fn topology_model_round_trips_json_and_preserves_fields() {
        let virt = RectI32 {
            x: 640,
            y: 1440,
            w: 1280,
            h: 800,
        };
        let layout = sample_layout(virt, 0);
        assert_eq!(layout.placement, RelativePlacement::Below);
        assert_eq!((layout.offset_x, layout.offset_y), (640, 1440));
        let encoded = serde_json::to_string_pretty(&layout).unwrap();
        let decoded: SavedVirtualLayout = serde_json::from_str(&encoded).unwrap();
        assert_eq!(decoded, layout);
        assert!(validate_layout(&decoded).is_ok());
    }

    #[test]
    fn corrupted_and_partially_written_settings_are_safely_rejected() {
        let path = temp_settings_path("corrupt");
        let dir = path.parent().unwrap().to_path_buf();
        for bad in [
            "",
            "{",
            "[]",
            r#"{"virtual_display_layout":{"schema_version":99}}"#,
            r#"{"virtual_display_layout":{"schema_version":1,"target_identity":"bad","width":1280,"height":800,"rotation_deg":0,"placement":"below","offset_x":0,"offset_y":1440,"refresh_num":60,"refresh_den":1,"abs_x":0,"abs_y":1440}}"#,
            r#"{"virtual_display_layout":{"schema_version":1,"target_identity":"root\\display\\0001|0|\\\\?\\DISPLAY#MTT1337","width":1280,"height":800,"rotation_deg":45,"placement":"below","offset_x":0,"offset_y":1440,"refresh_num":60,"refresh_den":1,"abs_x":0,"abs_y":1440}}"#,
            r#"{"virtual_display_layout":{"schema_version":1,"target_identity":"root\\display\\0001|0|\\\\?\\DISPLAY#MTT1337","width":1280,"height":800,"rotation_deg":0,"placement":"below","offset_x":0,"offset_y":1440,"refresh_num":60,"refresh_den":0,"abs_x":0,"abs_y":1440}}"#,
        ] {
            fs::write(&path, bad).unwrap();
            assert!(load_layout_from_path(&path).is_err(), "accepted: {bad}");
        }
        // Corrupt existing settings.json must NOT be overwritten by save_layout_to_path.
        fs::write(&path, "{partial").unwrap();
        let layout = sample_layout(
            RectI32 {
                x: 640,
                y: 1440,
                w: 1280,
                h: 800,
            },
            0,
        );
        assert!(save_layout_to_path(&path, &layout).is_err());
        assert_eq!(fs::read_to_string(&path).unwrap(), "{partial");
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn restores_bottom_top_left_and_right_placements_accurately() {
        let cases = [
            (
                RelativePlacement::Below,
                RectI32 {
                    x: 640,
                    y: 1440,
                    w: 1280,
                    h: 800,
                },
                (640, 1440),
            ),
            (
                RelativePlacement::Above,
                RectI32 {
                    x: 640,
                    y: -800,
                    w: 1280,
                    h: 800,
                },
                (640, -800),
            ),
            (
                RelativePlacement::Left,
                RectI32 {
                    x: -1280,
                    y: 320,
                    w: 1280,
                    h: 800,
                },
                (-1280, 320),
            ),
            (
                RelativePlacement::Right,
                RectI32 {
                    x: 2560,
                    y: 320,
                    w: 1280,
                    h: 800,
                },
                (2560, 320),
            ),
        ];
        for (expected_placement, virt, expected_pos) in cases {
            let layout = sample_layout(virt, 0);
            assert_eq!(layout.placement, expected_placement);
            let restored = compute_restore_position(&layout, PRIMARY, &[PRIMARY]).unwrap();
            assert_eq!(restored, expected_pos);
        }

        // If primary resolution changes, edge-adjacent placements snap cleanly without gap/overlap.
        let resized_primary = RectI32 {
            x: 0,
            y: 0,
            w: 1920,
            h: 1080,
        };
        let below = sample_layout(
            RectI32 {
                x: 640,
                y: 1440,
                w: 1280,
                h: 800,
            },
            0,
        );
        let pos = compute_restore_position(&below, resized_primary, &[resized_primary]).unwrap();
        assert_eq!(pos.1, resized_primary.bottom());
        let virt_rect = RectI32 {
            x: pos.0,
            y: pos.1,
            w: 1280,
            h: 800,
        };
        assert!(!virt_rect.intersects(resized_primary));
    }

    #[test]
    fn reconnect_restores_last_user_layout_instead_of_default_right() {
        let below = sample_layout(
            RectI32 {
                x: 640,
                y: 1440,
                w: 1280,
                h: 800,
            },
            90,
        );
        let plan = resolve_restore_plan(
            Some(&below),
            SAMPLE_ID,
            Some(SAMPLE_OWNER),
            PRIMARY,
            &[PRIMARY],
        )
        .unwrap();
        assert!(!plan.used_fallback);
        assert_eq!(plan.position, (640, 1440));
        assert_eq!(plan.rotation_deg, 90);
        // Must NOT be default right (2560, 0).
        assert_ne!(plan.position, (2560, 0));
    }

    #[test]
    fn physical_monitors_are_untouched_and_overlap_falls_back_safely() {
        let second_physical = RectI32 {
            x: 2560,
            y: 0,
            w: 1920,
            h: 1080,
        };
        let saved_right = sample_layout(
            RectI32 {
                x: 2560,
                y: 0,
                w: 1280,
                h: 800,
            },
            0,
        );
        // Saved position now collides with a newly attached physical monitor.
        let physical = [PRIMARY, second_physical];
        let plan = resolve_restore_plan(
            Some(&saved_right),
            SAMPLE_ID,
            Some(SAMPLE_OWNER),
            PRIMARY,
            &physical,
        )
        .unwrap();
        assert!(plan.used_fallback);
        let placed = RectI32 {
            x: plan.position.0,
            y: plan.position.1,
            w: plan.width as i32,
            h: plan.height as i32,
        };
        for p in &physical {
            assert!(!placed.intersects(*p));
        }
        let err = compute_restore_position(&saved_right, PRIMARY, &physical)
            .unwrap_err()
            .to_string();
        assert!(err.contains("overlaps an active physical monitor"));
        assert!(err.contains("(2560,0,1280x800)"));
        assert!(err.contains("(2560,0,1920x1080)"));
        // Fallback must NEVER overwrite the user's saved layout on detach.
        assert!(!should_save_on_detach(
            None,
            plan.used_fallback,
            &sample_layout(placed, 0),
            Some(&saved_right)
        ));
    }

    #[test]
    fn zero_multiple_or_ambiguous_mttvdd_targets_fail_safely() {
        assert!(select_owned_target_index(&[], None).is_err());
        assert!(select_owned_target_index(&[None, None], None).is_err());
        assert!(select_owned_target_index(&[Some("a"), Some("b")], None).is_err());
        assert!(select_owned_target_index(&[Some("a"), Some("b")], Some("missing")).is_err());
        assert_eq!(
            select_owned_target_index(&[None, Some("a")], None).unwrap(),
            1
        );
        assert_eq!(
            select_owned_target_index(&[Some("a"), Some("b")], Some("b")).unwrap(),
            1
        );
        // Foreign device / mismatched owner instance must never match saved layout.
        let saved = sample_layout(
            RectI32 {
                x: 640,
                y: 1440,
                w: 1280,
                h: 800,
            },
            0,
        );
        let foreign = r"root\display\0000|0|\\?\DISPLAY#PARSEC#1&abc&0&UID1#{guid}";
        assert!(!identity_matches(&saved, foreign, Some(SAMPLE_OWNER)));
        assert!(!identity_matches(
            &saved,
            SAMPLE_ID,
            Some(r"ROOT\DISPLAY\0099")
        ));
        assert!(identity_matches(&saved, SAMPLE_ID, Some(SAMPLE_OWNER)));
    }

    #[test]
    fn mirror_mode_and_ui_saves_do_not_overwrite_saved_extend_topology() {
        let path = temp_settings_path("mirror");
        let dir = path.parent().unwrap().to_path_buf();
        let below = sample_layout(
            RectI32 {
                x: 640,
                y: 1440,
                w: 1280,
                h: 800,
            },
            0,
        );
        save_layout_to_path(&path, &below).unwrap();

        // Simulate stale GUI config switching to Mirror mode.
        let mut stale_gui_cfg = json!({"virtual_display": false, "language": "ru"});
        save_settings_atomic_to_path(&path, &mut stale_gui_cfg).unwrap();
        let loaded = load_layout_from_path(&path).unwrap().unwrap();
        assert_eq!(loaded, below);

        // WM_DISPLAYCHANGE while in Mirror mode (extend_active = false) must not save.
        let mut guard = CaptureGuard::default();
        let other = sample_layout(
            RectI32 {
                x: 2560,
                y: 0,
                w: 1280,
                h: 800,
            },
            0,
        );
        assert!(!guard.should_save_event(false, &other, Instant::now()));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn capture_guard_prevents_restore_feedback_loop_and_transient_overwrite() {
        let now = Instant::now();
        let saved = sample_layout(
            RectI32 {
                x: 640,
                y: 1440,
                w: 1280,
                h: 800,
            },
            0,
        );
        let default_right = sample_layout(
            RectI32 {
                x: 2560,
                y: 0,
                w: 1280,
                h: 800,
            },
            0,
        );
        let user_moved_top = sample_layout(
            RectI32 {
                x: 640,
                y: -800,
                w: 1280,
                h: 800,
            },
            0,
        );

        let mut guard = CaptureGuard::default();
        guard.begin_activation(Some(saved.clone()), now);
        // Echo event from our own restore -> suppressed.
        assert!(!guard.should_save_event(true, &saved, now + Duration::from_millis(100)));
        // Repeated echo after window expires -> still suppressed vs last_saved once saved.
        assert!(guard.should_save_event(true, &user_moved_top, now + Duration::from_millis(200)));
        assert!(!guard.should_save_event(true, &user_moved_top, now + Duration::from_secs(5)));

        // Fallback mode must suppress saving the fallback rect itself, but allow a user move.
        let mut fb_guard = CaptureGuard::default();
        fb_guard.begin_activation(Some(saved.clone()), now);
        fb_guard.note_fallback(
            Some(RectI32 {
                x: default_right.abs_x,
                y: default_right.abs_y,
                w: default_right.width as i32,
                h: default_right.height as i32,
            }),
            now,
        );
        assert!(!fb_guard.should_save_event(true, &default_right, now + Duration::from_secs(10)));
        assert!(fb_guard.should_save_event(true, &user_moved_top, now + Duration::from_secs(11)));

        // Unmoved default right on initial detach must NOT be persisted as user preference.
        assert!(!should_save_on_detach(
            Some(&default_right),
            false,
            &default_right,
            None
        ));
        assert!(should_save_on_detach(
            Some(&default_right),
            false,
            &user_moved_top,
            None
        ));

        // First-ever launch (no saved layout): initial activation event must NOT persist default right,
        // even if the WM_DISPLAYCHANGE arrives after SUPPRESS_WINDOW.
        let mut fresh = CaptureGuard::default();
        fresh.begin_activation(None, now);
        assert!(!fresh.should_save_event(true, &default_right, now + Duration::from_millis(50)));
        fresh.note_initial_default(Some(default_right.clone()));
        assert!(!fresh.should_save_event(true, &default_right, now + Duration::from_secs(10)));
        // Once the user moves it away, that change saves immediately, and later returning to right saves too.
        assert!(fresh.should_save_event(true, &user_moved_top, now + Duration::from_secs(11)));
        assert!(fresh.should_save_event(true, &default_right, now + Duration::from_secs(12)));
    }

    #[test]
    fn atomic_settings_write_leaves_no_temp_file_and_keeps_other_keys() {
        let path = temp_settings_path("atomic");
        let dir = path.parent().unwrap().to_path_buf();
        let initial = json!({
            "language": "ru",
            "virtual_display": true,
            "auto_connect": true
        });
        fs::write(&path, serde_json::to_vec_pretty(&initial).unwrap()).unwrap();
        let below = sample_layout(
            RectI32 {
                x: 640,
                y: 1440,
                w: 1280,
                h: 800,
            },
            0,
        );
        save_layout_to_path(&path, &below).unwrap();
        let parsed = read_settings_object(&path).unwrap();
        assert_eq!(parsed["language"], "ru");
        assert_eq!(parsed["virtual_display"], true);
        assert_eq!(parsed["auto_connect"], true);
        assert_eq!(load_layout_from_path(&path).unwrap().unwrap(), below);
        let leftovers: Vec<_> = fs::read_dir(&dir)
            .unwrap()
            .filter_map(|e| e.ok())
            .filter(|e| e.file_name().to_string_lossy().ends_with(".tmp"))
            .collect();
        assert!(leftovers.is_empty());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn validates_fractional_refresh_negative_anchor_and_mismatched_owner() {
        // Exact fractional refresh 59.94 Hz passes; 240.9 Hz is rejected.
        let mut frac = sample_layout(
            RectI32 {
                x: -1280,
                y: 0,
                w: 1280,
                h: 800,
            },
            0,
        );
        frac.refresh_num = 59940;
        frac.refresh_den = 1000;
        assert!(validate_layout(&frac).is_ok());

        let mut too_fast = frac.clone();
        too_fast.refresh_num = 240900;
        assert!(validate_layout(&too_fast).is_err());

        // Negative-origin multi-monitor anchor (secondary monitor left of primary)
        let left_anchor = RectI32 {
            x: -1920,
            y: 0,
            w: 1920,
            h: 1080,
        };
        let above_left = SavedVirtualLayout::from_observed(
            SAMPLE_ID.into(),
            Some(SAMPLE_OWNER.into()),
            RectI32 {
                x: -1600,
                y: -800,
                w: 1280,
                h: 800,
            },
            0,
            60,
            1,
            Some(left_anchor),
        )
        .unwrap();
        assert_eq!(above_left.placement, RelativePlacement::Above);
        let pos =
            compute_restore_position(&above_left, left_anchor, &[PRIMARY, left_anchor]).unwrap();
        assert_eq!(pos, (-1600, -800));

        // Unchanged owner matches regardless of case/slashes; mismatched owner falls back safely.
        assert!(identity_matches(
            &above_left,
            SAMPLE_ID,
            Some("root/display/0001")
        ));
        let mismatched = resolve_restore_plan(
            Some(&above_left),
            SAMPLE_ID,
            Some(r"ROOT\DISPLAY\0002"),
            PRIMARY,
            &[PRIMARY],
        )
        .unwrap();
        assert!(mismatched.used_fallback);
        assert_eq!(mismatched.position, (2560, 0));
    }

    #[test]
    fn final_restore_plan_never_overlaps_side_and_bottom_physical_monitors() {
        // Layout matching the 19:01 hard-freeze user log: primary 2560x1440 at (0,0),
        // second physical 1920x1080 at (2560,0), plus a monitor on the left with negative x.
        let second = RectI32 {
            x: 2560,
            y: 0,
            w: 1920,
            h: 1080,
        };
        let left_negative = RectI32 {
            x: -1920,
            y: -200,
            w: 1920,
            h: 1080,
        };
        let physical = [PRIMARY, second, left_negative];
        for placement in [
            RectI32 {
                x: 2560,
                y: 0,
                w: 1280,
                h: 800,
            },
            RectI32 {
                x: -1920,
                y: -200,
                w: 1280,
                h: 800,
            },
        ] {
            let saved = sample_layout(placement, 0);
            let plan = resolve_restore_plan(
                Some(&saved),
                SAMPLE_ID,
                Some(SAMPLE_OWNER),
                PRIMARY,
                &physical,
            )
            .unwrap();
            let candidate = RectI32 {
                x: plan.position.0,
                y: plan.position.1,
                w: plan.width as i32,
                h: plan.height as i32,
            };
            for p in &physical {
                assert!(
                    !candidate.intersects(*p),
                    "candidate {candidate:?} overlaps {p:?}"
                );
            }
            assert!(plan.used_fallback);
        }
        // Even an out-of-bounds plan is pushed clear of every physical monitor.
        let guard = enforce_non_overlapping_plan(
            RestorePlan {
                position: (MIN_COORD - 100, 0),
                width: 1280,
                height: 800,
                rotation_deg: 0,
                refresh_num: 60,
                refresh_den: 1,
                used_fallback: false,
            },
            &physical,
        )
        .unwrap();
        assert!(guard.used_fallback);
        assert!(guard.position.0 >= second.right());
    }
}
