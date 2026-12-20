"""Unattended Project64 replay harness for DK64 Randomizer crash repros.

The harness keeps a private copy of Project64 (it never touches the installed copy or a
running instance) and swaps in the plugins from pj64_plugins/: a scripted controller and
headless video/audio. A run stages a savestate as save slot 0, boots the ROM, lets the plugin
load that state, and plays the input script against it. The script can ask Project64 to write
savestates at exact controller polls. Those files are analysed offline with dk64_snapshot.py;
nothing reads or writes the emulator's memory while it runs.

    python pj64_repro.py setup
    python pj64_repro.py run --rom ROM --state STATE --script attic.txt --name try1
    python pj64_repro.py analyze runs/try1/*.pj*.zip

Script lines use the plugin grammar (see pj64_plugins/scripted_input.c) and are relative to
the loaded savestate (epoch 1), or to power-on without --state (see ta_crash_from_boot.txt,
the Tag Anywhere crash repro). For example:

    0   buttons none
    10  buttons A          # jump
    14  buttons none
    20  buttons Z          # slam
    22  buttons none
    30  slot 1
    30  savestate
    300 exit
"""

import argparse
import configparser
import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path

import dk64_snapshot
from pj64_state import load_state

TESTS_DIR = Path(__file__).resolve().parent
PLUGIN_DIR = TESTS_DIR / "pj64_plugins"
INPUT_DLL = PLUGIN_DIR / "bin" / "scripted_input.dll"
VIDEO_DLL = PLUGIN_DIR / "bin" / "headless_video.dll"
AUDIO_DLL = PLUGIN_DIR / "bin" / "headless_audio.dll"
HEADLESS_GFX = r"GFX\headless_video.dll"
PJ64_INSTALL = Path(os.environ.get("PJ64_INSTALL", r"C:\Program Files (x86)\Project64 3.0"))
WORK_DIR = Path(os.environ.get("DK64_REPRO_WORK", Path.home() / "dk64-ta-repro"))
PJ64_DIR = WORK_DIR / "pj64"
RUNS_DIR = WORK_DIR / "runs"

WM_COMMAND = 0x0111
ID_FILE_EXIT = 4007
ID_SYSTEM_LIMITFPS = 4155
ID_SYSTEM_SAVE = 4159
ID_CURRENT_SAVE_10 = 4173  # reserved for the harness' own last-resort snapshot; scripts use slots 1-9

LOG_CMD = re.compile(r"^cmd e=(\d+) p=(\d+) (\w+)(?: (\S+))?.* ok=(\d)")
LOG_POLL = re.compile(r"^poll e=(\d+) p=(\d+) ")


# ---------------------------------------------------------------- private Project64 copy


def _read_cfg(path: Path) -> configparser.ConfigParser:
    cfg = configparser.ConfigParser(interpolation=None, strict=False)
    cfg.optionxform = str
    if path.is_file():
        cfg.read(path, encoding="utf-8")
    return cfg


def build_plugins() -> None:
    """Build the pj64_plugins DLLs with build.bat if any of them is missing."""
    if not all(dll.is_file() for dll in (INPUT_DLL, VIDEO_DLL, AUDIO_DLL)):
        subprocess.run(["cmd", "/c", str(PLUGIN_DIR / "build.bat")], cwd=PLUGIN_DIR, check=True)


