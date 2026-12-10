"""Where the threads are: a profile from LARP_STACKS samples.

LARP_STACKS=<s>,<s>,... makes larp print every thread's stack (module+rva per
frame) at those seconds, to stderr (the launcher's logs\\play.log.err). Taken
every 0.25 s for a minute, the samples are a sampling profile. This reads them
and prints, per thread group (threads named alike, numbers stripped):

- samples, and the share whose innermost frame is a wait in the kernel;
- the innermost frames (module+function) most seen;
- the first frame outside Windows' own modules, which names what called the
  wait or the work.

larp.exe frames are named with its PDB through dbghelp; other modules by their
nearest export where dbghelp finds one.

    python -I tools\\perf\\stack-profile.py D:\\games\\CNF-Larp-AMD\\logs\\play.log.err [larp.exe path] [--top N]
"""
import collections
import ctypes
import ctypes.wintypes as wt
import os
import re
import sys

SYSTEM = {"ntdll.dll", "kernelbase.dll", "kernel32.dll", "win32u.dll", "user32.dll", "ucrtbase.dll", "msvcrt.dll"}
WAIT = re.compile(r"(Wait|Delay|Sleep|Remove|Yield|AlpcSend|ReadFile|DeviceIoControl|Signal)", re.I)


class SymbolInfo(ctypes.Structure):
    _fields_ = [
        ("SizeOfStruct", wt.ULONG), ("TypeIndex", wt.ULONG), ("Reserved", ctypes.c_uint64 * 2),
        ("Index", wt.ULONG), ("Size", wt.ULONG), ("ModBase", ctypes.c_uint64), ("Flags", wt.ULONG),
        ("Value", ctypes.c_uint64), ("Address", ctypes.c_uint64), ("Register", wt.ULONG), ("Scope", wt.ULONG),
        ("Tag", wt.ULONG), ("NameLen", wt.ULONG), ("MaxNameLen", wt.ULONG), ("Name", ctypes.c_char * 512),
    ]


class Symbols:
    """module+rva -> module!function, through dbghelp over the files on disk."""

    def __init__(self, larp_exe):
        self.dbg = ctypes.WinDLL("dbghelp.dll")
        self.dbg.SymLoadModuleEx.restype = ctypes.c_uint64
        self.dbg.SymLoadModuleEx.argtypes = [wt.HANDLE, wt.HANDLE, ctypes.c_char_p, ctypes.c_char_p,
                                             ctypes.c_uint64, wt.DWORD, ctypes.c_void_p, wt.DWORD]
        self.dbg.SymFromAddr.argtypes = [wt.HANDLE, ctypes.c_uint64, ctypes.POINTER(ctypes.c_uint64),
                                         ctypes.POINTER(SymbolInfo)]
        self.dbg.SymInitialize.argtypes = [wt.HANDLE, ctypes.c_char_p, wt.BOOL]
        self.dbg.SymSetOptions.argtypes = [wt.DWORD]
        self.proc = wt.HANDLE(0x5157)  # any unique value: no live process is read
        # Undecorated names, symbols loaded at once (deferred loads came back
        # empty), no prompts.
        self.dbg.SymSetOptions(0x2 | 0x10 | 0x200)
        # The exe's folder, then the build folders (the PDB stays where it
        # was built when the exe is copied into the runner).
        here = os.path.dirname(os.path.abspath(__file__))
        repo = os.path.dirname(os.path.dirname(here))
        dirs = [os.path.dirname(os.path.abspath(larp_exe))] + [
            os.path.join(repo, t, "release") for t in ("target-native", "target", "target-tracy")]
        search = ";".join(d for d in dirs if os.path.isdir(d)).encode()
        self.dbg.SymInitialize(self.proc, search, False)
        self.bases = {}
        self.next_base = 0x1000_0000
        self.paths = {"larp.exe": larp_exe}
        sysdir = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
        self.sysdir = sysdir
        self.cache = {}

    def base(self, module):
        key = module.lower()
        if key in self.bases:
            return self.bases[key]
        path = self.paths.get(key) or self.paths.get(module)
        if path is None:
            cand = os.path.join(self.sysdir, module)
            path = cand if os.path.exists(cand) else None
        b = 0
        if path:
            b = self.dbg.SymLoadModuleEx(self.proc, None, path.encode(), None, self.next_base, 0, None, 0)
            self.next_base += 0x1000_0000
        self.bases[key] = b
        return b

    def name(self, frame):
        if frame in self.cache:
            return self.cache[frame]
        m = re.match(r"(.+)\+0x([0-9a-f]+)$", frame, re.I)
        out = frame
        if m:
            module, rva = m.group(1), int(m.group(2), 16)
            b = self.base(module)
            if b:
                info = SymbolInfo()
                info.SizeOfStruct = 88
                info.MaxNameLen = 500
                disp = ctypes.c_uint64(0)
                if self.dbg.SymFromAddr(self.proc, b + rva, ctypes.byref(disp), ctypes.byref(info)):
                    out = f"{module}!{info.Name.decode(errors='replace')}"
        self.cache[frame] = out
        return out


