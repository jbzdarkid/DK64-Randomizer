"""Offline DK64 Randomizer analysis of Project64 savestates.

Everything here reads a savestate file after the emulator wrote it; nothing talks to a
running emulator. Addresses are for the US ROM with the randomizer base hack.
"""

import argparse
import functools
import json
import re
import struct
from dataclasses import dataclass
from pathlib import Path

from pj64_state import Project64State, load_state

REPO_ROOT = Path(__file__).resolve().parents[2]
DECOMP_SYMBOLS = REPO_ROOT.parent / "dk64" / "symbol_addrs.us.txt"
DECOMP_SRC = REPO_ROOT.parent / "dk64" / "src"
RANDO_SYMBOLS = REPO_ROOT / "static" / "patches" / "symbols.json"
ENUMS_HEADER = REPO_ROOT / "base-hack" / "include" / "common_enums.h"

OS_ACTIVE_QUEUE = 0x800100EC
OS_FLAG_CPU_BREAK, OS_FLAG_FAULT = 1, 2
# __OSThreadContext stores 64-bit GPRs from OSThread+0x20, in this order.
CONTEXT_GPRS = ("at v0 v1 a0 a1 a2 a3 t0 t1 t2 t3 t4 t5 t6 t7 s0 s1 s2 s3 s4 s5 s6 s7 t8 t9 gp sp s8 ra lo hi").split()
EXCEPTION_NAMES = {
    0: "Interrupt",
    1: "TLB modification",
    2: "TLB exception on load/fetch",
    3: "TLB exception on store",
    4: "Address error on load/fetch",
    5: "Address error on store",
    6: "Bus error on fetch",
    7: "Bus error on data",
    8: "Syscall",
    9: "Breakpoint",
    10: "Reserved instruction",
    11: "Coprocessor unusable",
    12: "Arithmetic overflow",
    13: "Trap",
    15: "Floating point",
    23: "Watch",
}

# DK64 globals (base-hack/asm/symbols.asm and the dk64 decomp).
CURRENT_MAP = 0x8076A0A8
CHARACTER = 0x8074E77C
CUTSCENE_ACTIVE = 0x807444EC
CUTSCENE_INDEX = 0x807476F4
FRAME_REAL = 0x80767CC4
FRAME_LAG = 0x8076AF10
PLAYER = 0x807FBB4C
MAP_STATE = 0x8076A0B1
TRANSITION_SPEED = 0x807FD88C
LZ_FADEOUT_PROGRESS = 0x807FD888

# libnaudio synthesizer and the four compact sequence players (func_global_asm_80600D50).
N_SYN_PTR = 0x807563E4
AUDIO_HEAP = 0x8076D1E8
SEQ_PLAYERS = 0x8076BF20
SEQ_BUFFERS = 0x8076BF38
SEQ_BUFFER_SIZES = 0x807452B0
SONG_IN_WRITE_SLOT = 0x80770560
SONG_DATA = 0x80745658
SONG_OFFSETS = 0x807FFA00  # Randomizer MUSIC_MIDI_OFFSET table (ASMPatcher.py)
SONG_COUNT = 176
MUSIC_STORAGE_SIZE = 0x5DC0  # base-hack/include/music.h; slot 0 is moved there by initHack
N_ALAUDIOFRAME_HANDLER_CALL = 0x80739B18

# End-of-frame file loads (func_global_asm_8066AF40 in the decomp).
FILE_QUEUE_COUNT = 0x807F9680
FILE_QUEUE = 0x807FA8A0  # {void *src; void *dst; u8 compressed; ...} x count
FILE_QUEUE_IO = 0x807F9688  # OSIoMesg-like 0x18-byte records

# Heap (global_asm/heap.c).
HEAP_ARENAS = 0x807F0988  # HeapArenaMeta[8], 0x14 bytes each
HEAP_ARENA_COUNT = 0x807F0A28
DEFERRED_FREES = 0x807F0A58  # {HeapHeader *header; u8 frames_left; ...} x count
DEFERRED_FREE_COUNT = 0x807F5A58

