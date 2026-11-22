use objc2_core_graphics::CGError;

use super::app::pid_t;
use crate::sys::cg_ok;

pub struct ProcessInfo {
    pub is_xpc: bool,
}

impl ProcessInfo {
    pub fn for_pid(pid: pid_t) -> Result<Self, CGError> {
        let psn = ProcessSerialNumber::for_pid(pid)?;

        let mut info = ProcessInfoRec::default();
        info.processInfoLength = size_of::<ProcessInfoRec>() as _;
        cg_ok(unsafe { GetProcessInformation(&psn, &mut info) })?;

        Ok(Self {
            is_xpc: info.processType.to_be_bytes() == *b"XPC!",
        })
    }
}

type FourCharCode = u32;
type OSType = FourCharCode;

#[allow(dead_code)]
#[allow(non_snake_case)]
#[repr(C, packed(2))]
#[derive(Default)]
struct ProcessInfoRec {
    processInfoLength: u32,
    processName: *const u8,
    processNumber: ProcessSerialNumber,
    processType: u32,
    processSignature: OSType,
    processMode: u32,
    processLocation: *const u8,
    processSize: u32,
    processFreeMem: u32,
    processLauncher: ProcessSerialNumber,
    processLaunchDate: u32,
    processActiveTime: u32,
    processAppRef: *const u8,
}
const _: () = if size_of::<ProcessInfoRec>() != 72 {
    panic!("unexpected size")
};

#[repr(C)]
#[derive(Default)]
pub struct ProcessSerialNumber {
    high: u32,
    low: u32,
}

impl ProcessSerialNumber {
    pub(super) fn for_pid(pid: pid_t) -> Result<Self, CGError> {
        let mut psn = ProcessSerialNumber::default();
        cg_ok(unsafe { GetProcessForPID(pid, &mut psn) })?;
        Ok(psn)
    }
}

#[link(name = "ApplicationServices", kind = "framework")]
unsafe extern "C" {
    // Deprecated in macOS 10.9.
    fn GetProcessForPID(pid: pid_t, psn: *mut ProcessSerialNumber) -> CGError;

    // Deprecated in macOS 10.9.
    fn GetProcessInformation(psn: *const ProcessSerialNumber, info: *mut ProcessInfoRec)
    -> CGError;
}

/// When `pid` started, by the wall clock.
///
/// From the kernel rather than `NSRunningApplication.launchDate`, which is
/// missing for an app that did not launch through LaunchServices. Electron's
/// own relaunch after an update, the way Claude restarts itself, is one.
pub fn start_time(pid: pid_t) -> Option<std::time::SystemTime> {
    use nix::libc;

    let mut info = std::mem::MaybeUninit::<libc::proc_bsdinfo>::zeroed();
    let size = size_of::<libc::proc_bsdinfo>() as libc::c_int;
    let written = unsafe {
        libc::proc_pidinfo(pid, libc::PROC_PIDTBSDINFO, 0, info.as_mut_ptr().cast(), size)
    };
    if written != size {
        return None;
    }
    let info = unsafe { info.assume_init() };
    std::time::UNIX_EPOCH.checked_add(std::time::Duration::new(
        info.pbi_start_tvsec,
        u32::try_from(info.pbi_start_tvusec.saturating_mul(1000)).unwrap_or(0),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn this_process_started_in_the_recent_past() {
        let started = start_time(std::process::id() as pid_t).expect("own start time");
        let age = std::time::SystemTime::now().duration_since(started).expect("not in the future");
        assert!(age < std::time::Duration::from_secs(600), "{age:?}");
    }

    #[test]
    fn a_process_that_does_not_exist_has_no_start_time() {
        assert_eq!(start_time(-1), None);
    }
}