def setup(force: bool = False, gfx: str = HEADLESS_GFX) -> Path:
    r"""Create or refresh the private Project64 copy used by every run.

    The default video and audio plugins need no display or sound device, so runs work without a
    connected desktop session; pass gfx=r"GFX\GLideN64\GLideN64.dll" to render (and take
    screenshots) instead.
    """
    if force and PJ64_DIR.exists():
        shutil.rmtree(PJ64_DIR)
    if not (PJ64_DIR / "Project64.exe").is_file():
        shutil.copytree(PJ64_INSTALL, PJ64_DIR, ignore=shutil.ignore_patterns("Save", "Logs", "Screenshots", "unins*"))
    for sub in ("Save", "Logs", "Screenshots"):
        (PJ64_DIR / sub).mkdir(exist_ok=True)
    build_plugins()
    shutil.copy2(INPUT_DLL, PJ64_DIR / "Plugin" / "Input" / INPUT_DLL.name)
    shutil.copy2(VIDEO_DLL, PJ64_DIR / "Plugin" / "GFX" / VIDEO_DLL.name)
    shutil.copy2(AUDIO_DLL, PJ64_DIR / "Plugin" / "Audio" / AUDIO_DLL.name)

    cfg_path = PJ64_DIR / "Config" / "Project64.cfg"
    cfg = _read_cfg(cfg_path)
    for section in ("Plugin", "Settings"):
        if not cfg.has_section(section):
            cfg.add_section(section)
    cfg["Plugin"]["Controller Dll"] = r"Input\scripted_input.dll"
    cfg["Plugin"].pop("Controller Dll Ver", None)
    cfg["Plugin"]["Graphics Dll"] = gfx
    cfg["Plugin"].pop("Graphics Dll Ver", None)
    cfg["Plugin"]["Audio Dll"] = rf"Audio\{AUDIO_DLL.name}"
    cfg["Plugin"].pop("Audio Dll Ver", None)
    cfg["Settings"]["Auto Sleep"] = "0"  # keep emulating while the window is in the background
    # Without this, startup offers to terminate any other running Project64.exe (e.g. the user's).
    cfg["Settings"]["Check Running"] = "0"
    cfg.remove_section("Recent File")
    with cfg_path.open("w", encoding="utf-8") as fh:
        cfg.write(fh, space_around_delimiters=False)
    return PJ64_DIR


# ---------------------------------------------------------------- ROM / save naming


@dataclass(frozen=True)
class RomInfo:
    """A ROM's path and the names Project64 uses for its save files."""

    path: Path
    internal_name: str
    good_name: str
    md5: str

    @property
    def save_dir(self) -> Path:
        """Return the private Project64 save directory for this ROM."""
        return PJ64_DIR / "Save" / f"{self.internal_name}-{self.md5}"

    def slot_file(self, slot: int) -> Path:
        """Return the savestate ZIP path Project64 uses for a save slot."""
        return self.save_dir / f"{self.good_name}.pj{slot or ''}.zip"


def _rdb_good_name(section: str) -> str | None:
    """Look up "Good Name" for a ROM section in Project64.rdb (which has a BOM and // comments)."""
    current = None
    for line in (PJ64_DIR / "Config" / "Project64.rdb").read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = line.strip()
        if line.startswith("["):
            current = line.strip("[]")
        elif current == section and line.startswith("Good Name="):
            return line.split("=", 1)[1]
    return None


