"""Packages src/ into build/assets.tar.xz and one brotli file per content file plus files.json in build/web.

The stock target lists the packages of a retail install and adds the ones src/ lacks to build/web."""

import argparse
import hashlib
import json
import lzma
import struct
import tarfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
BUILD = ROOT / "build"
WEB = BUILD / "web"

# A dictionary this large lets the solid stream match across the many similar packages.
# Compression needs about 11x this in RAM.
DICT_SIZE = 512 << 20

PACKAGE_TAG = 0x9E2A83C1
GUID_OFFSET = 36
STOCK_FOLDERS = ["Animations", "Maps", "Sounds", "StaticMeshes", "Textures"]


def source_files():
    # Grouping by extension keeps packages of the same type adjacent in the solid stream.
    files = [p for p in SRC.rglob("*") if p.is_file()]
    return sorted(files, key=lambda p: (p.suffix.lower(), p.relative_to(SRC).as_posix().lower()))


def normalize(info):
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    info.mtime = 0
    return info


def build_archive():
    out = BUILD / "assets.tar.xz"
    part = out.with_name(out.name + ".part")
    filters = [{"id": lzma.FILTER_LZMA2, "preset": 9 | lzma.PRESET_EXTREME, "dict_size": DICT_SIZE}]
    with lzma.open(part, "wb", filters=filters) as xz, tarfile.open(fileobj=xz, mode="w") as tar:
        for path in source_files():
            tar.add(path, arcname=path.relative_to(SRC).as_posix(), filter=normalize)
    part.replace(out)
    print(f"{out} {out.stat().st_size:,} bytes")


def compress(rel, data):
    import brotli

    # The files are served with Content-Encoding: br, lgwin 24 is the largest window browsers decode.
    br = WEB / f"{rel}.br"
    br.parent.mkdir(parents=True, exist_ok=True)
    part = br.with_name(br.name + ".part")
    part.write_bytes(brotli.compress(data, quality=11, lgwin=24))
    part.replace(br)
    print(f"{rel} {br.stat().st_size:,} bytes")


def build_file(path, previous):
    """Compresses one content file into web/ unless it is unchanged, and returns its manifest entry."""
    rel = path.relative_to(SRC).as_posix()
    data = path.read_bytes()
    entry = {"path": rel, "size": len(data), "hash": hashlib.sha256(data).hexdigest()[:16]}
    if previous.get(rel) != entry["hash"] or not (WEB / f"{rel}.br").exists():
        compress(rel, data)
    return entry


def build_web():
    WEB.mkdir(exist_ok=True)
    manifest = WEB / "files.json"
    previous = {}
    if manifest.exists():
        previous = {e["path"]: e["hash"] for e in json.loads(manifest.read_text(encoding="utf-8"))}
    # brotli releases the GIL, so threads compress in parallel. Eight keep quality 11 within a few GB of RAM.
    with ThreadPoolExecutor(8) as pool:
        entries = list(pool.map(lambda p: build_file(p, previous), source_files()))
    # Written last, so a manifest only ever lists files that are in place.
    manifest.write_text(json.dumps(entries), encoding="utf-8")


def stock_file(retail, path, owned):
    """Returns the list line of one retail package and compresses it into web/ if nothing else puts it there."""
    rel = path.relative_to(retail).as_posix()
    data = path.read_bytes()
    if len(data) < GUID_OFFSET + 16 or struct.unpack_from("<I", data)[0] != PACKAGE_TAG:
        return None
    # Maps come from the game server. The web target owns the files of src/ and lists them in files.json,
    # under the spelling they have there, which is the one a download has to ask for.
    if rel.lower() in owned:
        rel = owned[rel.lower()]
    elif not rel.startswith("Maps/") and not (WEB / f"{rel}.br").exists():
        compress(rel, data)
    guid = "".join(f"{part:08X}" for part in struct.unpack_from("<4I", data, GUID_OFFSET))
    return f"{guid}={len(data)} {hashlib.md5(data).hexdigest()} {rel}"


def build_stock(retail, list_path):
    files = sorted(p for folder in STOCK_FOLDERS for p in (retail / folder).iterdir() if p.is_file())
    owned = {p.relative_to(SRC).as_posix().lower(): p.relative_to(SRC).as_posix() for p in source_files()}
    with ThreadPoolExecutor(8) as pool:
        lines = [line for line in pool.map(lambda p: stock_file(retail, p, owned), files) if line]
    # A GUID that two retail files share does not tell which of them a server means.
    guids = Counter(line.split("=")[0] for line in lines)
    lines = [line for line in lines if guids[line.split("=")[0]] == 1]
    list_path.write_text("\n".join(["[Stock]", *lines, ""]), encoding="ascii", newline="\n")
    print(f"{list_path} {len(lines)} packages")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", nargs="?", choices=["archive", "web", "all", "stock"], default="all")
    parser.add_argument("retail", nargs="?", type=Path, help="retail install, for stock")
    parser.add_argument("--list", type=Path, help="StockPackages.ini to write, for stock")
    args = parser.parse_args()
    target = args.target
    BUILD.mkdir(exist_ok=True)
    if target == "stock":
        if not args.retail or not args.list:
            parser.error("stock needs the retail folder and --list")
        build_stock(args.retail, args.list)
    if target in ("archive", "all"):
        build_archive()
    if target in ("web", "all"):
        build_web()


if __name__ == "__main__":
    main()
