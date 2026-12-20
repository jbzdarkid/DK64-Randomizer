"""Inspect trusted local Project64 3.0 raw or ZIP savestates without extracting them."""

import argparse
import struct
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Iterator

STATE_MAGIC = 0x23D8A6C8
_MAGIC = struct.pack("<I", STATE_MAGIC)
_CPU_OFFSET = 8 + 0x40
_CPU = struct.Struct("<II32Q32Q32I32I2Q")
_RSP_BYTES = 2 * 0x1000

# Project64 2df3434: N64System.cpp SaveState and Mips/TLB.h. The Windows
# TLB_ENTRY is a bool (padded to four bytes) and four uint32_t registers.
RDRAM_OFFSET = _CPU_OFFSET + _CPU.size + 4 * sum((10, 10, 10, 4, 14, 6, 13, 8, 4)) + 32 * 20 + 0x40


class StateFormatError(ValueError):
    """Input is not a complete Project64 3.0 main savestate."""


@dataclass(frozen=True)
class LibultraThread:
    """An OSThread's saved context, not necessarily the live CPU context."""

    address: int
    thread_id: int
    priority: int
    state: int
    flags: int
    pc: int
    ra: int
    status: int
    cause: int
    bad_vaddr: int
    fcsr: int


@dataclass(frozen=True)
class Project64State:
    """Native CPU register bits and word-swapped RDRAM from the main state."""

    rom_info: bytes
    next_vi_timer: int
    pc: int
    gpr: tuple[int, ...]
    fpr: tuple[int, ...]
    cp0: tuple[int, ...]
    fpcr: tuple[int, ...]
    hi: int
    lo: int
    member: str | None
    _rdram: bytes = field(repr=False)

    @property
    def rom_header(self) -> bytes | None:
        """Return the N64-endian cartridge header, or None for other ROM info."""
        if self.rom_info[:4] != b"\x40\x12\x37\x80":
            return None
        return b"".join(self.rom_info[i : i + 4][::-1] for i in range(0, 0x40, 4))

    @property
    def rdram_size(self) -> int:
        """Return the saved RDRAM size in bytes."""
        return len(self._rdram)

    @property
    def bad_vaddr(self) -> int:
        """Return saved CP0 BadVAddr."""
        return self.cp0[8]

    @property
    def status(self) -> int:
        """Return saved CP0 Status."""
        return self.cp0[12]

    @property
    def cause(self) -> int:
        """Return saved CP0 Cause."""
        return self.cp0[13]

    @property
    def epc(self) -> int:
        """Return saved CP0 EPC, which can retain an earlier exception or interrupt."""
        return self.cp0[14]

    @property
    def exception_code(self) -> int:
        """Return the ExcCode field of saved CP0 Cause."""
        return (self.cause >> 2) & 0x1F

    def _uint(self, address: int, width: int) -> int:
        offset = address & 0x1FFFFFFF if 0x80000000 <= address < 0xC0000000 else address
        if not 0 <= offset <= self.rdram_size - width:
            raise ValueError(f"{width}-byte read at {address:#x} is outside RDRAM")
        # Project64 reverses the byte lanes of each 32-bit word (offset XOR 3).
        return int.from_bytes(bytes(self._rdram[i ^ 3] for i in range(offset, offset + width)), "big")

    def u8(self, address: int) -> int:
        """Read a guest byte at a physical, KSEG0, or KSEG1 RDRAM address."""
        return self._uint(address, 1)

    def u16(self, address: int) -> int:
        """Read a big-endian guest halfword at a physical or KSEG0/KSEG1 address."""
        return self._uint(address, 2)

    def u32(self, address: int) -> int:
        """Read a big-endian guest word at a physical or KSEG0/KSEG1 address."""
        return self._uint(address, 4)

    def iter_libultra_threads(self, active_queue_address: int) -> Iterator[LibultraThread]:
        """Walk the OSThread list starting at the guest's __osActiveQueue variable."""
        address = self.u32(active_queue_address)
        seen = set()
        while address:
            if address in seen:
                raise ValueError(f"Cycle in libultra thread list at {address:#x}")
            seen.add(address)
            priority = self.u32(address + 0x04)
            if priority == 0xFFFFFFFF:  # Thread-queue sentinel.
                return
            yield LibultraThread(
                address=address,
                thread_id=self.u32(address + 0x14),
                priority=priority,
                state=self.u16(address + 0x10),
                flags=self.u16(address + 0x12),
                pc=self.u32(address + 0x11C),
                ra=self.u32(address + 0x104),
                status=self.u32(address + 0x118),
                cause=self.u32(address + 0x120),
                bad_vaddr=self.u32(address + 0x124),
                fcsr=self.u32(address + 0x12C),
            )
            address = self.u32(address + 0x0C)