# Actor update loop (func_global_asm_8067889C): it walks the loaded list setting gCurrentActorPointer
# and leaves it at the last actor processed, even if that actor deletes itself.
LOADED_ACTORS = 0x807FB930  # {Actor *actor; ...} x count, 8 bytes each
LOADED_ACTOR_COUNT = 0x807FBB34
ACTOR_LOOP_INDEX = 0x807FBB3C
CURRENT_ACTOR = 0x807FBB40
ACTOR_TYPE, ACTOR_Y_POSITION, ACTOR_UNK9C = 0x58, 0x80, 0x9C


FUNC_NAME = re.compile(r"\b(func_[A-Za-z0-9_]+?_([0-9A-F]{8}))\b")
# A definition with its original name in a comment, e.g. `int func_dk64_boot_800010C0(...) // int huft_build(...)`.
FUNC_DEFINITION = re.compile(r"^\S[^;\n]*?\b(func_[A-Za-z0-9_]+?_([0-9A-F]{8}))\s*\([^\n]*?//\s*(?:[\w*]+\s+)*?\**(\w+)\s*\(", re.M)


@functools.lru_cache(maxsize=None)
def _decomp_function_names(src: Path) -> dict[int, str]:
    """Map decomp function addresses to names.

    Every func_<segment>_<ADDR> the decomp source mentions (the name encodes the address), or the
    original name its definition is commented with.
    """
    names: dict[int, str] = {}
    original: dict[int, str] = {}
    for path in sorted(src.rglob("*.c")) if src.is_dir() else []:
        text = path.read_text(encoding="utf-8", errors="replace")
        for name, address in FUNC_NAME.findall(text):
            names.setdefault(int(address, 16), name)
        for _, address, name in FUNC_DEFINITION.findall(text):
            if not name.startswith("func_"):
                original[int(address, 16)] = name
    names.update(original)
    return names


class Symbols:
    """Nearest-preceding symbol lookup from the decomp map, the randomizer symbols.json, and decomp function names."""

    def __init__(self, decomp: Path = DECOMP_SYMBOLS, rando: Path = RANDO_SYMBOLS, src: Path = DECOMP_SRC):
        """Load the symbol tables."""
        table = {}
        if decomp.is_file():
            for line in decomp.read_text(encoding="utf-8", errors="replace").splitlines():
                m = re.match(r"\s*(\w+)\s*=\s*0x([0-9A-Fa-f]+)\s*;", line)
                if m and not m.group(1).startswith("D_"):
                    table[int(m.group(2), 16)] = m.group(1)
        if rando.is_file():
            for name, address in json.loads(rando.read_text(encoding="utf-8")).get("symbols", {}).items():
                table.setdefault(int(address), name)
        for address, name in _decomp_function_names(src).items():
            table.setdefault(address, name)
        self._addresses = sorted(table)
        self._names = table

    def describe(self, address: int) -> str:
        """Return the nearest preceding symbol (+offset) for an RDRAM address, or "" if none is near."""
        import bisect

        i = bisect.bisect_right(self._addresses, address) - 1
        if i < 0 or not 0x80000000 <= address < 0x80800000:
            return ""
        base = self._addresses[i]
        offset = address - base
        return self._names[base] if offset == 0 else f"{self._names[base]}+{offset:#x}" if offset < 0x4000 else ""


def _song_names() -> dict[int, str]:
    names = {}
    if ENUMS_HEADER.is_file():
        for line in ENUMS_HEADER.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"\s*/\*\s*0x([0-9A-Fa-f]+)\s*\*/\s*(SONG_\w+)", line)
            if m:
                names[int(m.group(1), 16)] = m.group(2)
    return names


def _f32(state: Project64State, address: int) -> float:
    return struct.unpack(">f", state.u32(address).to_bytes(4, "big"))[0]


def _in_rdram(address: int) -> bool:
    return 0x80000000 <= address < 0x80800000


@dataclass
class Finding:
    """A report finding: a severity such as "crash", "bug", or "heap", and a message."""

    severity: str
    message: str


