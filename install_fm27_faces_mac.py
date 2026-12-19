#!/usr/bin/env python3
import argparse
import hashlib
import os
import re
import shutil
import struct
import subprocess
import sys
import zlib
from pathlib import Path


DEFAULT_PACK_DIR = Path(__file__).resolve().parent
CACHE_DIRS = (
    Path.home()
    / "Library/Application Support/Sports Interactive/Football Manager 27/com.unity.addressables",
    Path.home()
    / "Library/Application Support/com.SportsInteractive.FootballManager27/com.unity.addressables",
)
DEFAULT_BACKUP_DIR = Path.home() / "Documents/FM27-Photoreal-Backup"
BUNDLE_NAME = "portraits_assets_all.bundle"
CATALOG_NAME = "catalog_info.bin"
CATALOG_HASH_NAME = "catalog_info.hash"
ORIGINALS = {
    (191505968, 108004900),
    (2591666736, 115125650),
    (4188161225, 107034823),
}
KNOWN_PACKS = {
    (1069530745, 526124666),
    (4211877285, 535426723),
    (1631424737, 538053648),
    (207957275, 541674728),
    (2306523613, 545867435),
    (1572802924, 552863947),
    (2332295765, 557923949),
    (2304641106, 561879355),
    (185029296, 565213193),
    (613973067, 566768161),
    (3786157382, 602510838),
    (3519670580, 605985101),
    (1041513218, 563653204),
}
MOD_CRC = 1041513218
MOD_SIZE = 563653204
MARKERS = (
    b"\\" + BUNDLE_NAME.encode("ascii"),
    b"/" + BUNDLE_NAME.encode("ascii"),
)


def read_exact(stream, size):
    data = stream.read(size)
    if len(data) != size:
        raise ValueError("unexpected end of bundle")
    return data


def read_be(stream, size):
    return int.from_bytes(read_exact(stream, size), "big")


def read_zstring(stream):
    data = bytearray()
    while True:
        value = stream.read(1)
        if not value:
            raise ValueError("unexpected end of string")
        if value == b"\0":
            return bytes(data)
        data.extend(value)


def lz4_decode(src, raw_size):
    output = bytearray()
    pos = 0
    while pos < len(src):
        token = src[pos]
        pos += 1
        literal_length = token >> 4
        if literal_length == 15:
            while True:
                value = src[pos]
                pos += 1
                literal_length += value
                if value != 255:
                    break
        output.extend(src[pos : pos + literal_length])
        pos += literal_length
        if pos >= len(src):
            break
        offset = int.from_bytes(src[pos : pos + 2], "little")
        pos += 2
        match_length = token & 15
        if match_length == 15:
            while True:
                value = src[pos]
                pos += 1
                match_length += value
                if value != 255:
                    break
        match_length += 4
        if offset == 0 or offset > len(output):
            raise ValueError("bad LZ4 offset")
        for _ in range(match_length):
            output.append(output[-offset])
    if len(output) != raw_size:
        raise ValueError("bad LZ4 block size")
    return output


