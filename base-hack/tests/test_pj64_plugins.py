"""Tests for the Project64 3.0 plugins in pj64_plugins/.

Builds them with build.bat when needed, then drives each one through its test host:
- input_test_host.exe loads scripted_input.dll the way Project64 does and polls it from a separate
  "CPU" thread while pumping window messages.
- video_test_host.exe loads headless_video.dll with a fake GFX_INFO (8 MiB RDRAM, DMEM, registers)
  and runs the display list / RDP list scenarios that each test writes to its stdin.
"""

import os
import re
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent / "pj64_plugins"
BIN_DIR = PLUGIN_DIR / "bin"
INPUT_DLL = BIN_DIR / "scripted_input.dll"
INPUT_HOST = BIN_DIR / "input_test_host.exe"
VIDEO_DLL = BIN_DIR / "headless_video.dll"
VIDEO_HOST = BIN_DIR / "video_test_host.exe"
BINARIES = (INPUT_DLL, INPUT_HOST, VIDEO_DLL, VIDEO_HOST)

# BUTTONS bitfield from Project64's Source/Project64-input/ControllerSpec1.1.h (MSVC allocates from bit 0).
BITS = {
    "R_DPAD": 0x00000001,
    "L_DPAD": 0x00000002,
    "D_DPAD": 0x00000004,
    "U_DPAD": 0x00000008,
    "START_BUTTON": 0x00000010,
    "Z_TRIG": 0x00000020,
    "B_BUTTON": 0x00000040,
    "A_BUTTON": 0x00000080,
    "R_CBUTTON": 0x00000100,
    "L_CBUTTON": 0x00000200,
    "D_CBUTTON": 0x00000400,
    "U_CBUTTON": 0x00000800,
    "R_TRIG": 0x00001000,
    "L_TRIG": 0x00002000,
    "X_AXIS": 0x00FF0000,
    "Y_AXIS": 0xFF000000,
}


def keys(*fields, x=0, y=0):
    """Build a BUTTONS value from bitfield names and stick values."""
    value = (x & 0xFF) << 16 | (y & 0xFF) << 24
    for field in fields:
        value |= BITS[field]
    return value


SCRIPT = """\
# DK64R scripted input test
0 buttons A+START x=10 y=-20
0 mark begin run
2 buttons b+z+l+r x=127 y=-128   # names are case-insensitive
3 slot 3
3 savestate
4 buttons DU+DD+DL+DR+CU+CD+CL+CR x=300 y=-300

2 buttons A    # error: poll goes backwards
5 jump         # error: unknown command
5 slot 11      # error: slot out of range
6 loadstate
0 buttons none
1 slot 0
1 mark after load
2 buttons A+CU
3 screenshot
4 exit
"""

HELD_START = keys("A_BUTTON", "START_BUTTON", x=10, y=-20)
HELD_TRIGGERS = keys("B_BUTTON", "Z_TRIG", "L_TRIG", "R_TRIG", x=127, y=-128)
HELD_PADS = keys("U_DPAD", "D_DPAD", "L_DPAD", "R_DPAD", "U_CBUTTON", "D_CBUTTON", "L_CBUTTON", "R_CBUTTON", x=127, y=-128)
HELD_AFTER_LOAD = keys("A_BUTTON", "U_CBUTTON")
EXPECTED_POLLS = [
    (0, 0, HELD_START),
    (0, 1, HELD_START),
    (0, 2, HELD_TRIGGERS),
    (0, 3, HELD_TRIGGERS),
    (0, 4, HELD_PADS),
    (0, 5, HELD_PADS),
    (0, 6, HELD_PADS),
    (1, 0, 0),
    (1, 1, 0),
    (1, 2, HELD_AFTER_LOAD),
    (1, 3, HELD_AFTER_LOAD),
    (1, 4, HELD_AFTER_LOAD),
    (1, 5, HELD_AFTER_LOAD),
    (1, 6, HELD_AFTER_LOAD),
]
# (WM_COMMAND id, host poll index, sent synchronously from the polling thread rather than posted)
EXPECTED_COMMANDS = [(4166, 3, True), (4159, 3, True), (4157, 6, True), (4174, 8, True), (4154, 10, False), (4007, 11, False)]
LOG_BEFORE_POLL = {
    (0, 0): ["cmd e=0 p=0 buttons A+START x=10 y=-20 ok=1 err=0", "mark e=0 p=0 begin run"],
    (0, 2): ["cmd e=0 p=2 buttons b+z+l+r x=127 y=-128 ok=1 err=0"],
    (0, 3): ["cmd e=0 p=3 slot 3 ok=1 err=0", "cmd e=0 p=3 savestate ok=1 err=0"],
    (0, 4): ["cmd e=0 p=4 buttons DU+DD+DL+DR+CU+CD+CL+CR x=300 y=-300 ok=1 err=0"],
    (0, 6): ["cmd e=0 p=6 loadstate ok=1 err=0"],
    (1, 0): ["cmd e=1 p=0 buttons none ok=1 err=0"],
    (1, 1): ["cmd e=1 p=1 slot 0 ok=1 err=0", "mark e=1 p=1 after load"],
    (1, 2): ["cmd e=1 p=2 buttons A+CU ok=1 err=0"],
    (1, 3): ["cmd e=1 p=3 screenshot ok=1 err=0"],
    (1, 4): ["cmd e=1 p=4 exit ok=1 err=0"],
}