def thread_report(state: Project64State, symbols: Symbols) -> list[dict]:
    """Describe each libultra thread's saved context, with stack code pointers for faulted ones."""
    threads = []
    for thread in state.iter_libultra_threads(OS_ACTIVE_QUEUE):
        regs = {name: state.u32(thread.address + 0x24 + 8 * i) for i, name in enumerate(CONTEXT_GPRS)}
        entry = {
            "id": thread.thread_id,
            "address": thread.address,
            "priority": thread.priority,
            "state": thread.state,
            "flags": thread.flags,
            "faulted": bool(thread.flags & (OS_FLAG_FAULT | OS_FLAG_CPU_BREAK)),
            "pc": thread.pc,
            "pc_symbol": symbols.describe(thread.pc),
            "ra": thread.ra,
            "ra_symbol": symbols.describe(thread.ra),
            "cause": thread.cause,
            "exception": EXCEPTION_NAMES.get((thread.cause >> 2) & 0x1F, f"code {(thread.cause >> 2) & 0x1F}"),
            "bad_vaddr": thread.bad_vaddr,
            "regs": regs,
        }
        if entry["faulted"] and _in_rdram(regs["sp"]):
            # Words above SP that point into code are likely return addresses of the callers.
            frames = []
            for offset in range(0, 0x400, 4):
                word = state.u32(regs["sp"] + offset)
                if 0x80000400 <= word < 0x80800000 and word & 3 == 0:
                    name = symbols.describe(word)
                    if name:
                        frames.append({"sp_offset": offset, "value": word, "symbol": name})
            entry["stack_code_pointers"] = frames[:24]
        threads.append(entry)
    return threads


def synth_report(state: Project64State, symbols: Symbols, findings: list[Finding]) -> dict:
    """Walk the n_syn synth client list, flagging clients whose handler is not in RDRAM."""
    syn = state.u32(N_SYN_PTR)
    report = {"n_syn": syn, "clients": []}
    if not _in_rdram(syn):
        findings.append(Finding("error", f"n_syn pointer {syn:#010x} is not in RDRAM"))
        return report
    report["cur_samples"] = state.u32(syn + 0x1C)
    client, seen = state.u32(syn), set()
    while client and len(seen) < 32:
        if client in seen or not _in_rdram(client):
            findings.append(Finding("error", f"synth client list broken at {client:#010x}"))
            break
        seen.add(client)
        handler = state.u32(client + 8)
        report["clients"].append(
            {
                "address": client,
                "next": state.u32(client),
                "client_data": state.u32(client + 4),
                "handler": handler,
                "handler_symbol": symbols.describe(handler),
                "samples_left": state.u32(client + 0x10),
            }
        )
        if not _in_rdram(handler):
            findings.append(
                Finding(
                    "crash",
                    f"synth client {client:#010x} has handler {handler:#010x}; n_alAudioFrame calls it at "
                    f"{N_ALAUDIOFRAME_HANDLER_CALL:#010x} (crash screen RA {N_ALAUDIOFRAME_HANDLER_CALL + 8:#010x})",
                )
            )
        client = state.u32(client)
    return report


def music_report(state: Project64State, findings: list[Finding]) -> dict:
    """Report the music slots and flag songs whose copy is larger than their slot's buffer."""
    names = _song_names()
    slots = []
    for slot in range(4):
        buffer = state.u32(SEQ_BUFFERS + 4 * slot)
        player = state.u32(SEQ_PLAYERS + 4 * slot)
        nominal = state.u32(SEQ_BUFFER_SIZES + 4 * slot)
        song = state.u8(SONG_IN_WRITE_SLOT + slot)
        # Slot 0 is relocated to the base hack's music_storage; the others keep the audio-heap layout
        # where the 0x8C-byte sequence player directly follows its song buffer.
        capacity = MUSIC_STORAGE_SIZE if slot == 0 else player - buffer
        start, end = state.u32(SONG_OFFSETS + 4 * song), state.u32(SONG_OFFSETS + 4 * song + 4)
        copy_size = (end - start + 1) & ~1
        handler = state.u32(player + 8)
        entry = {
            "slot": slot,
            "buffer": buffer,
            "nominal_size": nominal,
            "capacity": capacity,
            "player": player,
            "player_handler": handler,
            "player_next": state.u32(player),
            "song": song,
            "song_name": names.get(song, ""),
            "song_copy_size": copy_size,
        }
        slots.append(entry)
        if slot and copy_size > capacity:
            findings.append(
                Finding(
                    "crash" if handler == 0 else "warning",
                    f"music slot {slot} holds song {song:#04x} {names.get(song, '')}: the loader DMAs {copy_size:#x} bytes "
                    f"into a {capacity:#x}-byte region, overwriting sequence player {player:#010x} (handler now {handler:#010x})",
                )
            )
    # Static check: every song routed to an undersized slot (independent of what is playing now).
    oversize = []
    for song in range(SONG_COUNT):
        slot = (state.u16(SONG_DATA + 2 * song) >> 1) & 3
        size = (state.u32(SONG_OFFSETS + 4 * song + 4) - state.u32(SONG_OFFSETS + 4 * song) + 1) & ~1
        if slot and size > slots[slot]["capacity"]:
            oversize.append({"song": song, "name": names.get(song, ""), "slot": slot, "copy_size": size})
    return {"slots": slots, "oversize_songs": oversize}


