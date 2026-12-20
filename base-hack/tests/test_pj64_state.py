"""Synthetic, in-memory Project64 state format tests."""

import io
import struct
import unittest
import zipfile

from pj64_state import StateFormatError, read_state

_HEADER = b"\x80\x37\x12\x40" + bytes(range(4, 64))


def _synthetic_state(rdram_size: int = 0x400000) -> bytearray:
    data = bytearray(0x75C + rdram_size + 0x2000)
    struct.pack_into("<II", data, 0, 0x23D8A6C8, rdram_size)
    data[8:0x48] = b"".join(_HEADER[i : i + 4][::-1] for i in range(0, 0x40, 4))
    struct.pack_into("<II", data, 0x48, 0xA1B2C3D4, 0x80000120)
    struct.pack_into("<Q", data, 0x148, 0xFFFFFFFF80739820)  # GPR[31]
    struct.pack_into("<I", data, 0x270, 0x12345678)  # CP0 BadVAddr
    struct.pack_into("<III", data, 0x280, 0x2000FF01, 0x80000008, 0x8000011C)
    data[0x758:0x75C] = b"\xaa" * 4  # Last PIF word, before RDRAM.
    data[0x75C:0x764] = bytes.fromhex("4433221188776655")
    data[0x75C + rdram_size - 4] = 0xEE
    data[0x75C + rdram_size] = 0xCC  # First DMEM byte, outside RDRAM.
    return data


class Project64StateTests(unittest.TestCase):
    def test_native_registers_and_canonical_rdram(self):
        state = read_state(io.BytesIO(_synthetic_state()))
        self.assertEqual(state.rom_header, _HEADER)
        self.assertEqual((state.next_vi_timer, state.pc, state.gpr[31]), (0xA1B2C3D4, 0x80000120, 0xFFFFFFFF80739820))
        self.assertEqual(
            (state.status, state.cause, state.epc, state.bad_vaddr, state.exception_code),
            (0x2000FF01, 0x80000008, 0x8000011C, 0x12345678, 2),
        )
        self.assertEqual(state.u8(1), 0x22)
        self.assertEqual(state.u16(0xA0000002), 0x3344)
        self.assertEqual(state.u32(0x80000000), 0x11223344)
        self.assertEqual(state.u32(0x80000002), 0x33445566)  # Cross a word boundary.
        self.assertEqual(state.u8(0x803FFFFF), 0xEE)
        for address, read in ((0x803FFFFF, state.u16), (0xA0400000, state.u8), (-1, state.u8), (0xC0000000, state.u8)):
            with self.subTest(address=address), self.assertRaisesRegex(ValueError, "outside RDRAM"):
                read(address)

    def test_zip_uses_main_magic_not_member_name_or_order(self):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as writer:
            writer.writestr("slot.pj1", b"\xeb\x6b\x0a\x75")  # Timing sidecar ID.
            writer.writestr("some folder/slot.payload", _synthetic_state(0x800000))
        archive.seek(0)
        state = read_state(archive)
        self.assertEqual(state.member, "some folder/slot.payload")
        self.assertEqual(state.rdram_size, 0x800000)
        self.assertEqual(state.u8(0xA07FFFFF), 0xEE)

    def test_rejects_bad_magic_size_and_payload_length(self):
        data = _synthetic_state()
        for invalid, message in (
            (b"not a state", "Not a Project64"),
            (data[:0x75B], "Truncated Project64 state header"),
            (data[:0x75C], "Truncated Project64 RDRAM"),
            (data[:-1], "Truncated Project64 RSP memory"),
            (data + b"\x00", "Unexpected data"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(StateFormatError, message):
                read_state(io.BytesIO(invalid))
        struct.pack_into("<I", data, 4, 0xFFFFFFFF)
        with self.assertRaisesRegex(StateFormatError, "Unsupported Project64 RDRAM size"):
            read_state(io.BytesIO(data))

    def test_walks_libultra_fault_context_in_guest_endianness(self):
        data = _synthetic_state()
        ram = bytearray(0x300)
        struct.pack_into(">I", ram, 0x80, 0x80000100)  # __osActiveQueue
        struct.pack_into(">I", ram, 0x104, 20)
        struct.pack_into(">IHHI", ram, 0x10C, 0x80000280, 1, 2, 4)
        struct.pack_into(">Q", ram, 0x200, 0xFFFFFFFF80739820)
        struct.pack_into(">IIIII", ram, 0x218, 0x2000FF03, 0, 8, 0, 0)
        struct.pack_into(">I", ram, 0x22C, 0x01800800)
        struct.pack_into(">i", ram, 0x284, -1)  # Sentinel
        data[0x75C : 0x75C + len(ram)] = b"".join(ram[i : i + 4][::-1] for i in range(0, len(ram), 4))

        state = read_state(io.BytesIO(data))
        (thread,) = state.iter_libultra_threads(0x80000080)
        self.assertEqual((thread.thread_id, thread.flags, thread.pc, thread.ra, thread.cause, thread.fcsr), (4, 2, 0, 0x80739820, 8, 0x01800800))
        self.assertNotEqual(state.pc, thread.pc)


if __name__ == "__main__":
    unittest.main()
