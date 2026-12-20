"""Synthetic-RDRAM tests for dk64_snapshot's stale gCurrentActorPointer check."""

import unittest

import dk64_snapshot as snap
from pj64_state import Project64State

ARENA = 0x80400000
QUEUED_HEADER = ARENA + 0x80  # second block: a queued compressed source buffer
OLD_ACTOR = ARENA  # freed actor whose +0x80 is now QUEUED_HEADER (prev word == ARENA) and +0x9C its data
LIVE_ACTOR = 0x80500000


def _state(current: int, copy_signature: bool, heap: bool = True) -> Project64State:
    ram = bytearray(0x800000)

    def put(address: int, value: int) -> None:
        for i, byte in enumerate(value.to_bytes(4, "big")):
            ram[((address & 0x1FFFFFFF) + i) ^ 3] = byte  # Project64 swaps each word's byte lanes

    if heap:
        put(snap.HEAP_ARENA_COUNT, 1)
        put(snap.HEAP_ARENAS + 4, ARENA)
        put(snap.HEAP_ARENAS + 0xC, 0x1A0)  # two blocks then the sentinel header
    put(ARENA + 4, 0x70)
    put(QUEUED_HEADER, ARENA)
    put(QUEUED_HEADER + 4, 0x100)
    put(snap.FILE_QUEUE_COUNT, 1)
    put(snap.FILE_QUEUE, QUEUED_HEADER + 0x10)
    put(snap.FILE_QUEUE_IO + 0x10, 0x100)  # DMA size
    put(snap.LOADED_ACTOR_COUNT, 1 << 16)  # u16 count
    put(snap.LOADED_ACTORS, LIVE_ACTOR)
    put(snap.CURRENT_ACTOR, current)
    # `unk9C = y_position` through the stale pointer copies the queued block's prev-header word into its data.
    put(OLD_ACTOR + snap.ACTOR_UNK9C, ARENA if copy_signature else 0x310EC230)
    return Project64State(b"", 0, 0, (0,) * 32, (0,) * 32, (0,) * 32, (0,) * 32, 0, 0, None, bytes(ram))


def _bug_findings(state: Project64State) -> tuple[dict, list[str]]:
    findings: list[snap.Finding] = []
    queue = snap.file_queue_report(state, findings)
    heap = snap.heap_report(state, findings)
    report = snap.actor_report(state, queue, heap, findings)
    return report, [f.message for f in findings if f.severity == "bug"]


class StaleCurrentActorTests(unittest.TestCase):
    def test_loaded_current_actor_is_not_reported(self):
        report, bugs = _bug_findings(_state(LIVE_ACTOR, copy_signature=False))
        self.assertTrue(report["current_is_loaded"])
        self.assertEqual(bugs, [])

    def test_stale_current_actor_over_queued_buffer(self):
        report, bugs = _bug_findings(_state(OLD_ACTOR, copy_signature=False))
        self.assertEqual(report["current_block"], (QUEUED_HEADER, 0x100))
        self.assertEqual(len(bugs), 1)
        self.assertIn("used by queued file load 0 src", bugs[0])

    def test_stale_write_signature(self):
        _, bugs = _bug_findings(_state(OLD_ACTOR, copy_signature=True))
        self.assertEqual(len(bugs), 2)
        self.assertIn(f"[{OLD_ACTOR + 0x9C:#010x}] == [{OLD_ACTOR + 0x80:#010x}] == {ARENA:#010x}", bugs[1])

    def test_stale_write_found_without_heap_walk(self):
        report, bugs = _bug_findings(_state(OLD_ACTOR, copy_signature=True, heap=False))
        self.assertIsNone(report["current_block"])
        self.assertEqual(len(bugs), 2)
        self.assertIn("used by queued file load 0 src", bugs[0])


if __name__ == "__main__":
    unittest.main()
