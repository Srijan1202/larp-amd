//! The title's `Sleep`, passed to the host with the call's place in the
//! title noted for the frame's waits (`larp_gpu::framewaits`): its
//! polls sleep where its render thread ends a frame and where one of its
//! pools has run out, and only the place tells those apart.
#![allow(non_snake_case)]

use crate::{HleModule, hle_export, runtime};

/// `Sleep(ms)`: the return address is the place, and it is on the stack
/// only here, before any frame of ours.
#[unsafe(naked)]
extern "system" fn Sleep(_ms: u32) {
    core::arch::naked_asm!("mov rdx, [rsp]", "jmp {from}", from = sym sleep_from)
}

/// `Sleep(ms)` called from `caller`.
extern "system" fn sleep_from(ms: u32, caller: usize) {
    // An offset past the image's end is a caller above the title, and
    // reads as one.
    let place = runtime::main_image().and_then(|base| caller.checked_sub(base)).unwrap_or(0);
    let ms = sleep_cap().map_or(ms, |cap| cap.apply(place, ms));
    // SAFETY: plain wait.
    larp_gpu::framewaits::title_sleep(place, ms, || unsafe { windows_sys::Win32::System::Threading::Sleep(ms) });
}

/// An experiment for machines whose frame the title's own sleeps lengthen
/// (`LARP_SLEEP_CAP`): a `Sleep(ms)` of the title's of 2 ms or more sleeps
/// at most `cap` ms. `LARP_SLEEP_CAP=<cap>` caps such sleeps at every place;
/// `LARP_SLEEP_CAP=<cap>:<place>,<place>` only at those places, as the
/// card-times report prints them (`+0x3da3da9`, the return address's offset
/// in the title). `Sleep(0)` and `Sleep(1)`, the title's polls, are never
/// changed. Unset or unreadable: every sleep as the title asks.
struct SleepCap {
    cap: u32,
    /// Empty: every place.
    places: Vec<usize>,
}

impl SleepCap {
    fn parse(text: &str) -> Option<SleepCap> {
        let (cap, places) = match text.split_once(':') {
            Some((cap, places)) => (cap, places),
            None => (text, ""),
        };
        let cap = cap.trim().parse().ok()?;
        let places = places
            .split(',')
            .map(str::trim)
            .filter(|p| !p.is_empty())
            .map(|p| usize::from_str_radix(p.trim_start_matches('+').trim_start_matches("0x"), 16).ok())
            .collect::<Option<Vec<_>>>()?;
        Some(SleepCap { cap, places })
    }

    fn apply(&self, place: usize, ms: u32) -> u32 {
        if ms < 2 || ms <= self.cap || !(self.places.is_empty() || self.places.contains(&place)) {
            return ms;
        }
        static SAID: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);
        if !SAID.swap(true, std::sync::atomic::Ordering::Relaxed) {
            tracing::info!(cap = self.cap, place = format!("+{place:#x}"), asked = ms, "title sleeps: capped (LARP_SLEEP_CAP; said once)");
        }
        self.cap
    }
}

fn sleep_cap() -> Option<&'static SleepCap> {
    static CAP: std::sync::OnceLock<Option<SleepCap>> = std::sync::OnceLock::new();
    CAP.get_or_init(|| {
        let text = std::env::var("LARP_SLEEP_CAP").ok().filter(|t| !t.trim().is_empty())?;
        let cap = SleepCap::parse(&text);
        match &cap {
            Some(c) => tracing::info!(cap = c.cap, places = c.places.len(), "title sleeps: LARP_SLEEP_CAP is on"),
            None => tracing::warn!(value = %text, "title sleeps: LARP_SLEEP_CAP not understood (as 2 or 2:+0x3da3da9,+0x25a595c); sleeps as asked"),
        }
        cap
    })
    .as_ref()
}

#[cfg(test)]
mod tests {
    use super::SleepCap;

    #[test]
    fn caps_only_long_sleeps_at_listed_places() {
        let all = SleepCap::parse("2").unwrap();
        assert_eq!(all.apply(0x10, 16), 2);
        assert_eq!(all.apply(0x10, 1), 1);
        assert_eq!(all.apply(0x10, 0), 0);
        let some = SleepCap::parse("1:+0x3da3da9, 25a595c").unwrap();
        assert_eq!(some.places, vec![0x3da3da9, 0x25a595c]);
        assert_eq!(some.apply(0x3da3da9, 16), 1);
        assert_eq!(some.apply(0x25a595c, 14), 1);
        assert_eq!(some.apply(0x21b70a5, 33), 33);
        assert!(SleepCap::parse("x").is_none());
        assert!(SleepCap::parse("2:zz").is_none());
    }
}

pub(crate) fn module() -> HleModule {
    HleModule {
        name: "waits",
        dlls: &["kernel32.dll", "kernelbase.dll", "api-ms-win-core-synch-*"],
        exports: vec![hle_export!(Sleep)],
    }
}