def _read_exact(stream: BinaryIO, length: int, section: str) -> bytes:
    data = stream.read(length)
    if len(data) != length:
        raise StateFormatError(f"Truncated Project64 {section}")
    return data


def _read_main(stream: BinaryIO, member: str | None = None) -> Project64State:
    header = _MAGIC + _read_exact(stream, RDRAM_OFFSET - len(_MAGIC), "state header")
    (rdram_size,) = struct.unpack_from("<I", header, 4)
    if rdram_size not in (0x400000, 0x800000):
        raise StateFormatError(f"Unsupported Project64 RDRAM size: {rdram_size:#x}")
    registers = _CPU.unpack_from(header, _CPU_OFFSET)
    rdram = _read_exact(stream, rdram_size, "RDRAM")
    _read_exact(stream, _RSP_BYTES, "RSP memory")
    if stream.read(1):
        raise StateFormatError("Unexpected data after Project64 RSP memory")
    return Project64State(
        rom_info=header[8:_CPU_OFFSET],
        next_vi_timer=registers[0],
        pc=registers[1],
        gpr=registers[2:34],
        fpr=registers[34:66],
        cp0=registers[66:98],
        fpcr=registers[98:130],
        hi=registers[130],
        lo=registers[131],
        member=member,
        _rdram=rdram,
    )


def read_state(stream: BinaryIO) -> Project64State:
    """Read a trusted raw or ZIP state from the start of a seekable binary stream."""
    signature = stream.read(4)
    if signature == _MAGIC:
        return _read_main(stream)
    if not signature.startswith(b"PK"):
        raise StateFormatError("Not a Project64 3.0 main state or ZIP")
    state = None
    try:
        with zipfile.ZipFile(stream) as archive:
            for entry in archive.infolist():
                if entry.is_dir():
                    continue
                with archive.open(entry) as member:
                    if member.read(4) == _MAGIC:
                        if state is not None:
                            raise StateFormatError("ZIP contains multiple Project64 main states")
                        state = _read_main(member, entry.filename)
    except (zipfile.BadZipFile, EOFError, RuntimeError, zlib.error) as error:
        raise StateFormatError(f"Cannot read Project64 ZIP: {error}") from error
    if state is None:
        raise StateFormatError("ZIP contains no Project64 main state")
    return state


def load_state(path: str | Path) -> Project64State:
    """Open and parse a trusted local state file read-only, regardless of suffix."""
    with Path(path).open("rb") as stream:
        return read_state(stream)


def _show_dk64(state: Project64State) -> None:
    print(f"CurrentMap={state.u32(0x8076A0A8):#04x} Character={state.u8(0x8074E77C):#04x} " f"CutsceneActive={state.u8(0x807444EC):#04x}")
    fault_thread = None
    for thread in state.iter_libultra_threads(0x800100EC):
        print(
            f"Thread {thread.thread_id:2} @{thread.address:08X} State={thread.state:#x} "
            f"Flags={thread.flags:#x} PC={thread.pc:08X} RA={thread.ra:08X} "
            f"Cause={thread.cause:08X} BadVAddr={thread.bad_vaddr:08X} FCSR={thread.fcsr:08X}"
        )
        if fault_thread is None and 0 < thread.priority < 0x7F and thread.flags & 3:
            fault_thread = thread.thread_id
    print(f"DK64 fault/break thread: {fault_thread if fault_thread is not None else 'none'}")


def main(argv: list[str] | None = None) -> None:
    """Print state metadata and optional guest memory reads."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path)
    for width in (8, 16, 32):
        parser.add_argument(f"--u{width}", metavar="ADDR", action="append", type=lambda value: int(value, 0), default=[])
    parser.add_argument("--dk64", action="store_true", help="show DK64 globals and libultra thread contexts")
    args = parser.parse_args(argv)
    try:
        state = load_state(args.state)
        print(f"Main state: {state.member or 'raw'} | RDRAM: {state.rdram_size:#x} bytes at {RDRAM_OFFSET:#x}")
        if (header := state.rom_header) is not None:
            title = header[0x20:0x34].decode("ascii", errors="replace").rstrip(" \0")
            crc1, crc2 = struct.unpack_from(">II", header, 0x10)
            print(f"ROM: {title} ({crc1:08X}-{crc2:08X})")
        print(f"Saved CPU: PC={state.pc:08X} RA={state.gpr[31] & 0xFFFFFFFF:08X} NextVI={state.next_vi_timer:#x}")
        print(f"CP0: Status={state.status:08X} Cause={state.cause:08X} (ExcCode={state.exception_code}) " f"EPC={state.epc:08X} BadVAddr={state.bad_vaddr:08X}")
        for width, addresses, read in ((8, args.u8, state.u8), (16, args.u16, state.u16), (32, args.u32, state.u32)):
            for address in addresses:
                print(f"u{width}({address:#010x}) = 0x{read(address):0{width // 4}x}")
        if args.dk64:
            _show_dk64(state)
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