def unity_crc(path):
    """Compute the CRC32 of the bundle's uncompressed contained files."""
    with path.open("rb") as stream:
        if read_zstring(stream) != b"UnityFS":
            raise ValueError("not a UnityFS bundle")
        version = read_be(stream, 4)
        read_zstring(stream)
        read_zstring(stream)
        read_be(stream, 8)
        info_packed = read_be(stream, 4)
        info_size = read_be(stream, 4)
        flags = read_be(stream, 4)
        if version >= 7:
            stream.seek((stream.tell() + 15) // 16 * 16)
        after = stream.tell()
        if flags & 0x80:
            stream.seek(-info_packed, os.SEEK_END)
        packed = read_exact(stream, info_packed)
        if not flags & 0x80:
            after = stream.tell()
        compression = flags & 0x3F
        if compression == 0:
            info = packed[:info_size]
        elif compression in (2, 3):
            info = lz4_decode(packed, info_size)
        else:
            raise ValueError("unsupported block info compression")
        stream.seek(after)
        if flags & 0x200:
            stream.seek((stream.tell() + 15) // 16 * 16)

        pos = 16
        block_count = int.from_bytes(info[pos : pos + 4], "big")
        pos += 4
        blocks = []
        total = 0
        for _ in range(block_count):
            raw_size = int.from_bytes(info[pos : pos + 4], "big")
            packed_size = int.from_bytes(info[pos + 4 : pos + 8], "big")
            block_flags = int.from_bytes(info[pos + 8 : pos + 10], "big")
            pos += 10
            blocks.append((raw_size, packed_size, block_flags))
            total += raw_size
        node_count = int.from_bytes(info[pos : pos + 4], "big")
        pos += 4
        expected = 0
        for _ in range(node_count):
            offset = int.from_bytes(info[pos : pos + 8], "big")
            size = int.from_bytes(info[pos + 8 : pos + 16], "big")
            pos += 20
            if offset != expected:
                raise ValueError("non-contiguous bundle nodes")
            while info[pos] != 0:
                pos += 1
            pos += 1
            expected = offset + size
        if expected != total:
            raise ValueError("bundle nodes do not match blocks")

        crc = 0
        for raw_size, packed_size, block_flags in blocks:
            packed = read_exact(stream, packed_size)
            compression = block_flags & 0x3F
            if compression == 0:
                raw = packed[:raw_size]
            elif compression in (2, 3):
                raw = lz4_decode(packed, raw_size)
            else:
                raise ValueError("unsupported block compression")
            crc = zlib.crc32(raw, crc)
        return crc & 0xFFFFFFFF


def find_entries(data):
    matches = []
    for marker in MARKERS:
        start = 0
        while True:
            index = data.find(marker, start)
            if index < 0:
                break
            matches.append((index, marker))
            start = index + 1
    return matches


def read_entry(data):
    matches = find_entries(data)
    if len(matches) != 1:
        return None
    index, marker = matches[0]
    length_offset = index + len(marker) + 16
    value_offset = length_offset + 4 + 32 + 8
    if index <= 0 or value_offset + 8 > len(data):
        return None
    if struct.unpack_from("<I", data, length_offset)[0] != 32:
        return None
    crc, size = struct.unpack_from("<II", data, value_offset)
    state = (
        "Original"
        if (crc, size) in ORIGINALS
        else "Mod"
        if (crc, size) in KNOWN_PACKS
        else "Unknown"
    )
    return value_offset, crc, size, state


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(1 << 20)
            if not chunk:
                break
            digest.update(chunk)
    return digest.digest()


def files_equal(first, second):
    if first.stat().st_size != second.stat().st_size:
        return False
    return sha256_file(first) == sha256_file(second)


def copy_checked(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".fm27tmp")
    shutil.copy2(source, temporary)
    if not files_equal(source, temporary):
        raise RuntimeError(f"copy check failed: {destination}")
    os.replace(temporary, destination)


def game_running():
    for process_name in ("Football Manager 27", "fm"):
        if (
            subprocess.run(
                ["pgrep", "-ix", process_name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ).returncode
            == 0
        ):
            return True
    return False


def addr_dir_for(game_dir):
    candidates = (
        game_dir / "Contents/Resources/Data/StreamingAssets/AddrData",
        game_dir / "Contents/Game/fm.app/Contents/Resources/Data/StreamingAssets/AddrData",
        game_dir / "fm_Data/StreamingAssets/AddrData",
    )
    for candidate in candidates:
        if (candidate / CATALOG_NAME).is_file() and (
            candidate / BUNDLE_NAME
        ).is_file():
            return candidate
    return None


def steam_libraries():
    steam_root = Path.home() / "Library/Application Support/Steam"
    libs = [steam_root]
    for rel in ("steamapps/libraryfolders.vdf", "config/libraryfolders.vdf"):
        vdf = steam_root / rel
        if not vdf.is_file():
            continue
        text = vdf.read_text(encoding="utf-8", errors="ignore")
        for match in re.finditer(r'(?m)^\s*"(?:path|\d+)"\s+"(/[^"]*)"\s*$', text):
            libs.append(Path(match.group(1)))
    return libs


def find_game_dir():
    home = Path.home()
    roots = [
        Path("/Applications/fm.app/Contents/Game/fm.app"),
        Path("/Applications/fm.app"),
        Path("/Applications/Football Manager 27.app"),
        home / "Applications/fm.app/Contents/Game/fm.app",
        home / "Applications/fm.app",
        home / "Applications/Football Manager 27.app",
    ]
    for lib in steam_libraries():
        roots.append(lib / "steamapps/common/Football Manager 27")
        roots.append(lib / "steamapps/common/FM27")
    for root in roots:
        for candidate in (
            root,
            root / "fm.app",
            root / "Football Manager 27.app",
            root / "fm.app/Contents/Game/fm.app",
        ):
            if addr_dir_for(candidate):
                return candidate
    return None


def get_latest_set(backup_dir):
    latest = backup_dir / "latest.txt"
    if not latest.is_file():
        return None
    candidate = backup_dir / latest.read_text().strip()
    if (candidate / CATALOG_NAME).is_file():
        return candidate
    return None


def find_cache_catalogs():
    found = []
    for cache_index, cache_dir in enumerate(CACHE_DIRS):
        if not cache_dir.is_dir():
            continue
        for path in cache_dir.glob("*.bin"):
            entry = read_entry(path.read_bytes())
            if entry:
                found.append((path, entry, cache_index))
    return found


def game_paths(game_dir):
    addr_dir = addr_dir_for(game_dir)
    if addr_dir is None:
        raise RuntimeError(f"this is not a recognised FM27 game folder: {game_dir}")
    return (
        addr_dir / BUNDLE_NAME,
        addr_dir / CATALOG_NAME,
        addr_dir / CATALOG_HASH_NAME,
    )


def resolve_game_dir(override):
    if override:
        game_dir = Path(override).expanduser().resolve()
        game_paths(game_dir)
        return game_dir
    game_dir = find_game_dir()
    if game_dir is not None:
        return game_dir
    if sys.stdin.isatty():
        print("Football Manager 27 was not found in standard macOS or Steam locations.")
        for _ in range(3):
            answer = input("Game folder or fm.app path: ").strip().strip('"').strip("'")
            if not answer:
                break
            candidate = Path(answer).expanduser()
            if addr_dir_for(candidate):
                return candidate.resolve()
            print("This folder does not contain Football Manager 27.")
    raise RuntimeError(
        "Football Manager 27 was not found. Run with --game-dir "
        '"/path/to/fm.app" for a non-standard installation.'
    )


def install(game_dir, pack_dir, backup_dir, dry_run):
    pack_bundle = pack_dir / BUNDLE_NAME
    if not pack_bundle.is_file():
        raise RuntimeError(
            f"{BUNDLE_NAME} is missing next to the script ({pack_dir}): "
            "unzip the entire pack before running."
        )
    game_bundle, game_catalog, game_hash = game_paths(game_dir)
    for path in (game_bundle, game_catalog):
        if not path.is_file():
            raise RuntimeError(f"required file not found: {path}")

    print("Checking the pack (CRC32)...")
    pack_crc = unity_crc(pack_bundle)
    pack_size = pack_bundle.stat().st_size
    if pack_crc != MOD_CRC or pack_size != MOD_SIZE:
        raise RuntimeError(
            f"pack verification failed: CRC {pack_crc}, size {pack_size}"
        )

    catalog = game_catalog.read_bytes()
    entry = read_entry(catalog)
    game_bundle_size = game_bundle.stat().st_size
    if entry is None or entry[3] == "Unknown":
        raise RuntimeError("installed game version is not recognised")
    known_sizes = {size for _, size in ORIGINALS | KNOWN_PACKS}
    if game_bundle_size not in known_sizes:
        raise RuntimeError("installed portrait bundle version is not recognised")

    cache_catalogs = find_cache_catalogs()

    print(f"Game: {game_dir}")
    print(f"Catalog: CRC {entry[1]}, size {entry[2]}, state {entry[3]}")
    print(f"Portrait bundle: {game_bundle_size} bytes")
    print(f"Cache catalogs: {len(cache_catalogs)}")
    print(f"Backup: {backup_dir}")
    if dry_run:
        print("Dry run passed; no files changed.")
        return

    backup_dir.mkdir(parents=True, exist_ok=True)
    bundle_backup = backup_dir / BUNDLE_NAME
    if entry[3] == "Original" and (
        not bundle_backup.exists() or not files_equal(game_bundle, bundle_backup)
    ):
        copy_checked(game_bundle, bundle_backup)

    if entry[3] == "Original":
        short_hash = hashlib.sha256(catalog).hexdigest()[:12]
        set_dir = backup_dir / f"catalog-{short_hash}"
        if not set_dir.exists():
            staging = set_dir.with_name(set_dir.name + ".fm27tmp")
            if staging.exists():
                shutil.rmtree(staging)
            (staging / "cache").mkdir(parents=True)
            shutil.copy2(game_catalog, staging / CATALOG_NAME)
            if game_hash.exists():
                shutil.copy2(game_hash, staging / CATALOG_HASH_NAME)
            for path, cache_entry, cache_index in cache_catalogs:
                if cache_entry[3] == "Original":
                    cache_backup = staging / "cache" / str(cache_index) / path.name
                    cache_backup.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, cache_backup)
                    cache_hash = path.with_suffix(".hash")
                    if cache_hash.exists():
                        shutil.copy2(cache_hash, cache_backup.with_suffix(".hash"))
            os.replace(staging, set_dir)
        (backup_dir / "latest.txt").write_text(set_dir.name)

    patched = bytearray(catalog)
    struct.pack_into("<II", patched, entry[0], pack_crc, pack_size)
    catalog_tmp = game_catalog.with_name(game_catalog.name + ".fm27tmp")
    catalog_tmp.write_bytes(patched)
    copy_checked(pack_bundle, game_bundle)
    os.replace(catalog_tmp, game_catalog)
    for path, _, _ in cache_catalogs:
        temporary = path.with_name(path.name + ".fm27tmp")
        temporary.write_bytes(patched)
        os.replace(temporary, path)
        if game_hash.exists():
            copy_checked(game_hash, path.with_suffix(".hash"))

    check = read_entry(game_catalog.read_bytes())
    if check is None or check[1:3] != (pack_crc, pack_size):
        raise RuntimeError("post-install catalog check failed")
    if game_bundle.stat().st_size != pack_size:
        raise RuntimeError("post-install bundle check failed")
    print("Mod installed successfully.")
    print("In FM27 Preferences, enable pre-generated player and staff images.")


def uninstall(game_dir, backup_dir, dry_run):
    game_bundle, game_catalog, game_hash = game_paths(game_dir)
    entry = read_entry(game_catalog.read_bytes())
    if entry is None or entry[3] == "Unknown":
        raise RuntimeError(
            "the game catalog is not a recognised original or modded catalog"
        )

    cache_catalogs = find_cache_catalogs()
    dirty_cache = [item for item in cache_catalogs if item[1][3] != "Original"]
    bundle_is_mod = game_bundle.stat().st_size in {size for _, size in KNOWN_PACKS}
    catalog_is_mod = entry[3] == "Mod"
    print(f"Game: {game_dir}")
    print(f"Catalog: CRC {entry[1]}, size {entry[2]}, state {entry[3]}")
    print(f"Dirty cache catalogs: {len(dirty_cache)}")
    print(f"Backup: {backup_dir}")
    if not bundle_is_mod and not catalog_is_mod and not dirty_cache:
        print("The mod is not installed; nothing to do.")
        return
    if dry_run:
        print("Dry run passed; uninstall would restore the saved originals.")
        return

    bundle_backup = backup_dir / BUNDLE_NAME
    saved_set = get_latest_set(backup_dir)
    saved_entry = (
        read_entry((saved_set / CATALOG_NAME).read_bytes()) if saved_set else None
    )
    invalid_backup = False
    if bundle_is_mod and not bundle_backup.is_file():
        invalid_backup = True
    if catalog_is_mod and saved_set is None:
        invalid_backup = True
    if catalog_is_mod and (saved_entry is None or saved_entry[3] != "Original"):
        invalid_backup = True
    if bundle_is_mod and bundle_backup.is_file():
        backup_size = bundle_backup.stat().st_size
        if backup_size not in {size for _, size in ORIGINALS}:
            invalid_backup = True
        elif catalog_is_mod and saved_entry and backup_size != saved_entry[2]:
            invalid_backup = True
        elif not catalog_is_mod and backup_size != entry[2]:
            invalid_backup = True
    if invalid_backup:
        raise RuntimeError(
            f"backup missing or invalid in {backup_dir}. Nothing was changed; "
            "use Steam/your game installer to verify files instead."
        )

    if bundle_is_mod:
        print("Restoring the original portrait bundle...")
        copy_checked(bundle_backup, game_bundle)
    if catalog_is_mod:
        copy_checked(saved_set / CATALOG_NAME, game_catalog)
        saved_hash = saved_set / CATALOG_HASH_NAME
        if saved_hash.is_file():
            copy_checked(saved_hash, game_hash)

    for path, _, cache_index in dirty_cache:
        saved = saved_set / "cache" / str(cache_index) / path.name if saved_set else None
        if saved is not None and not saved.exists() and saved_set:
            saved = saved_set / "cache" / path.name
        if saved is not None and saved.is_file():
            copy_checked(saved, path)
            saved_hash = saved.with_suffix(".hash")
            if saved_hash.is_file():
                copy_checked(saved_hash, path.with_suffix(".hash"))
        else:
            path.unlink()
            cache_hash = path.with_suffix(".hash")
            if cache_hash.is_file():
                cache_hash.unlink()

    print("Mod uninstalled; original files restored.")


def parse_args():
    parser = argparse.ArgumentParser(
        description="Install or uninstall FM27 Photorealistic Faces on macOS."
    )
    parser.add_argument(
        "action", choices=("install", "uninstall"), nargs="?", default="install"
    )
    parser.add_argument(
        "--game-dir", help="FM27 app/game folder, if automatic detection fails"
    )
    parser.add_argument(
        "--pack-dir",
        type=Path,
        default=DEFAULT_PACK_DIR,
        help="Folder containing portraits_assets_all.bundle",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=DEFAULT_BACKUP_DIR,
        help="Folder where original files are backed up",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="validate without changing files"
    )
    return parser.parse_args()


def main():
    args = parse_args()
    if game_running():
        raise RuntimeError("Football Manager 27 is running; close it and try again")
    game_dir = resolve_game_dir(args.game_dir)
    if args.action == "install":
        install(game_dir, args.pack_dir.expanduser().resolve(), args.backup_dir.expanduser().resolve(), args.dry_run)
    else:
        uninstall(game_dir, args.backup_dir.expanduser().resolve(), args.dry_run)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(1)