# F3DEX2 display list commands as (w0, w1) guest words.
SPNOOP = (0x00000000, 0)
END_DL = (0xDF000000, 0)
FULLSYNC = (0xE9000000, 0)
UNDEFINED = (0x20000000, 0)  # Mapped to undef() in Project64-video's F3DEX2 table
TEXRECT = (0xE4000000, 0)
ROOT = 0x100000
MI_INTR_SP = 0x01
MI_INTR_DP = 0x20


def set_segment(segment, base):
    return (0xDB060000 | segment * 4, base)  # G_MOVEWORD, G_MW_SEGMENT


def call_dl(address):
    return (0xDE000000, address)


def branch_dl(address):
    return (0xDE010000, address)


def rdram(address, *commands):
    """Host command that stores display list commands at an RDRAM address."""
    return f"rdram {address:x} " + " ".join(f"{word:x}" for command in commands for word in command)


def gfx_task(data_ptr, task_type=1):
    """Host commands for the OSTask header in DMEM (type at 0xFC0, data_ptr at 0xFF0)."""
    return [f"dmem fc0 {task_type:x}", f"dmem ff0 {data_ptr:x}"]


def build_if_needed():
    """Run build.bat unless every binary is newer than every source file."""
    sources = [path for path in PLUGIN_DIR.iterdir() if path.suffix in (".bat", ".c", ".def", ".h")]
    newest_source = max(path.stat().st_mtime for path in sources)
    if all(path.exists() and path.stat().st_mtime >= newest_source for path in BINARIES):
        return
    result = subprocess.run(["cmd.exe", "/c", str(PLUGIN_DIR / "build.bat")], capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"build.bat failed:\n{result.stdout}\n{result.stderr}")


@unittest.skipUnless(sys.platform == "win32", "Project64 plugins are Windows DLLs")
class PluginBinaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build_if_needed()

    def test_binaries_are_x86(self):
        for path in BINARIES:
            data = path.read_bytes()
            pe = struct.unpack_from("<I", data, 0x3C)[0]
            self.assertEqual(data[pe : pe + 4], b"PE\0\0")
            self.assertEqual(struct.unpack_from("<H", data, pe + 4)[0], 0x14C, path.name)


