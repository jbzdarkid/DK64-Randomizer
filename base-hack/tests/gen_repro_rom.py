"""Generate a DK64R ROM locally with the same file layout the website produces.

Mirrors the server fill (worker/tasks.py generate_seed) and the browser patch
(randomizer/Patching/ApplyLocal.py patching_response): base-hack ROM (dk64.z64 +
shrink-dk64.bps) -> ApplyRandomizer -> recalculatePointerJSON -> truncateFiles ->
security value -> CRC. The browser's cosmetic pass needs the DOM and is skipped.

Settings: the base_hack_test.py settings string plus Tag Anywhere, every starting move,
all 5 Kongs (Lanky first), vanilla level order, open lobbies, B. Lockers 0, Fungi night.
Needs a CPython built against stock zlib, not zlib-ng (e.g. 3.13; 3.14+ on Windows uses zlib-ng).

    python base-hack/tests/gen_repro_rom.py --name ta-attic-start-autoskip --start-exit ForestMainToAttic
"""

import argparse
import copy
import hashlib
import json
import os
import re
import subprocess
import sys
import zlib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
os.chdir(REPO)  # js.py and LocalROM load static/ and dk64.z64 relative to the repo root
sys.path.insert(0, str(REPO))

from randomizer.Enums.Settings import ExtraCutsceneSkips, RandomStartingRegion, SettingsMap  # noqa: E402
from randomizer.Enums.Transitions import Transitions  # noqa: E402
from randomizer.Fill import Generate_Spoiler  # noqa: E402
from randomizer.Lists.Item import StartingMoveOptions  # noqa: E402
from randomizer.Patching import ApplyRandomizer  # noqa: E402
from randomizer.Patching.Library.Generic import recalculatePointerJSON  # noqa: E402
from randomizer.Patching.MirrorMode import truncateFiles  # noqa: E402
from randomizer.Patching.Patcher import LocalROM  # noqa: E402
from randomizer.proto_gen import fill_result_pb2  # noqa: E402
from randomizer.ProtoSerializer import settings_string_to_form_data  # noqa: E402
from randomizer.Settings import Settings  # noqa: E402
from randomizer.Spoiler import Spoiler  # noqa: E402

POINTER_OFFSET = 0x101C50
MUSIC_MIDI_TABLE = 0
SONGS_TO_PRINT = (0x12, 0x0F, 0x28, 0x2B, 0x22, 0x97)
ROM_DATA = 0x1FED020  # Settings.rom_data
STARTING_MAP = ROM_DATA + 0x10C  # followed by starting_exit (variable_space_structs.h)


def cleanup_settings(settings):
    """Convert form values to enums exactly like worker/tasks.py (which imports rq/opentelemetry)."""
    for k, v in settings.items():
        if k in SettingsMap:
            if type(v) is list:
                settings[k] = [SettingsMap[k](val) if type(val) is int else SettingsMap[k][val] for val in v if val is not None]
            elif type(v) is int:
                settings[k] = SettingsMap[k](v)
            else:
                try:
                    settings[k] = SettingsMap[k][v]
                except Exception:
                    pass
    return settings


def plando_payload(start_exit: Transitions) -> dict:
    """Return what ui/plando_validation.populate_plando_options sends when only the starting location is chosen."""
    return {
        "plando_101": False,
        "plando_starting_exit": int(start_exit),
        "plando_starting_kongs_selected": [-1],
        **{f"plando_level_order_{i}": -1 for i in range(8)},
        **{f"plando_krool_order_{i}": -1 for i in range(5)},
        **{f"plando_boss_order_{i}": -1 for i in range(7)},
        **{f"plando_boss_kong_{i}": -1 for i in range(7)},
        **{f"plando_helm_order_{i}": -1 for i in range(5)},
        **{f"plando_place_{x}": False for x in ("arenas", "crates", "fairies", "kasplats", "patches", "tns", "wrinkly")},
        "locations": {},
        "prices": {},
        "plando_bonus_barrels": {},
        "plando_battle_arenas": {},
        "plando_dirt_patches": [],
        "plando_fairies": [],
        "plando_kasplats": {},
        "plando_melon_crates": [],
        "plando_wrinkly_doors": {},
        "plando_tns_portals": {},
        "hints": {},
    }


