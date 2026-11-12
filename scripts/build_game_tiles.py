#!/usr/bin/env python3
"""
Game-Accurate Tile Builder for Valheim Dedicated Server Web Manager
Renders the complete 16384x16384 (24km x 24km) WebP tile pyramid using
the authentic Valheim game shader algorithm and extracted art assets.
"""

import ctypes
import gzip
import mmap
import multiprocessing as mp
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from PIL import Image

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
WEB_DIR = REPO_ROOT / "webmanager"
OUT_DIR = WEB_DIR / "static" / "img" / "tiles"
ASSETS_DIR = SCRIPT_DIR / "assets"
C_SOURCE = SCRIPT_DIR / "game_tile_renderer.c"
SO_PATH = SCRIPT_DIR / "libgame_renderer.so"
ZIP_PATH = Path("/srv/nfs/share/MapData_6d8gTfltRB_.zip")

# Global worker state
_lib = None
_zf = None
_dem_mmap = None
_dem_ptr = None
_bg_bytes = None
_fog_bytes = None
_forest_bytes = None
_mtn_bytes = None
_water_bytes = None
_space_bytes = None
_lava_bytes = None
_cloud_bytes = None


def compile_renderer():
    """Compile C rendering engine into shared library."""
    print(f"[BuildTiles] Compiling {C_SOURCE.name} -> {SO_PATH.name} (-O3)...")
    cmd = [
        "gcc", "-O3", "-shared", "-fPIC",
        "-o", str(SO_PATH),
        str(C_SOURCE),
        "-lm"
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        print(f"[BuildTiles] Compilation failed:\n{res.stderr}", file=sys.stderr)
        sys.exit(1)
    print(f"[BuildTiles] Renderer library built successfully.")


def _init_worker():
    global _lib, _zf, _dem_ptr
    global _bg_bytes, _fog_bytes, _forest_bytes, _mtn_bytes, _water_bytes, _space_bytes, _lava_bytes, _cloud_bytes

    _lib = ctypes.CDLL(str(SO_PATH))
    _lib.extract_tile_heights.argtypes = [
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_void_p,
    ]
    _lib.render_game_tile_and_telemetry.argtypes = [
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
    ]
    _zf = zipfile.ZipFile(str(ZIP_PATH), "r")
    _dem_ptr = ctypes.addressof(ctypes.c_char.from_buffer(_dem_mmap))


def _extract_single_tile_dem(args):
    tile_x, tile_z = args
    member = f"data/tiles/{tile_x:02d}-{tile_z:02d}.bin.gz"
    raw = gzip.decompress(_zf.read(member))
    _lib.extract_tile_heights(raw, tile_x, tile_z, _dem_ptr)
    return tile_x, tile_z


def _render_single_z4_tile(args):
    tile_x, tile_z = args
    leaflet_x = tile_x
    leaflet_y = 15 - tile_z

    member = f"data/tiles/{tile_x:02d}-{tile_z:02d}.bin.gz"
    raw = gzip.decompress(_zf.read(member))

    out_rgb = ctypes.create_string_buffer(1024 * 1024 * 3)
    out_telem = ctypes.create_string_buffer(64 * 64 * 4)

    _lib.render_game_tile_and_telemetry(
        raw,
        _dem_ptr,
        tile_x,
        tile_z,
        _bg_bytes,
        _fog_bytes,
        _forest_bytes,
        _mtn_bytes,
        _water_bytes,
        _space_bytes,
        _lava_bytes,
        _cloud_bytes,
        out_rgb,
        out_telem,
    )

    tile_path = OUT_DIR / "4" / str(leaflet_x) / f"{leaflet_y}.webp"
    tile_path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.frombytes("RGB", (1024, 1024), out_rgb.raw)
    im.save(tile_path, "WEBP", quality=86, method=4)

    return leaflet_x, leaflet_y, out_telem.raw


def _downsample_tile(args):
    z, x, y = args
    child_z = z + 1
    canvas = Image.new("RGB", (2048, 2048))
    for dx in (0, 1):
        for dy in (0, 1):
            cx = x * 2 + dx
            cy = y * 2 + dy
            child_path = OUT_DIR / str(child_z) / str(cx) / f"{cy}.webp"
            with Image.open(child_path) as cim:
                canvas.paste(cim, (dx * 1024, dy * 1024))

    down = canvas.resize((1024, 1024), Image.Resampling.LANCZOS)
    out_path = OUT_DIR / str(z) / str(x) / f"{y}.webp"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    down.save(out_path, "WEBP", quality=88, method=4)
    return z, x, y


def main():
    global _dem_mmap
    global _bg_bytes, _fog_bytes, _forest_bytes, _mtn_bytes, _water_bytes, _space_bytes, _lava_bytes, _cloud_bytes

    if not ZIP_PATH.exists():
        print(f"Error: Map data ZIP not found at {ZIP_PATH}", file=sys.stderr)
        sys.exit(1)

    t0 = time.time()
    compile_renderer()

    print("[BuildTiles] Loading extracted authentic game textures...")
    _bg_bytes = Image.open(ASSETS_DIR / "background.png").convert("RGB").tobytes()
    _fog_bytes = Image.open(ASSETS_DIR / "fog_layer.png").convert("RGB").tobytes()
    _forest_bytes = Image.open(ASSETS_DIR / "forest.png").convert("RGBA").tobytes()
    _mtn_bytes = Image.open(ASSETS_DIR / "mountain.png").convert("RGBA").tobytes()
    _water_bytes = Image.open(ASSETS_DIR / "water.png").convert("RGBA").tobytes()
    _space_bytes = Image.open(ASSETS_DIR / "space.png").convert("RGB").tobytes()
    _lava_bytes = Image.open(ASSETS_DIR / "MinimapLavaMask.png").convert("L").tobytes()
    _cloud_bytes = Image.open(ASSETS_DIR / "clouds.png").convert("RGBA").tobytes()

    OUT_DIR.mkdir(parents=True, exist_ok=True)

    # Allocate 16384 x 16384 x 4B (1 GiB) anonymous shared mmap before forking workers
    _dem_mmap = mmap.mmap(-1, 16384 * 16384 * 4, flags=mmap.MAP_SHARED | mmap.MAP_ANONYMOUS, prot=mmap.PROT_READ | mmap.PROT_WRITE)

    tasks = [(tx, tz) for tx in range(16) for tz in range(16)]
    workers = min(16, os.cpu_count() or 8)
    ctx = mp.get_context("fork")

    print(f"[BuildTiles] Pass 1: Extracting global 16384x16384 DEM across {workers} workers...")
    with ctx.Pool(processes=workers, initializer=_init_worker) as pool:
        list(pool.imap_unordered(_extract_single_tile_dem, tasks, chunksize=4))
        t_dem = time.time()
        print(f"[BuildTiles] Global DEM populated in {t_dem - t0:.2f}s.")

        print(f"[BuildTiles] Pass 2: Rendering 256 seamless z=4 tiles with game shader...")
        global_telem = bytearray(1024 * 1024 * 4)
        rendered_count = 0
        for lx, ly, telem_bytes in pool.imap_unordered(_render_single_z4_tile, tasks, chunksize=4):
            for row in range(64):
                global_row = ly * 64 + row
                dst_start = (global_row * 1024 + lx * 64) * 4
                src_start = row * 64 * 4
                global_telem[dst_start : dst_start + 256] = telem_bytes[src_start : src_start + 256]
            rendered_count += 1
            if rendered_count % 64 == 0 or rendered_count == 256:
                print(f"[BuildTiles]   Progress: {rendered_count}/256 tiles...")

    _dem_mmap.close()
    t1 = time.time()
    print(f"[BuildTiles] 256 z=4 tiles rendered in {t1 - t_dem:.2f}s. Writing telemetry_1024.bin...")

    telem_bin_path = OUT_DIR / "telemetry_1024.bin"
    with open(telem_bin_path, "wb") as f:
        f.write(global_telem)

    telem_gz_path = OUT_DIR / "telemetry_1024.bin.gz"
    with gzip.open(telem_gz_path, "wb", compresslevel=6) as f:
        f.write(global_telem)
    print(f"[BuildTiles] Telemetry grids written ({telem_bin_path.stat().st_size} bytes, gzipped {telem_gz_path.stat().st_size} bytes).")

    print("[BuildTiles] Pass 3: Downsampling pyramid (z=3..0)...")
    for z, dim in [(3, 8), (2, 4), (1, 2), (0, 1)]:
        down_tasks = [(z, x, y) for x in range(dim) for y in range(dim)]
        with ctx.Pool(processes=workers) as pool:
            list(pool.imap_unordered(_downsample_tile, down_tasks, chunksize=2))
        print(f"[BuildTiles]   Zoom {z} ({dim}x{dim}) generated.")

    t_total = time.time() - t0
    print(f"[BuildTiles] Complete! Total elapsed time: {t_total:.2f}s.")


if __name__ == "__main__":
    main()
