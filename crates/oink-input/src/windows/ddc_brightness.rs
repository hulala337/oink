//! Asynchronous DDC/CI external monitor brightness control via dynamically loaded `dxva2.dll`.
//! Runs strictly on a dedicated background worker so I2C monitor latency (~40ms) never blocks
//! input hooks, routing, or UI threads. Safe on Windows Server 2019 (Build 17763+).

use std::ffi::c_void;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{OnceLock, mpsc};
use std::time::{Duration, Instant};

use windows::Win32::Foundation::{HANDLE, POINT};
use windows::Win32::Graphics::Gdi::{HMONITOR, MONITOR_DEFAULTTOPRIMARY, MonitorFromPoint};
use windows::Win32::System::LibraryLoader::{GetProcAddress, LOAD_LIBRARY_SEARCH_SYSTEM32, LoadLibraryExW};
use windows::Win32::UI::WindowsAndMessaging::GetCursorPos;
use windows::core::{s, w};

static DDC_ENABLED: AtomicBool = AtomicBool::new(true);

pub(crate) fn set_enabled(enabled: bool) {
    DDC_ENABLED.store(enabled, Ordering::Release);
}

pub(crate) fn is_enabled() -> bool {
    DDC_ENABLED.load(Ordering::Acquire)
}

#[repr(C)]
struct PhysicalMonitor {
    handle: HANDLE,
    description: [u16; 128],
}

type GetNumFn = unsafe extern "system" fn(HMONITOR, *mut u32) -> i32;
type GetMonitorsFn = unsafe extern "system" fn(HMONITOR, u32, *mut PhysicalMonitor) -> i32;
type GetBrightnessFn = unsafe extern "system" fn(HANDLE, *mut u32, *mut u32, *mut u32) -> i32;
type SetBrightnessFn = unsafe extern "system" fn(HANDLE, u32) -> i32;
type DestroyMonitorsFn = unsafe extern "system" fn(u32, *const PhysicalMonitor) -> i32;

struct Dxva2Api {
    get_num: GetNumFn,
    get_monitors: GetMonitorsFn,
    get_brightness: GetBrightnessFn,
    set_brightness: SetBrightnessFn,
    destroy_monitors: DestroyMonitorsFn,
}

fn load_dxva2() -> Option<&'static Dxva2Api> {
    static API: OnceLock<Option<Dxva2Api>> = OnceLock::new();
    API.get_or_init(|| {
        // SAFETY: System32-only load of dxva2.dll; retained for process lifetime.
        unsafe {
            let module = LoadLibraryExW(w!("dxva2.dll"), None, LOAD_LIBRARY_SEARCH_SYSTEM32).ok()?;
            let get_num = GetProcAddress(module, s!("GetNumberOfPhysicalMonitorsFromHMONITOR"))?;
            let get_monitors = GetProcAddress(module, s!("GetPhysicalMonitorsFromHMONITOR"))?;
            let get_brightness = GetProcAddress(module, s!("GetMonitorBrightness"))?;
            let set_brightness = GetProcAddress(module, s!("SetMonitorBrightness"))?;
            let destroy_monitors = GetProcAddress(module, s!("DestroyPhysicalMonitors"))?;
            Some(Dxva2Api {
                get_num: std::mem::transmute::<unsafe extern "system" fn() -> isize, GetNumFn>(get_num),
                get_monitors: std::mem::transmute::<unsafe extern "system" fn() -> isize, GetMonitorsFn>(get_monitors),
                get_brightness: std::mem::transmute::<unsafe extern "system" fn() -> isize, GetBrightnessFn>(
                    get_brightness,
                ),
                set_brightness: std::mem::transmute::<unsafe extern "system" fn() -> isize, SetBrightnessFn>(
                    set_brightness,
                ),
                destroy_monitors: std::mem::transmute::<unsafe extern "system" fn() -> isize, DestroyMonitorsFn>(
                    destroy_monitors,
                ),
            })
        }
    })
    .as_ref()
}