def build_form(seed: str, cutscene_skips: str, start_exit: str | None) -> dict:
    """Build the website form data. Key order matters: Settings seeds its RNG with json.dumps(form)."""
    settings_string = re.search(r'settings_string = "([^"]+)"', (REPO / "base_hack_test.py").read_text()).group(1)
    form = settings_string_to_form_data(settings_string)
    form.update(
        {
            "seed": seed,
            "generate_spoilerlog": True,
            "enable_tag_anywhere": 2,  # on
            # Every move, including all 3 progressive slams (blue switches need Super Simian Slam)
            "starting_moves_list_1": [int(x) for x in StartingMoveOptions],
            "starting_moves_list_count_1": len(StartingMoveOptions),
            "starting_moves_list_2": [],
            "starting_moves_list_count_2": 0,
            "starting_moves_list_3": [],
            "starting_moves_list_count_3": 0,
            "starting_moves_list_4": [],
            "starting_moves_list_count_4": 0,
            "starting_moves_list_5": [],
            "starting_moves_list_count_5": 0,
            "starting_kongs_count": 5,
            "starting_random": False,
            "starting_kong": 2,  # Lanky
            "level_randomization": 0,  # vanilla level order -> vanilla switch strengths
            "alter_switch_allocation": False,
            "switchsanity_enabled": False,
            "dk_portal_location_rando_v2": 0,
            "tns_location_rando": False,
            "open_lobbies": True,
            "blocker_selection_behavior": 0,  # pre-selected
            **{f"blocker_{i}": 0 for i in range(8)},
            "fungi_time": 2,  # night (the attic entrance is night-only)
        }
    )
    form["more_cutscene_skips"] = int(ExtraCutsceneSkips[cutscene_skips])
    if start_exit:
        # RandomizeStartingLocation only runs when random starting location is on, and only "all" searches level regions.
        form["random_starting_region_new"] = int(RandomStartingRegion.all)
        form["enable_plandomizer"] = True
        form["plandomizer_data"] = plando_payload(Transitions[start_exit])
    return form


def generate(form: dict):
    """Run the fill like worker.tasks.generate_seed. Returns (fill proto bytes, spoiler, original settings json)."""
    original_settings_json = json.dumps({k: v for k, v in form.items() if k != "seed"})
    settings = Settings(cleanup_settings(copy.deepcopy(form)))
    patch_bytes, spoiler, _ = Generate_Spoiler(Spoiler(settings))
    return patch_bytes, spoiler, original_settings_json


def patch_rom(patch_bytes: bytes, original_settings_json: str) -> bytes:
    """Apply the fill to the base-hack ROM in the same order as ApplyLocal.patching_response."""
    fill = fill_result_pb2.FillResult()
    fill.ParseFromString(patch_bytes)
    settings = Settings(json.loads(original_settings_json))
    rom = LocalROM()
    rom_size = len(rom.rom.getbuffer())
    ApplyRandomizer.patching_response(fill, settings, rom)
    recalculatePointerJSON(rom)
    truncateFiles(rom)
    rom.seek(0x3154)  # ROM.fixSecurityValue
    rom.write(0)
    return bytes(rom.rom.getbuffer()[:rom_size])


def n64_crc(rom: bytes) -> tuple[int, int]:
    """CIC-NUS-6105 checksum (base-hack/build/crc.py)."""
    t1 = t2 = t3 = t4 = t5 = t6 = 0xDF26F436
    for n in range(0, 0x100000, 4):
        d = int.from_bytes(rom[0x1000 + n : 0x1004 + n], "big")
        if (t6 + d) & 0xFFFFFFFF < t6:
            t4 = (t4 + 1) & 0xFFFFFFFF
        t6 = (t6 + d) & 0xFFFFFFFF
        t3 ^= d
        r = ((d << (d & 0x1F)) | (d >> (32 - (d & 0x1F)))) & 0xFFFFFFFF
        t5 = (t5 + r) & 0xFFFFFFFF
        t2 = t2 ^ r if t2 > d else t2 ^ t6 ^ d
        boot = 0x750 + (n & 0xFF)
        t1 = (t1 + (int.from_bytes(rom[boot : boot + 4], "big") ^ d)) & 0xFFFFFFFF
    return t6 ^ t4 ^ t3, t5 ^ t2 ^ t1


def read_tables(rom: bytes) -> list[list[tuple[int, int]]]:
    """Return [(file_start, file_end)] for every pointer table, as truncateFiles reads them."""

    def u32(addr):
        return int.from_bytes(rom[addr : addr + 4], "big")

    tables = []
    for table in range(32):
        count = u32(POINTER_OFFSET + 0x80 + table * 4)
        head = POINTER_OFFSET + u32(POINTER_OFFSET + table * 4)
        ptrs = [POINTER_OFFSET + (u32(head + i * 4) & 0x7FFFFFFF) for i in range(count + 1)] if count else []
        tables.append(list(zip(ptrs, ptrs[1:])))
    return tables