def rom_info(rom: Path) -> RomInfo:
    """Compute a .z64 ROM's Project64 MD5, internal name, and RDB good name."""
    data = rom.read_bytes()
    if data[:4] != b"\x80\x37\x12\x40":
        raise ValueError(f"{rom} is not a big-endian .z64 ROM")
    # Project64 hashes its in-memory image, which stores every 32-bit word byte-swapped.
    swapped = bytearray(len(data) // 4 * 4)
    swapped[0::4], swapped[1::4], swapped[2::4], swapped[3::4] = data[3::4], data[2::4], data[1::4], data[0::4]
    md5 = hashlib.md5(swapped).hexdigest().upper()
    internal = data[0x20:0x34].decode("ascii", errors="replace").strip(" \0")
    crc1, crc2 = int.from_bytes(data[0x10:0x14], "big"), int.from_bytes(data[0x14:0x18], "big")
    good = _rdb_good_name(f"{crc1:08X}-{crc2:08X}-C:{data[0x3E]:02X}") or internal
    return RomInfo(rom, internal, good, md5)


# ---------------------------------------------------------------- window helpers (menu commands only)

user32 = ctypes.WinDLL("user32", use_last_error=True)
WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.EnumChildWindows.argtypes = [wintypes.HWND, WNDENUMPROC, wintypes.LPARAM]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.IsWindowVisible.argtypes = [wintypes.HWND]


def _window_text(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value


def _class_name(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def process_windows(pid: int) -> list[tuple[int, str, str]]:
    """Return (hwnd, class name, title) for each visible top-level window of a process."""
    found = []

    def callback(hwnd, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            found.append((hwnd, _class_name(hwnd), _window_text(hwnd)))
        return True

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    return found


def dialog_text(hwnd) -> str:
    """Join a window's title and its child windows' non-empty text with " | "."""
    parts = [_window_text(hwnd)]

    def callback(child, _):
        text = _window_text(child)
        if text:
            parts.append(text)
        return True

    user32.EnumChildWindows(hwnd, WNDENUMPROC(callback), 0)
    return " | ".join(parts)


def main_window(pid: int) -> int | None:
    """Return the process's Project64 main window handle, or None if not found."""
    for hwnd, cls, title in process_windows(pid):
        if cls != "#32770" and "Project64" in title:
            return hwnd
    return None


def menu_command(hwnd: int, command: int) -> None:
    """Post a WM_COMMAND menu command to a window without waiting for it."""
    user32.PostMessageW(hwnd, WM_COMMAND, command, 0)


# ---------------------------------------------------------------- runs


@dataclass
class Snapshot:
    """A savestate requested at a script poll, with its copied file and analysis report."""

    epoch: int
    poll: int
    slot: int
    path: Path | None = None
    report: dict | None = None


@dataclass
class RunResult:
    """Outcome of one replay run: status, progress, snapshots, dialogs, and script errors."""

    name: str
    out_dir: Path
    status: str
    last_poll: tuple[int, int] | None
    snapshots: list[Snapshot] = field(default_factory=list)
    dialogs: list[str] = field(default_factory=list)
    script_errors: list[str] = field(default_factory=list)

    @property
    def crashed(self) -> bool:
        """Return whether any analysed snapshot reports a crash."""
        return any(s.report and s.report["crashed"] for s in self.snapshots)

    def summary(self) -> str:
        """Format the run status, errors, dialogs, and per-snapshot game state as text."""
        lines = [f"run {self.name}: status={self.status} last_poll={self.last_poll} crashed={self.crashed}"]
        for error in self.script_errors:
            lines.append(f"  script: {error}")
        for dialog in self.dialogs:
            lines.append(f"  dialog: {dialog}")
        for snap in self.snapshots:
            where = f"e{snap.epoch} p{snap.poll}"
            if snap.report is None:
                lines.append(f"  {where}: missing")
                continue
            g = snap.report["game"]
            crash = "; ".join(f["message"] for f in snap.report["findings"] if f["severity"] == "crash")
            lines.append(
                f"  {where}: map={g['map']:#x} kong={g['character']} cutscene={g['cutscene_active']}/{g['cutscene_index']:#x} "
                f"frame={g['frame_real']} pos={g.get('player_pos')} cs={g.get('player_control_state', 0):#x} "
                f"slot2={snap.report['music']['slots'][2]['song_name'] or '-'}" + (f" CRASH: {crash}" if crash else "")
            )
            lines.extend(f"    BUG: {f['message']}" for f in snap.report["findings"] if f["severity"] == "bug")
        return "\n".join(lines)


def _zip_complete(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as archive:
            return len(archive.namelist()) > 0 and archive.testzip() is None
    except (OSError, zipfile.BadZipFile, EOFError, ValueError):
        return False


class SnapshotCollector:
    """Copy each savestate once Project64 has finished writing it, so slots can be reused."""

    def __init__(self, rom: RomInfo, out_dir: Path):
        """Record the current modification time of save slots 1-10."""
        self.rom, self.out_dir = rom, out_dir
        self.pending: list[Snapshot] = []
        self.done: list[Snapshot] = []
        self._stamp = {slot: self._mtime(slot) for slot in range(1, 11)}

    def _mtime(self, slot: int) -> float | None:
        path = self.rom.slot_file(slot)
        return path.stat().st_mtime_ns if path.exists() else None

    def expect(self, snap: Snapshot) -> None:
        """Track a requested savestate until poll() copies it from its slot."""
        self.pending.append(snap)

    def poll(self) -> None:
        """Copy each pending savestate whose slot file is newly and completely written."""
        for snap in list(self.pending):
            mtime = self._mtime(snap.slot)
            if mtime is None or mtime == self._stamp[snap.slot] or not _zip_complete(self.rom.slot_file(snap.slot)):
                continue
            time.sleep(0.2)
            if self._mtime(snap.slot) != mtime:
                continue  # still being written
            self._stamp[snap.slot] = mtime
            snap.path = self.out_dir / f"e{snap.epoch}_p{snap.poll:07d}.pj.zip"
            shutil.copy2(self.rom.slot_file(snap.slot), snap.path)
            self.pending.remove(snap)
            self.done.append(snap)


def run(
    rom: Path,
    state: Path | None,
    script: list[str],
    name: str,
    timeout: float = 900,
    stall_timeout: float = 60,
    boot_poll: int = 5,
    eeprom: Path | None = None,
    limit_fps: bool = False,
) -> RunResult:
    """Boot ROM, load STATE at controller poll BOOT_POLL, then play SCRIPT (epoch 1 lines).

    Without a STATE the game boots from scratch (with EEPROM if given) and SCRIPT is epoch 0,
    counted from power-on.
    """
    if not (PJ64_DIR / "Project64.exe").is_file():
        setup()
    info = rom_info(rom)
    out_dir = RUNS_DIR / name
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)

    if info.save_dir.exists():
        shutil.rmtree(info.save_dir)
    info.save_dir.mkdir(parents=True)
    if state:
        shutil.copy2(state, info.slot_file(0))
        eeprom = eeprom or state.parent / f"{info.internal_name}.eep"
    if eeprom and eeprom.is_file():
        shutil.copy2(eeprom, info.save_dir / f"{info.internal_name}.eep")
    shots_before = set((PJ64_DIR / "Screenshots").glob("*"))

    script_path = out_dir / "input.txt"
    script = [line for line in script if line.split("#", 1)[0].strip()]
    if not any(re.match(r"\s*\d+\s+loadstate\b", line, re.I) for line in script):
        # The plugin needs non-decreasing polls; a stable sort keeps "slot N" ahead of "savestate".
        script.sort(key=lambda line: int(line.split()[0]))
    prologue = [f"{boot_poll} slot 0", f"{boot_poll} loadstate"] if state else []
    script_path.write_text("\n".join([*prologue, *script]) + "\n", encoding="utf-8")
    first_epoch = 1 if state else 0
    log_path = out_dir / "input.log"
    env = dict(os.environ, PJ64_SCRIPT=str(script_path), PJ64_SCRIPT_LOG=str(log_path))
    (out_dir / "run.json").write_text(
        json.dumps({"rom": str(rom), "state": str(state) if state else None, "md5": info.md5, "good_name": info.good_name}, indent=1),
        encoding="utf-8",
    )

    collector = SnapshotCollector(info, out_dir)
    result = RunResult(name, out_dir, "running", None)
    proc = subprocess.Popen([str(PJ64_DIR / "Project64.exe"), str(rom)], cwd=PJ64_DIR, env=env)
    start = last_progress = time.monotonic()
    log_offset, current_slot = 0, 0
    exiting = emergency = fps_toggled = False
    rescue: Snapshot | None = None
    hwnd = None
    try:
        while proc.poll() is None:
            time.sleep(0.25)
            now = time.monotonic()
            hwnd = hwnd or main_window(proc.pid)
            for dialog_hwnd, cls, _ in process_windows(proc.pid):
                text = dialog_text(dialog_hwnd) if cls == "#32770" else None
                if text and text not in result.dialogs:
                    result.dialogs.append(text)
            if log_path.exists():
                with log_path.open("r", encoding="utf-8", errors="replace") as fh:
                    fh.seek(log_offset)
                    chunk = fh.read()
                    log_offset = fh.tell()
                for line in chunk.splitlines():
                    if line.startswith(("parse_error", "script_error")):
                        result.script_errors.append(line)
                    if m := LOG_POLL.match(line):
                        if int(m[1]) >= first_epoch and not limit_fps and not fps_toggled and hwnd:
                            menu_command(hwnd, ID_SYSTEM_LIMITFPS)  # toggles the 60 VI/s cap off
                            fps_toggled = True
                        result.last_poll = (int(m[1]), int(m[2]))
                        last_progress = now
                    elif m := LOG_CMD.match(line):
                        command, arg, ok = m[3], m[4], m[5] == "1"
                        if command == "slot" and ok:
                            current_slot = int(arg)
                        elif command == "savestate" and ok:
                            collector.expect(Snapshot(int(m[1]), int(m[2]), current_slot))
                        elif command == "exit":
                            exiting = True
            collector.poll()
            if rescue is not None and rescue.path is not None:
                # Writing the rescue save needed the emulator to run again, so polls may resume. Only call the
                # run stalled if they don't within another stall_timeout (the host sometimes pauses PJ64 for ~80s).
                rescue = None
                last_progress = now
            if result.dialogs and not exiting:
                result.status = "dialog"
                break
            if now - start > timeout:
                result.status = "timeout"
                break
            if not exiting and hwnd and now - last_progress > stall_timeout:
                if not emergency:
                    # The game stopped polling the controller (e.g. it sits on the crash screen), so
                    # script commands no longer run. Ask for one last savestate in slot 10 via the menu.
                    emergency = True
                    epoch, poll = result.last_poll or (0, 0)
                    rescue = Snapshot(epoch, poll + 1, 10)
                    collector.expect(rescue)
                    menu_command(hwnd, ID_CURRENT_SAVE_10)
                    time.sleep(0.5)
                    menu_command(hwnd, ID_SYSTEM_SAVE)
                    last_progress = now
                elif not collector.pending:
                    result.status = "stalled"
                    exiting = True
            if exiting and not collector.pending:
                menu_command(hwnd, ID_FILE_EXIT)
                try:
                    proc.wait(15)
                except subprocess.TimeoutExpired:
                    pass
        if result.status == "running":
            result.status = "exited"
        deadline = time.monotonic() + 15
        while collector.pending and time.monotonic() < deadline:
            collector.poll()
            time.sleep(0.25)
    finally:
        if proc.poll() is None:
            if hwnd:
                menu_command(hwnd, ID_FILE_EXIT)
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(10)

    for shot in sorted(set((PJ64_DIR / "Screenshots").glob("*")) - shots_before):
        shutil.move(str(shot), out_dir / shot.name)
    symbols = dk64_snapshot.Symbols()
    rom_bytes = rom.read_bytes()
    result.snapshots = sorted(collector.done + collector.pending, key=lambda s: (s.epoch, s.poll))
    reports = {}
    for snap in result.snapshots:
        if snap.path:
            snap.report = dk64_snapshot.analyze(load_state(snap.path), symbols, rom_bytes)
            reports[snap.path.name] = snap.report
            (out_dir / f"{snap.path.name}.txt").write_text(dk64_snapshot.format_report(snap.report), encoding="utf-8")
    (out_dir / "reports.json").write_text(json.dumps(reports, indent=1), encoding="utf-8")
    (out_dir / "summary.txt").write_text(result.summary(), encoding="utf-8")
    return result


def main(argv: list[str] | None = None) -> None:
    """Run the setup, run, or analyze command line."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p_setup = sub.add_parser("setup", help="create/refresh the private Project64 copy")
    p_setup.add_argument("--force", action="store_true")
    p_setup.add_argument("--gfx", default=HEADLESS_GFX, help=r"video plugin relative to Plugin\ (default: %(default)s)")
    p_run = sub.add_parser("run", help="replay a savestate with a scripted input file")
    p_run.add_argument("--rom", type=Path, required=True)
    p_run.add_argument("--state", type=Path, help="savestate to load (omit to boot from power-on)")
    p_run.add_argument("--eeprom", type=Path, help="EEPROM (.eep) to use; defaults to the one next to --state")
    p_run.add_argument("--script", type=Path, required=True)
    p_run.add_argument("--name", default=time.strftime("run-%Y%m%d-%H%M%S"))
    p_run.add_argument("--timeout", type=float, default=900)
    p_run.add_argument("--stall-timeout", type=float, default=60)
    p_run.add_argument("--boot-poll", type=int, default=5)
    p_run.add_argument("--limit-fps", action="store_true", help="keep Project64's 60 VI/s cap (default: uncapped)")
    p_run.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="substitute {KEY} in the script")
    p_analyze = sub.add_parser("analyze", help="offline report for savestate files")
    p_analyze.add_argument("states", nargs="+", type=Path)
    p_analyze.add_argument("--rom", type=Path, help="ROM the states belong to; checks queued DMA buffers against it")
    args = parser.parse_args(argv)

    if args.command == "setup":
        print(f"Project64 copy ready at {setup(args.force, args.gfx)}")
    elif args.command == "run":
        values = dict(item.split("=", 1) for item in args.set)
        script = args.script.read_text(encoding="utf-8-sig").format(**values).splitlines()
        result = run(args.rom, args.state, script, args.name, args.timeout, args.stall_timeout, args.boot_poll, args.eeprom, args.limit_fps)
        print(result.summary())
        print(f"artifacts: {result.out_dir}")
        sys.exit(0 if result.status in ("exited", "stalled") else 1)
    else:
        dk64_snapshot.main([str(p) for p in args.states] + (["--rom", str(args.rom)] if args.rom else []))


if __name__ == "__main__":
    main()