@unittest.skipUnless(sys.platform == "win32", "Project64 plugins are Windows DLLs")
class ScriptedInputPluginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build_if_needed()

    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=BIN_DIR)
        self.addCleanup(temp.cleanup)
        self.temp_dir = Path(temp.name)

    def run_host(self, env_updates, polls=len(EXPECTED_POLLS)):
        env = {key: value for key, value in os.environ.items() if key.upper() not in ("PJ64_SCRIPT", "PJ64_SCRIPT_LOG")}
        env.update(env_updates)
        result = subprocess.run([str(INPUT_HOST), str(INPUT_DLL), str(polls)], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = result.stdout.splitlines()
        self.assertFalse([line for line in lines if line.startswith("error")], result.stdout)
        polls_seen = [(int(e), int(p), int(v, 16)) for _, e, p, v in (line.split() for line in lines if line.startswith("poll "))]
        commands = [
            (int(m[1]), int(m[2]), m[3] == "1", m[4] == "1") for m in (re.fullmatch(r"cmd (\d+) poll=(-?\d+) sent=([01]) in_getkeys=([01])", line) for line in lines if line.startswith("cmd "))
        ]
        return lines, polls_seen, commands

    def read_log(self, path):
        lines = path.read_text(encoding="utf-8").splitlines()
        for line in lines:
            if line.split(" ", 1)[0] in ("open", "poll", "cmd", "close"):
                self.assertRegex(line, r" t=\d+( |$)")
        return [re.sub(r" t=\d+", "", line) for line in lines]

    def test_plugin_info_controllers_and_bit_layout(self):
        lines, _, _ = self.run_host({}, polls=0)
        bits = {name: int(value, 16) for _, name, value in (line.split() for line in lines if line.startswith("bit "))}
        self.assertEqual(bits, BITS)
        self.assertIn("info version=0102 type=4 name=DK64R Scripted Input", lines)
        self.assertIn("control 0 present=1 raw=0 plugin=2", lines)
        for control in (1, 2, 3):
            self.assertIn(f"control {control} present=0 raw=0 plugin=1", lines)

    def test_scripted_playback(self):
        script = self.temp_dir / "input.txt"
        script.write_text(SCRIPT, encoding="utf-8")
        _, polls, commands = self.run_host({"PJ64_SCRIPT": str(script)})

        self.assertEqual(polls, EXPECTED_POLLS)
        self.assertEqual(HELD_START, 0xEC0A0090)
        self.assertEqual(HELD_PADS, 0x807F0F0F)
        self.assertEqual([command[:3] for command in commands], EXPECTED_COMMANDS)
        for cmd_id, _, sent, in_getkeys in commands:
            if sent:
                self.assertTrue(in_getkeys, f"WM_COMMAND {cmd_id} was not handled while GetKeys was running")

        expected_log = [
            f"open script={script} entries=13 epochs=2",
            "parse_error line=9 text=2 buttons A",
            "parse_error line=10 text=5 jump",
            "parse_error line=11 text=5 slot 11",
        ]
        for epoch, poll, value in EXPECTED_POLLS:
            expected_log += LOG_BEFORE_POLL.get((epoch, poll), [])
            expected_log.append(f"poll e={epoch} p={poll} b={value:08X}")
            if (epoch, poll) == (0, 6):
                # Project64 resets plugins while loading a state; the script must carry on.
                expected_log += ["close (state load)", "reopen (state load)"]
        expected_log.append("close")
        self.assertEqual(self.read_log(Path(f"{script}.log")), expected_log)

    def test_without_script_all_polls_are_empty(self):
        polls_count = 5
        no_input = [(0, poll, 0) for poll in range(polls_count)]
        empty_session = [f"poll e=0 p={poll} b=00000000" for poll in range(polls_count)] + ["close"]

        with self.subTest("PJ64_SCRIPT unset"):
            log = self.temp_dir / "unset.log"
            _, polls, commands = self.run_host({"PJ64_SCRIPT_LOG": str(log)}, polls=polls_count)
            self.assertEqual((polls, commands), (no_input, []))
            self.assertEqual(self.read_log(log), ["open script=(none) entries=0 epochs=0"] + empty_session)

        with self.subTest("PJ64_SCRIPT missing"):
            script = self.temp_dir / "missing.txt"
            _, polls, commands = self.run_host({"PJ64_SCRIPT": str(script)}, polls=polls_count)
            self.assertEqual((polls, commands), (no_input, []))
            expected = [f"open script={script} entries=0 epochs=0", "script_error err=2"] + empty_session
            self.assertEqual(self.read_log(Path(f"{script}.log")), expected)


@unittest.skipUnless(sys.platform == "win32", "Project64 plugins are Windows DLLs")
class HeadlessVideoPluginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build_if_needed()

    def run_host(self, *commands, env_updates=None):
        """Run video_test_host with the given stdin commands; return its output lines and parsed states."""
        env = {key: value for key, value in os.environ.items() if key.upper() != "PJ64_VIDEO_LOG"}
        env.update(env_updates or {})
        result = subprocess.run([str(VIDEO_HOST), str(VIDEO_DLL)], input="\n".join(commands) + "\n", env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = result.stdout.splitlines()
        self.assertFalse([line for line in lines if line.startswith("error")], result.stdout)
        states = [{key: int(value, 10 if key == "checks" else 16) for key, value in (field.split("=") for field in line.split()[1:])} for line in lines if line.startswith("state ")]
        return lines, states

    def process_dl(self, *setup):
        """Run one display list task with MI_INTR preset to the SP bit; return the final state."""
        _, states = self.run_host(f"reg MI_INTR {MI_INTR_SP:x}", *setup, "call ProcessDList", "state")
        return states[-1]

    def assertInterrupts(self, state, checks):
        expected_mi = MI_INTR_SP | (MI_INTR_DP if checks else 0)
        self.assertEqual((state["MI_INTR"], state["checks"]), (expected_mi, checks))
        if checks:
            self.assertEqual(state["mi_at_check"], expected_mi, "MI_INTR_DP must be set before CheckInterrupts")

    def test_plugin_info_and_initiate(self):
        lines, states = self.run_host("state")
        self.assertIn("info version=0104 type=2 bswap=1 name=DK64R Headless Video", lines)
        self.assertIn("initiate=1", lines)
        self.assertEqual(set(states[0].values()), {0})

    def test_fullsync_after_segmented_nested_display_list(self):
        with self.subTest("fullsync in the root list after the call returns"):
            state = self.process_dl(
                *gfx_task(ROOT),
                rdram(ROOT, set_segment(6, 0x200000), call_dl(0x06000100), FULLSYNC, END_DL),
                rdram(0x200100, SPNOOP, END_DL),
                rdram(0x000100, FULLSYNC, FULLSYNC, END_DL),  # Target if the segment were ignored
            )
            self.assertInterrupts(state, 1)
        with self.subTest("fullsync only in the nested list"):
            state = self.process_dl(
                *gfx_task(ROOT),
                rdram(ROOT, set_segment(6, 0x200000), call_dl(0x06000100), END_DL),
                rdram(0x200100, FULLSYNC, END_DL),
            )
            self.assertInterrupts(state, 1)

    def test_display_list_without_fullsync_leaves_mi_unchanged(self):
        state = self.process_dl(
            *gfx_task(ROOT),
            rdram(ROOT, set_segment(6, 0x200000), call_dl(0x06000100), SPNOOP, END_DL),
            rdram(0x200100, SPNOOP, END_DL),
        )
        self.assertInterrupts(state, 0)

    def test_task_header_handling_matches_project64_video(self):
        with self.subTest("data_ptr 0 does nothing"):
            self.assertInterrupts(self.process_dl(*gfx_task(0), rdram(0, FULLSYNC, END_DL)), 0)
        with self.subTest("task type is not checked (the RSP plugin filters graphics tasks)"):
            self.assertInterrupts(self.process_dl(*gfx_task(ROOT, task_type=2), rdram(ROOT, FULLSYNC, END_DL)), 1)

    def test_branch_loops_terminate(self):
        with self.subTest("G_DL branching to itself is skipped like Project64-video"):
            self.assertInterrupts(self.process_dl(*gfx_task(ROOT), rdram(ROOT, branch_dl(ROOT), FULLSYNC, END_DL)), 1)
        with self.subTest("two lists branching to each other hit the command limit"):
            _, states = self.run_host(
                f"reg MI_INTR {MI_INTR_SP:x}",
                *gfx_task(ROOT),
                rdram(ROOT, branch_dl(ROOT + 8), branch_dl(ROOT)),
                "call ProcessDList",
                "state",
                *gfx_task(0x200000),
                rdram(0x200000, FULLSYNC, END_DL),
                "call ProcessDList",
                "state",
            )
            self.assertInterrupts(states[0], 0)
            self.assertInterrupts(states[1], 1)

    def test_call_depth_limit_matches_project64_video(self):
        # Each recursive call runs the fullsync again until rdp.pc[] (10 entries) is full.
        self.assertInterrupts(self.process_dl(*gfx_task(ROOT), rdram(ROOT, FULLSYNC, call_dl(ROOT), END_DL)), 10)

    def test_undefined_command_raises_dp_and_ends_list(self):
        self.assertInterrupts(self.process_dl(*gfx_task(ROOT), rdram(ROOT, UNDEFINED, FULLSYNC, FULLSYNC, END_DL)), 1)

    def test_multi_word_commands_are_skipped_like_project64_video(self):
        with self.subTest("gSPTextureRectangle skips its RDPHALF_1/RDPHALF_2 commands"):
            # Executed on its own, this RDPHALF_1 would start an embedded-triangle scan that swallows the fullsync.
            state = self.process_dl(*gfx_task(ROOT), rdram(ROOT, TEXRECT, (0xE1000000, 0xC8000000), (0xF1000000, 0), FULLSYNC, END_DL))
            self.assertInterrupts(state, 1)
        with self.subTest("gDPTextureRectangle consumes the next command"):
            self.assertInterrupts(self.process_dl(*gfx_task(ROOT), rdram(ROOT, TEXRECT, FULLSYNC, END_DL)), 0)
        with self.subTest("RDPHALF_1 with a triangle opcode consumes commands up to 0xB3"):
            state = self.process_dl(*gfx_task(ROOT), rdram(ROOT, (0xE1000000, 0xC8000000), FULLSYNC, (0xB3000000, 0), FULLSYNC, END_DL))
            self.assertInterrupts(state, 1)

    def test_rdp_list_updates_dpc_registers_and_raises_on_sync_full(self):
        _, states = self.run_host(
            f"reg MI_INTR {MI_INTR_SP:x}",
            "reg DPC_STATUS 2",
            # Sync_Pipe, Sync_Full, then the first half of a 16-byte Texture_Rectangle.
            rdram(0x300000, (0x27000000, 0), (0x29000000, 0), (0x24000000, 0)),
            "reg DPC_START 300000",
            "reg DPC_CURRENT 300000",
            "reg DPC_END 300018",
            "call ProcessRDPList",
            "state",
            # The rest of the rectangle; its 0x29 word is data, not a Sync_Full.
            rdram(0x300018, (0x29000000, 0)),
            "reg DPC_END 300020",
            "call ProcessRDPList",
            "state",
            rdram(0x300020, (0x29000000, 0)),
            "reg DPC_END 300028",
            "call ProcessRDPList",
            "state",
            # DPC_END <= DPC_CURRENT only clears DPC_STATUS bit 1.
            "reg DPC_START 0",
            "reg DPC_STATUS 3",
            "call ProcessRDPList",
            "state",
            # With DPC_STATUS.XBUS_DMEM_DMA the commands come from DMEM.
            "dmem 800 29000000 0",
            "reg DPC_CURRENT 4000800",
            "reg DPC_END 4000808",
            "call ProcessRDPList",
            "state",
        )
        registers = [(s["checks"], s["MI_INTR"], s["DPC_START"], s["DPC_CURRENT"], s["DPC_END"], s["DPC_STATUS"]) for s in states]
        self.assertEqual(
            registers,
            [
                (1, 0x21, 0x300018, 0x300018, 0x300018, 0),
                (1, 0x21, 0x300020, 0x300020, 0x300020, 0),
                (2, 0x21, 0x300028, 0x300028, 0x300028, 0),
                (2, 0x21, 0, 0x300028, 0x300028, 1),
                (3, 0x21, 0x4000808, 0x4000808, 0x4000808, 1),
            ],
        )

    def test_other_exports_do_not_touch_registers(self):
        setup = [f"reg {name} {value:x}" for name, value in (("MI_INTR", 1), ("DPC_STATUS", 2), ("VI_ORIGIN", 0x100), ("VI_WIDTH", 0x140))]
        calls = [
            f"call {name}"
            for name in (
                "RomOpen",
                "ChangeWindow",
                "DrawScreen",
                "MoveScreen",
                "UpdateScreen",
                "ViStatusChanged",
                "ViWidthChanged",
                "ShowCFB",
                "SoftReset",
                "CaptureScreen",
                "DllTest",
                "RomClosed",
            )
        ]
        _, states = self.run_host(*setup, "state", *gfx_task(ROOT), rdram(ROOT, FULLSYNC, END_DL), *calls, "state")
        self.assertEqual(states[0], states[1])

    def test_log_reports_statistics(self):
        temp = tempfile.TemporaryDirectory(dir=BIN_DIR)
        self.addCleanup(temp.cleanup)
        log = Path(temp.name) / "video.log"
        self.run_host(
            "call RomOpen",
            *gfx_task(ROOT),
            rdram(ROOT, FULLSYNC, END_DL),
            "call ProcessDList",
            "call ProcessDList",
            rdram(0x200000, UNDEFINED, END_DL),
            *gfx_task(0x200000),
            "call ProcessDList",
            rdram(0x300000, branch_dl(0x300008), branch_dl(0x300000)),
            *gfx_task(0x300000),
            "call ProcessDList",
            "call RomClosed",
            env_updates={"PJ64_VIDEO_LOG": str(log)},
        )
        lines = log.read_text(encoding="utf-8").splitlines()
        self.assertRegex(lines[0], r"^open t=\d+$")
        self.assertRegex(lines[-1], r"^close t=\d+$")
        totals = {}
        for line in lines[1:-1]:
            self.assertRegex(line, r"^stats t=\d+ ms=\d+ ")
            for key, value in (field.split("=") for field in line.split()[3:]):
                totals[key] = totals.get(key, 0) + int(value)
        self.assertEqual(totals, {"dlists": 4, "fullsyncs": 2, "undefs": 1, "aborted": 1, "rdplists": 0})


if __name__ == "__main__":
    unittest.main()