def samples(path):
    """Yields (thread name, thread id, [frames]) per thread per dump."""
    head = re.compile(r'^\s+thread (\d+) "(.*)" start (\S+)')
    frame = re.compile(r"^\s+#\d+\s+(\S+)")
    cur = None
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            h = head.match(line)
            if h:
                if cur:
                    yield cur
                name = h.group(2) or ("start " + h.group(3))
                cur = (name, int(h.group(1)), [])
                continue
            fr = frame.match(line)
            if fr and cur:
                cur[2].append(fr.group(1))
            elif line.startswith("larp: stacks of") and cur:
                yield cur
                cur = None
    if cur:
        yield cur


def module_of(frame):
    return frame.split("+", 1)[0].lower() if "+" in frame else "(no module)"


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    top = 8
    if "--top" in sys.argv:
        top = int(sys.argv[sys.argv.index("--top") + 1])
    err = args[0]
    larp = args[1] if len(args) > 1 else os.path.join(os.path.dirname(os.path.dirname(err)), "bin", "larp.exe")
    sym = Symbols(larp)
    groups = collections.defaultdict(lambda: {"n": 0, "wait": 0, "leaf": collections.Counter(),
                                              "own": collections.Counter(), "ids": set()})
    dumps = 0
    for name, tid, frames in samples(err):
        if not frames:
            continue
        g = groups[re.sub(r"\d+", "#", name)]
        g["n"] += 1
        g["ids"].add(tid)
        leaf = sym.name(frames[0])
        waiting = module_of(frames[0]) in SYSTEM and WAIT.search(leaf) is not None
        g["wait"] += waiting
        g["leaf"][leaf] += 1
        own = next((f for f in frames if module_of(f) not in SYSTEM), frames[-1])
        g["own"][("wait in " if waiting else "") + sym.name(own)] += 1
    with open(err, encoding="utf-8", errors="replace") as f:
        dumps = sum(1 for line in f if line.startswith("larp: stacks of"))
    print(f"{dumps} dumps")
    for name, g in sorted(groups.items(), key=lambda kv: -(kv[1]["n"] - kv[1]["wait"])):
        n = g["n"]
        run = n - g["wait"]
        print(f"\n== {name}: {len(g['ids'])} threads, {n} samples, running {100 * run / n:.0f}% "
              f"({run / max(dumps, 1):.2f} threads on average)")
        print("   innermost: " + "; ".join(f"{100 * c / n:.0f}% {k}" for k, c in g["leaf"].most_common(top)))
        print("   caller outside Windows: " + "; ".join(f"{100 * c / n:.0f}% {k}" for k, c in g["own"].most_common(top)))


if __name__ == "__main__":
    main()