def _heap_header(state: Project64State, block: int) -> list[int] | None:
    """Return the 0x10-byte DK64 heap header in front of a block: prev, size, next|status byte (+0xB), prev-free."""
    return [state.u32(block - 0x10 + i) for i in range(0, 0x10, 4)] if _in_rdram(block - 0x10) else None


def heap_report(state: Project64State, findings: list[Finding]) -> dict:
    """Walk every heap arena physically and through its free list, plus the deferred-free list.

    Layout (global_asm/heap.c): each block has a 0x10-byte header {prev physical header, data size,
    next free header (byte +0xB is a status byte for allocated blocks), prev free header}; an arena
    {index, start, free-list head, byte size, chunk size} ends with a sentinel header. Frees are
    usually deferred: {header, frames left} records are flushed by func_global_asm_80611730.
    """
    arenas = []
    blocks: dict[int, int] = {}
    free: set[int] = set()
    for a in range(min(state.u32(HEAP_ARENA_COUNT), 8)):
        meta = HEAP_ARENAS + 0x14 * a
        start, head, size = state.u32(meta + 4), state.u32(meta + 8), state.u32(meta + 0xC)
        end = start + size - 0x10
        arena = {"index": a, "start": start, "end": end, "blocks": 0, "free_blocks": 0, "free_bytes": 0, "largest_free": 0}
        header, prev = start, None
        while header < end:
            block_size = state.u32(header + 4)
            if (prev is not None and state.u32(header) != prev) or block_size & 0xF or header + 0x10 + block_size > end:
                findings.append(Finding("heap", f"arena {a}: physical chain broken at header {header:#010x} (prev {state.u32(header):#010x}, size {block_size:#x})"))
                break
            blocks[header] = block_size
            arena["blocks"] += 1
            prev, header = header, header + 0x10 + block_size
        node, prev, seen = head, 0, set()
        while node and node not in seen and len(seen) < 0x10000:
            seen.add(node)
            if node not in blocks:
                owner = next((h for h, n in blocks.items() if h < node < h + 0x10 + n), None)
                where = f"inside block {owner:#010x} (size {blocks[owner]:#x})" if owner else "outside any block"
                findings.append(Finding("heap", f"arena {a}: free-list node {node:#010x} is not a block header; it lies {where}"))
            elif state.u32(node + 0xC) != prev:
                findings.append(Finding("heap", f"arena {a}: free-list node {node:#010x} has prev-free {state.u32(node + 0xC):#010x}, expected {prev:#010x}"))
            free.add(node)
            arena["free_blocks"] += 1
            arena["free_bytes"] += blocks.get(node, 0)
            arena["largest_free"] = max(arena["largest_free"], blocks.get(node, 0))
            prev, node = node, state.u32(node + 8)
        arenas.append(arena)

    deferred = []
    headers_seen: dict[int, int] = {}
    for i in range(min(state.u32(DEFERRED_FREE_COUNT), 0xA00)):
        header, frames = state.u32(DEFERRED_FREES + 8 * i), state.u8(DEFERRED_FREES + 8 * i + 4)
        deferred.append({"header": header, "frames_left": frames})
        if header in headers_seen:
            findings.append(Finding("heap", f"deferred-free list holds header {header:#010x} twice (entries {headers_seen[header]} and {i})"))
        headers_seen[header] = i
        if header in free:
            findings.append(Finding("heap", f"deferred free {i} targets header {header:#010x}, which is already on a free list"))
        elif header not in blocks:
            findings.append(Finding("heap", f"deferred free {i} targets {header:#010x}, which is not a block header"))
    return {"arenas": arenas, "deferred_frees": deferred, "free_headers": sorted(free)}


