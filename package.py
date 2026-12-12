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
STOCK_FOLDERS = ["Animations", "Maps", "Music", "Sounds", "StaticMeshes", "Textures"]
# The Editor's Choice Edition DVD, a fallback of the port's first run download, has older builds of these local only files.
DISC_FILES = [
    "Maps/NvidiaLogo.ut2=487891 d64e6bd1ae393bb3cad8933be35f5446",
    "StaticMeshes/NvidiaLogo_M.usx=2427650 eecdb5d1d1dc02c67bbcf69019c6e368",
    "Textures/NvidiaLogo_T.utx=6472224 4f17d8eaae73d153953aa3a7e2030e3d",
    "Textures/2K4Fonts_kot.utx=17016385 4e10c09e275b259574f1a12720560a8f",
]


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
    """Returns the GUID, path, size and MD5 of one retail file and compresses a package into web/ if nothing else puts it there.
    The GUID is None for a file that is not a package."""
    rel = path.relative_to(retail).as_posix()
    data = path.read_bytes()
    entry = f"{len(data)} {hashlib.md5(data).hexdigest()}"
    if len(data) < GUID_OFFSET + 16 or struct.unpack_from("<I", data)[0] != PACKAGE_TAG:
        return None, rel, entry
    # Maps come from the game server. The web target owns the files of src/ and lists them in files.json,
    # under the spelling they have there, which is the one a download has to ask for.
    if rel.lower() in owned:
        rel = owned[rel.lower()]
    elif not rel.startswith("Maps/") and not (WEB / f"{rel}.br").exists():
        compress(rel, data)
    return "".join(f"{part:08X}" for part in struct.unpack_from("<4I", data, GUID_OFFSET)), rel, entry


def build_stock(retail, list_path):
    # Auto*.ut2 are the game's autosaves.
    files = sorted(p for folder in STOCK_FOLDERS for p in (retail / folder).iterdir()
                   if p.is_file() and not (folder == "Maps" and p.name.lower().startswith("auto")))
    owned = {p.relative_to(SRC).as_posix().lower(): p.relative_to(SRC).as_posix() for p in source_files()}
    with ThreadPoolExecutor(8) as pool:
        entries = list(pool.map(lambda p: stock_file(retail, p, owned), files))
    # A GUID that two retail files share does not tell which of them a server means.
    guids = Counter(guid for guid, _, _ in entries)
    stock = [f"{guid}={entry} {rel}" for guid, rel, entry in entries if guid and guids[guid] == 1]
    # The first run setup checks a downloaded game against both sections, Files holds what Stock can't.
    other = [f"{rel}={entry}" for guid, rel, entry in entries if not guid or guids[guid] > 1] + DISC_FILES
    list_path.write_text("\n".join(["[Stock]", *stock, "", "[Files]", *other, ""]), encoding="ascii", newline="\n")
    print(f"{list_path} {len(stock)} packages, {len(other)} other files")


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