/// Queue a relative brightness percentage step (e.g. `+8` or `-8`) without blocking.
pub(crate) fn adjust_step(delta_percent: i8) {
    if !is_enabled() || delta_percent == 0 {
        return;
    }
    static WORKER: OnceLock<Option<mpsc::Sender<i32>>> = OnceLock::new();
    let sender = WORKER.get_or_init(|| {
        let (tx, rx) = mpsc::channel::<i32>();
        std::thread::Builder::new()
            .name("oink-ddc-brightness".into())
            .spawn(move || worker_loop(rx))
            .ok()
            .map(|_| tx)
    });
    if let Some(tx) = sender {
        let _ = tx.send(i32::from(delta_percent));
    }
}

fn worker_loop(rx: mpsc::Receiver<i32>) {
    let mut cached: Option<(*mut c_void, u32, u32, u32, Instant)> = None;
    while let Ok(first) = rx.recv() {
        // Coalesce bursts from key repeats or rapid shortcut presses into one DDC/CI write.
        let mut total_delta = first;
        while let Ok(more) = rx.try_recv() {
            total_delta = total_delta.saturating_add(more);
        }
        if total_delta != 0 {
            apply_delta(total_delta.clamp(-100, 100), &mut cached);
        }
    }
}

fn apply_delta(delta_percent: i32, cached: &mut Option<(*mut c_void, u32, u32, u32, Instant)>) {
    let Some(api) = load_dxva2() else {
        tracing::debug!("dxva2.dll unavailable; skipping DDC/CI brightness adjustment");
        return;
    };
    let mut pt = POINT::default();
    // SAFETY: Stack POINT pointer; fallback to (0, 0) primary monitor if cursor desktop unavailable.
    let hmon = unsafe {
        if GetCursorPos(&mut pt).is_err() {
            pt = POINT { x: 0, y: 0 };
        }
        MonitorFromPoint(pt, MONITOR_DEFAULTTOPRIMARY)
    };
    if hmon.0.is_null() {
        return;
    }
    let mut count: u32 = 0;
    // SAFETY: Valid HMONITOR and stack u32 output.
    if unsafe { (api.get_num)(hmon, &mut count) } == 0 || count == 0 {
        return;
    }
    let cap = count.min(8) as usize;
    let mut monitors: Vec<PhysicalMonitor> = (0..cap)
        .map(|_| PhysicalMonitor {
            handle: HANDLE::default(),
            description: [0u16; 128],
        })
        .collect();
    // SAFETY: Buffer matches `cap` count; handles released via DestroyPhysicalMonitors below.
    if unsafe { (api.get_monitors)(hmon, cap as u32, monitors.as_mut_ptr()) } == 0 {
        return;
    }
    for mon in &monitors {
        let mut min_b: u32 = 0;
        let mut cur_b: u32 = 0;
        let mut max_b: u32 = 0;
        let have_bounds = if let Some((last_mon, c_min, c_cur, c_max, at)) = *cached
            && last_mon == hmon.0
            && at.elapsed() < Duration::from_secs(2)
        {
            min_b = c_min;
            cur_b = c_cur;
            max_b = c_max;
            true
        } else {
            // SAFETY: Valid physical monitor handle from GetPhysicalMonitorsFromHMONITOR.
            unsafe { (api.get_brightness)(mon.handle, &mut min_b, &mut cur_b, &mut max_b) != 0 }
        };
        if have_bounds && max_b > min_b {
            let span = (max_b - min_b) as i64;
            let step = ((span * i64::from(delta_percent)).abs().max(span / 100).max(1))
                * i64::from(delta_percent.signum())
                / 100;
            let effective_step = if step == 0 {
                i64::from(delta_percent.signum())
            } else {
                step
            };
            let target = (i64::from(cur_b) + effective_step).clamp(i64::from(min_b), i64::from(max_b)) as u32;
            if target != cur_b {
                // SAFETY: Valid physical monitor handle and clamped brightness within [min_b, max_b].
                if unsafe { (api.set_brightness)(mon.handle, target) } != 0 {
                    *cached = Some((hmon.0, min_b, target, max_b, Instant::now()));
                }
            }
        } else {
            tracing::debug!("monitor does not report DDC/CI brightness VCP");
        }
    }
    // SAFETY: Matches successful GetPhysicalMonitorsFromHMONITOR call above.
    unsafe {
        let _ = (api.destroy_monitors)(cap as u32, monitors.as_ptr());
    }
}