def _owning_block(state: Project64State, address: int) -> tuple[int, int] | None:
    """(header, data size) of the heap block whose header or data contains address."""
    for a in range(min(state.u32(HEAP_ARENA_COUNT), 8)):
        meta = HEAP_ARENAS + 0x14 * a
        header, end = state.u32(meta + 4), state.u32(meta + 4) + state.u32(meta + 0xC) - 0x10
        if not header <= address < end:
            continue
        while header < end:
            size = state.u32(header + 4)
            if size & 0xF or header + 0x10 + size > end:
                return None
            if address < header + 0x10 + size:
                return header, size
            header += 0x10 + size
    return None


def actor_report(state: Project64State, queue: dict, heap: dict, findings: list[Finding]) -> dict:
    """Report loaded actors and whether gCurrentActorPointer still points at one of them.

    Code that runs outside the actor loop (e.g. Tag Anywhere's clearTagSlide -> func_global_asm_806CDD24)
    can write through gCurrentActorPointer: `gCurrentActorPointer->unk9C = gCurrentActorPointer->y_position`.
    If the last actor the loop processed was deleted, that write lands in freed (and maybe reused) heap.
    """
    count = state.u16(LOADED_ACTOR_COUNT)
    actors = [state.u32(LOADED_ACTORS + 8 * i) for i in range(min(count, 0x40))]
    current = state.u32(CURRENT_ACTOR)
    report = {
        "loaded": [{"actor": a, "type": state.u32(a + ACTOR_TYPE) if _in_rdram(a) else None} for a in actors],
        "loop_index": state.u16(ACTOR_LOOP_INDEX),
        "current": current,
        "current_is_loaded": current in actors,
    }
    if not _in_rdram(current) or current in actors:
        return report
    target = current + ACTOR_UNK9C
    header = _owning_block(state, target)
    y_word, unk9c_word = state.u32(current + ACTOR_Y_POSITION), state.u32(target)
    # Match queued source buffers by the DMA'd range: the heap walk can fail once inflate has overrun a buffer.
    users = [f"file load {i} src" for i, e in enumerate(queue["entries"]) if e["src"] <= target < e["src"] + e["io"][4]]
    report.update(
        {
            "current_block": header,
            "current_block_free": header is not None and header[0] in heap["free_headers"],
            "current_y_word": y_word,
            "current_unk9c_word": unk9c_word,
            "current_unk9c_queue_users": users,
        }
    )
    where = "a block the heap walk could not reach"
    if header is not None:
        where = f"heap block {header[0]:#010x} (data {header[0] + 0x10:#010x}, {'free' if report['current_block_free'] else 'allocated'})"
    if users:
        where += f", used by queued {', '.join(users)}"
    findings.append(
        Finding(
            "bug",
            f"gCurrentActorPointer {current:#010x} is not a loaded actor (loop index {report['loop_index']}, {count} loaded); " f"its +0x9C now lies in {where}",
        )
    )
    live = users or (header is not None and not report["current_block_free"])
    if live and y_word == unk9c_word and y_word != 0:
        findings.append(
            Finding(
                "bug",
                f"stale gCurrentActorPointer write: [{current + ACTOR_UNK9C:#010x}] == [{current + ACTOR_Y_POSITION:#010x}] == {y_word:#010x}, "
                f"the `unk9C = y_position` copy (Tag Anywhere -> clearTagSlide -> func_global_asm_806CDD24) into a live block",
            )
        )
    return report