def verify(rom: bytes, spoiler_json: str) -> bool:
    """Print layout/header/start-location checks. Returns False if any hard check fails."""
    ok = True
    tables = read_tables(rom)

    sizes = {song: end - start for song, (start, end) in enumerate(tables[MUSIC_MIDI_TABLE])}
    print("  MusicMIDI sizes: " + ", ".join(f"{song:#04x}={sizes[song]:#x}" for song in SONGS_TO_PRINT))
    padded = [hex(song) for song, size in sizes.items() if size in (0x1388, 0x1B58, 0x5DC0)]
    print(f"  MusicMIDI songs still at padded sizes (0x1388/0x1B58/0x5DC0): {len(padded)}{' e.g. ' + ', '.join(padded[:8]) if padded else ''}")
    ok &= not padded

    overruns = []
    bad_gzip = []
    first_files = sorted(t[0][0] for t in tables if t)
    for table in range(26):
        files = tables[table]
        if not files:
            continue
        next_start = next((start for start in first_files if start > files[0][0]), None)
        if next_start is not None and files[-1][1] > next_start:
            overruns.append(f"table {table}: ends {files[-1][1]:#x} > next table's first file {next_start:#x}")
        for index, (start, end) in enumerate(files):
            if end - start >= 2 and rom[start : start + 2] == b"\x1f\x8b":
                try:
                    zlib.decompress(rom[start:end], 15 + 32)
                except zlib.error as err:
                    bad_gzip.append(f"table {table} file {index:#x}: {err}")
    print(f"  Pointer table overruns: {overruns or 'none'}")
    print(f"  Gzip files failing to decompress: {bad_gzip or 'none'}")
    ok &= not overruns and not bad_gzip

    stored_crc = (int.from_bytes(rom[0x10:0x14], "big"), int.from_bytes(rom[0x14:0x18], "big"))
    crc_ok = stored_crc == n64_crc(rom)
    print(f"  Header {rom[:4].hex(' ')}, CRC {stored_crc[0]:08X} {stored_crc[1]:08X} ({'valid' if crc_ok else 'INVALID'}), security byte {rom[0x3154]:#04x}")
    ok &= rom[:4] == b"\x80\x37\x12\x40" and crc_ok

    spoiler = json.loads(spoiler_json)
    form = settings_string_to_form_data(spoiler["Settings"]["Settings String"])
    print(
        f"  Spoiler: Tag Anywhere={spoiler['Settings']['Tag Anywhere']}, "
        f"more_cutscene_skips={ExtraCutsceneSkips(form['more_cutscene_skips']).name}, Game Start={spoiler.get('Game Start', 'vanilla')}"
    )
    print(f"  ROM starting_map={rom[STARTING_MAP]:#04x} starting_exit={rom[STARTING_MAP + 1]:#04x}")
    return ok


def main():
    """Entry point."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out-dir", type=Path, default=Path.home() / "dk64-ta-repro" / "roms")
    parser.add_argument("--seed", default="64064")
    parser.add_argument("--cutscene-skips", choices=[x.name for x in ExtraCutsceneSkips], default="auto")
    parser.add_argument("--start-exit", choices=[x.name for x in Transitions], metavar="TRANSITION_NAME", help="plando starting location, e.g. ForestMainToAttic")
    parser.add_argument("--name", required=True, help="output basename")
    args = parser.parse_args()

    # truncateFiles recompresses every gzip file in place; zlib-ng (CPython 3.14+ on Windows) output is larger and overruns tables.
    if "ng" in zlib.ZLIB_RUNTIME_VERSION:
        sys.exit(f"zlib {zlib.ZLIB_RUNTIME_VERSION} is zlib-ng; run with a CPython built against stock zlib (e.g. 3.13).")

    form = build_form(args.seed, args.cutscene_skips, args.start_exit)
    patch_bytes, spoiler, original_settings_json = generate(form)
    rom = patch_rom(patch_bytes, original_settings_json)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    rom_path = args.out_dir / f"{args.name}.z64"
    rom_path.write_bytes(rom)
    subprocess.run([str(REPO / "base-hack" / "build" / "n64crc.exe"), str(rom_path)], check=True, stdout=subprocess.DEVNULL)
    (args.out_dir / f"{args.name}-spoiler.json").write_text(spoiler.json)

    rom = rom_path.read_bytes()
    print(f"{rom_path} ({len(rom)} bytes, md5 {hashlib.md5(rom).hexdigest()})")
    if not verify(rom, spoiler.json):
        sys.exit("verification failed")


if __name__ == "__main__":
    main()