def file_queue_report(state: Project64State, findings: list[Finding]) -> dict:
    """Report the file load queue, flagging compressed sources that lack a gzip header."""
    count = state.u32(FILE_QUEUE_COUNT)
    entries = []
    for i in range(min(count, 0xC0)):
        entry = FILE_QUEUE + 12 * i
        io = FILE_QUEUE_IO + 0x18 * i
        src, dst, compressed = state.u32(entry), state.u32(entry + 4), state.u8(entry + 8)
        head = state.u32(src) if _in_rdram(src) else None
        entries.append(
            {
                "src": src,
                "dst": dst,
                "compressed": compressed,
                "src_head": head,
                "src_heap_header": _heap_header(state, src),
                "dst_heap_header": _heap_header(state, dst),
                "io": [state.u32(io + j) for j in range(0, 0x18, 4)],
            }
        )
        if compressed and (head is None or head >> 16 != 0x1F8B):
            findings.append(Finding("crash", f"queued file load {i}: compressed source {src:#010x} does not start with a gzip header ({head})"))
    if count > 0xC0:
        findings.append(Finding("error", f"file load queue count {count:#x} is out of range"))
    return {"count": count, "entries": entries}


def check_queue_against_rom(state: Project64State, queue: dict, rom: bytes, findings: list[Finding]) -> None:
    """Compare every queued compressed source buffer with the ROM bytes its PI DMA read."""
    for i, entry in enumerate(queue["entries"]):
        dev, size = entry["io"][3], entry["io"][4]
        if not entry["compressed"] or dev + size > len(rom) or not _in_rdram(entry["src"]):
            continue
        diffs = [k for k in range(0, size & ~3, 4) if state.u32(entry["src"] + k) != int.from_bytes(rom[dev + k : dev + k + 4], "big")]
        entry["src_words_differing_from_rom"] = [(entry["src"] + k, state.u32(entry["src"] + k)) for k in diffs[:8]]
        if diffs:
            words = ", ".join(f"{entry['src'] + k:#010x}={state.u32(entry['src'] + k):#010x}" for k in diffs[:4])
            findings.append(Finding("crash", f"queued file load {i} (ROM {dev:#x}+{size:#x}): {len(diffs)} source words changed after the DMA: {words}"))


def analyze(state: Project64State, symbols: Symbols | None = None, rom: bytes | None = None) -> dict:
    """Return a JSON-serialisable summary of a DK64 Randomizer savestate (pass the ROM to check queued DMAs)."""
    symbols = symbols or Symbols()
    findings: list[Finding] = []
    player = state.u32(PLAYER)
    game = {
        "map": state.u32(CURRENT_MAP),
        "character": state.u8(CHARACTER),
        "cutscene_active": state.u8(CUTSCENE_ACTIVE),
        "cutscene_index": state.u16(CUTSCENE_INDEX),
        "map_state": state.u8(MAP_STATE),
        "frame_real": state.u32(FRAME_REAL),
        "frame_lag": state.u32(FRAME_LAG),
        "transition_speed": _f32(state, TRANSITION_SPEED),
        "lz_fadeout_progress": _f32(state, LZ_FADEOUT_PROGRESS),
        "player": player,
    }
    if _in_rdram(player):
        game.update(
            {
                "player_pos": [round(_f32(state, player + o), 2) for o in (0x7C, 0x80, 0x84)],
                "player_control_state": state.u8(player + 0x154),
            }
        )
    threads = thread_report(state, symbols)
    for thread in threads:
        if thread["faulted"]:
            findings.append(
                Finding(
                    "crash",
                    f"thread {thread['id']} faulted: {thread['exception']} at PC {thread['pc']:#010x} "
                    f"{thread['pc_symbol']} RA {thread['ra']:#010x} {thread['ra_symbol']} BadVAddr {thread['bad_vaddr']:#010x}",
                )
            )
    report = {
        "cpu": {"pc": state.pc, "ra": state.gpr[31] & 0xFFFFFFFF, "cause": state.cause, "epc": state.epc},
        "game": game,
        "threads": threads,
        "synth": synth_report(state, symbols, findings),
        "music": music_report(state, findings),
        "file_queue": file_queue_report(state, findings),
        "heap": heap_report(state, findings),
    }
    report["actors"] = actor_report(state, report["file_queue"], report["heap"], findings)
    if rom is not None:
        check_queue_against_rom(state, report["file_queue"], rom, findings)
    report["findings"] = [f.__dict__ for f in findings]
    report["crashed"] = any(f.severity == "crash" for f in findings)
    return report


def format_report(report: dict) -> str:
    """Format an analyze() report as human-readable text."""
    g = report["game"]
    lines = [
        f"map={g['map']:#04x} character={g['character']} cutscene_active={g['cutscene_active']} "
        f"cutscene_index={g['cutscene_index']:#x} frame_real={g['frame_real']} frame_lag={g['frame_lag']} "
        f"pos={g.get('player_pos')} control_state={g.get('player_control_state', 0):#x}",
    ]
    for slot in report["music"]["slots"]:
        lines.append(
            f"music slot {slot['slot']}: song {slot['song']:#04x} {slot['song_name']:<24} copy {slot['song_copy_size']:#06x} "
            f"/ capacity {slot['capacity']:#06x}; player {slot['player']:#010x} handler {slot['player_handler']:#010x}"
        )
    clients = " -> ".join(f"{c['address']:08X}[{c['handler']:08X}]" for c in report["synth"]["clients"])
    lines.append(f"synth clients: {clients}")
    oversize = report["music"]["oversize_songs"]
    if oversize:
        lines.append(f"{len(oversize)} songs are larger than their music slot (e.g. {oversize[0]['name']} {oversize[0]['copy_size']:#x} in slot {oversize[0]['slot']})")
    queue = report["file_queue"]
    lines.append(f"file load queue: {queue['count']} entries")
    for e in queue["entries"]:
        head = f"{e['src_head']:08X}" if e["src_head"] is not None else "--------"
        lines.append(f"    {e['src']:08X} -> {e['dst']:08X} compressed={e['compressed']} src[0]={head} src_hdr={e['src_heap_header']} dst_hdr={e['dst_heap_header']}")
    heap = report["heap"]
    for arena in heap["arenas"]:
        lines.append(
            f"heap arena {arena['index']}: {arena['start']:08X}-{arena['end']:08X} blocks={arena['blocks']} free={arena['free_blocks']} "
            f"({arena['free_bytes']:#x} bytes, largest {arena['largest_free']:#x})"
        )
    lines.append(f"deferred frees pending: {len(heap['deferred_frees'])}")
    actors = report["actors"]
    loaded = " ".join(f"{a['actor']:08X}:{a['type'] if a['type'] is None else hex(a['type'])}" for a in actors["loaded"])
    lines.append(f"actors ({len(actors['loaded'])}, loop index {actors['loop_index']}): {loaded}")
    lines.append(f"gCurrentActorPointer {actors['current']:08X} {'(loaded)' if actors['current_is_loaded'] else '(NOT a loaded actor)'}")
    for thread in report["threads"]:
        if thread["faulted"]:
            regs = " ".join(f"{k}={v:08X}" for k, v in thread["regs"].items())
            lines.append(f"thread {thread['id']} context: {regs}")
            for frame in thread.get("stack_code_pointers", []):
                lines.append(f"    sp+{frame['sp_offset']:#05x}: {frame['value']:08X} {frame['symbol']}")
    for finding in report["findings"]:
        lines.append(f"[{finding['severity'].upper()}] {finding['message']}")
    lines.append("CRASHED" if report["crashed"] else "no crash detected")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    """Print a report for each savestate, optionally writing all reports to JSON."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("states", nargs="+", type=Path)
    parser.add_argument("--rom", type=Path, help="ROM the states belong to; enables checking queued DMA buffers against it")
    parser.add_argument("--json", type=Path, help="write the full reports to this JSON file")
    args = parser.parse_args(argv)
    symbols = Symbols()
    rom = args.rom.read_bytes() if args.rom else None
    reports = {}
    for path in args.states:
        report = analyze(load_state(path), symbols, rom)
        reports[str(path)] = report
        print(f"== {path}\n{format_report(report)}\n")
    if args.json:
        args.json.write_text(json.dumps(reports, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
