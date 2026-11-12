import gzip
import json
import os
import re
import struct
import threading
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.paths import CONFIG_FILE, GAME_LOG, LOGS_DIR, WEB_DIR, WORLD_SAVE_DIR
from core.players import PLAYER_TRACKER

# Map constants matching the 16x16 (16384x16384 px, 24000m x 24000m) Valheim tile set for seed 6d8gTfltRB
MAP_IMAGE_WIDTH = 6144
MAP_IMAGE_HEIGHT = 6144
MAP_CENTER_X = 3072.0
MAP_CENTER_Y = 3072.0
GAME_WORLD_WIDTH = 24000.0
GAME_WORLD_HALF_WIDTH = 12000.0
GAME_WORLD_RADIUS = 10500.0  # Valheim playable disk edge radius in meters
MAP_SCALE = MAP_CENTER_X / GAME_WORLD_HALF_WIDTH  # Exact 0.256 CRS units per game meter
MAP_DISK_RADIUS_PX = round(GAME_WORLD_RADIUS * MAP_SCALE, 1)  # 2688.0

TILES_DIR = WEB_DIR / "static" / "img" / "tiles"
TELEMETRY_GRID_FILE = TILES_DIR / "telemetry_1024.bin"

BIOME_NAMES = {
    0: "World Edge",
    1: "Meadows",
    2: "Swamp",
    3: "Mountain",
    4: "Black Forest",
    5: "Plains",
    6: "Ashlands",
    7: "Deep North",
    8: "Ocean",
    9: "Mistlands",
}

BIOME_ICONS = {
    0: "🌌",
    1: "🌿",
    2: "☠️",
    3: "🏔️",
    4: "🌲",
    5: "🌾",
    6: "🌋",
    7: "❄️",
    8: "🌊",
    9: "🌫️",
}

# Spawn location for seed 6d8gTfltRB (Sacrificial Stones altar in zone 2,0)
DEFAULT_SPAWN = {
    "name": "Sacrificial Stones",
    "x": 90.8,
    "y": 36.0,
    "z": 36.0,
    "px": round(MAP_CENTER_X + 90.8 * MAP_SCALE, 1),
    "py": round(MAP_CENTER_Y - 36.0 * MAP_SCALE, 1),
}

# Cartography Table hashes and metadata
CARTO_TABLE_HASH = struct.pack("<i", -164515435)  # GetStableHashCode("piece_cartographytable")
ZDO_DATA_HASH = struct.pack("<i", 2619694)        # GetStableHashCode("data")

VALHEIM_PIN_NAMES = {
    "$enemy_eikthyr": "Eikthyr",
    "$enemy_gdking": "The Elder",
    "$enemy_bonemass": "Bonemass",
    "$enemy_dragon": "Moder",
    "$enemy_moder": "Moder",
    "$enemy_goblinking": "Yagluth",
    "$enemy_yagluth": "Yagluth",
    "$enemy_seekerqueen": "The Queen",
    "$enemy_fader": "Fader",
    "$location_forestcrypt": "Burial Chambers",
    "$location_sunken_crypt": "Sunken Crypt",
    "$location_mountain_cave": "Frost Cave",
    "$location_hildir_camp": "Hildir's Camp",
    "$location_haldor_camp": "Haldor the Trader",
    "$location_bogwitch": "The Bog Witch",
}

PIN_TYPE_META = {
    0: {"name": "Campfire", "category": "fire", "icon": "🔥", "color": "#f97316"},
    1: {"name": "Home / Base", "category": "house", "icon": "🏠", "color": "#38bdf8"},
    2: {"name": "Workbench", "category": "hammer", "icon": "🔨", "color": "#fbbf24"},
    3: {"name": "Marker", "category": "pin", "icon": "📍", "color": "#a855f7"},
    4: {"name": "Tombstone", "category": "death", "icon": "☠️", "color": "#ef4444"},
    5: {"name": "Bed", "category": "house", "icon": "🛏️", "color": "#ec4899"},
    6: {"name": "Portal", "category": "portal", "icon": "🌀", "color": "#06b6d4"},
    7: {"name": "Shout", "category": "pin", "icon": "📢", "color": "#eab308"},
    9: {"name": "Boss Altar", "category": "boss", "icon": "💀", "color": "#f43f5e"},
    14: {"name": "Smouldering Tomb", "category": "hildir", "icon": "📦", "color": "#818cf8"},
    15: {"name": "Howling Cavern", "category": "hildir", "icon": "📦", "color": "#818cf8"},
    16: {"name": "Sealed Tower", "category": "hildir", "icon": "📦", "color": "#818cf8"},
    17: {"name": "Rune Stone", "category": "pin", "icon": "🪨", "color": "#94a3b8"},
}

_MAP_CACHE_LOCK = threading.RLock()
_CACHED_MAP_DATA: Optional[Dict[str, Any]] = None
_CACHED_MTIME: Optional[float] = None
_CACHED_WORLD: Optional[str] = None

_CARTO_CACHE_LOCK = threading.RLock()
_CACHED_CARTO_PINS: List[Dict[str, Any]] = []
_CACHED_CARTO_STATS: Dict[str, Any] = {}
_CACHED_CARTO_MASK: Optional[bytes] = None
_CACHED_FOG_PNG: Optional[bytes] = None
_CACHED_CARTO_MTIME: Optional[float] = None
_CACHED_CARTO_WORLD: Optional[str] = None


def game_to_map_pixel(x: float, z: float) -> Tuple[float, float]:
    """Convert in-game 3D coordinate (x East/West, z North/South) to 6144x6144 pixel coordinates."""
    px = round(MAP_CENTER_X + x * MAP_SCALE, 1)
    py = round(MAP_CENTER_Y - z * MAP_SCALE, 1)
    return px, py


def map_pixel_to_game(px: float, py: float) -> Tuple[float, float]:
    """Convert 6144x6144 pixel coordinates back to in-game meters (x, z)."""
    x = round((px - MAP_CENTER_X) / MAP_SCALE, 1)
    z = round((MAP_CENTER_Y - py) / MAP_SCALE, 1)
    return x, z


def get_active_world_name() -> str:
    """Retrieve active world name from server configuration or fallback."""
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                return json.load(f).get("world_name", "TheOneWorld")
        except Exception:
            pass
    return "TheOneWorld"


def extract_portals_from_world(world_name: Optional[str] = None) -> List[Dict[str, Any]]:
    """Scan world chunk data for all portals, tags, builder player identities, and 3D locations."""
    if not world_name:
        world_name = get_active_world_name()

    chunked_dir = WORLD_SAVE_DIR / "worlds_local" / world_name
    if not chunked_dir.exists():
        return []

    # Valheim chunked worlds store global items in 00_01__*.chunk
    target_chunks = list(chunked_dir.glob("00_01__*.chunk"))
    if not target_chunks:
        target_chunks = list(chunked_dir.glob("*.chunk"))
    if not target_chunks:
        return []

    target_chunk = max(target_chunks, key=lambda p: p.stat().st_mtime)

    try:
        data = target_chunk.read_bytes()
    except Exception as e:
        print(f"[Map] Error reading chunk file {target_chunk}: {e}")
        return []

    # Resolve Steam IDs to human character names
    steam_id_map = getattr(PLAYER_TRACKER, "steam_id_to_player", {})
    # Check server log fallback
    log_names = {}
    if GAME_LOG.exists():
        try:
            with open(GAME_LOG, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    m = re.search(r"Player history entry with index \d+:\s+([^\(]+)\s+\((Steam_\d+)", line)
                    if m:
                        log_names[m.group(2)] = m.group(1).strip()
        except Exception:
            pass

    portal_wood_hash = struct.pack("<i", -661882940)  # GetStableHashCode("portal_wood")
    portal_stone_hash = struct.pack("<i", 1854482458)  # GetStableHashCode("portal_stone")
    tag_hash = struct.pack("<i", 696029674)  # GetStableHashCode("tag")

    # Locate all portal prefab instances in chunk
    prefabs = []
    pos = 0
    while True:
        pw = data.find(portal_wood_hash, pos)
        ps = data.find(portal_stone_hash, pos)
        if pw == -1 and ps == -1:
            break
        if pw != -1 and (ps == -1 or pw < ps):
            prefabs.append((pw, "portal_wood"))
            pos = pw + 4
        else:
            prefabs.append((ps, "portal_stone"))
            pos = ps + 4

    raw_portals = []
    idx = 0

    if prefabs:
        for p_idx, (p_off, p_type) in enumerate(prefabs):
            if p_off < 12:
                continue

            # In Valheim chunk format, the ZDO position Vector3 (x, y, z) directly precedes prefab hash
            x, y, z = struct.unpack_from("<fff", data, p_off - 12)
            if not (-GAME_WORLD_RADIUS <= x <= GAME_WORLD_RADIUS and -GAME_WORLD_RADIUS <= z <= GAME_WORLD_RADIUS):
                continue

            next_p_off = prefabs[p_idx + 1][0] if p_idx + 1 < len(prefabs) else len(data)
            search_end = min(p_off + 350, next_p_off)
            zdo_window = data[p_off:search_end]

            # Extract portal tag
            tag_pos = data.find(tag_hash, p_off, search_end)
            raw_tag = ""
            if tag_pos != -1 and tag_pos + 5 <= len(data):
                slen = data[tag_pos + 4]
                if slen <= 100 and tag_pos + 5 + slen <= len(data):
                    raw_tag = data[tag_pos + 5 : tag_pos + 5 + slen].decode("utf-8", errors="replace").strip()
            display_tag = raw_tag if raw_tag else "(Unlabeled)"

            # Builder detection: check ZDO window for Steam ID
            author_m = re.search(rb"Steam_(\d+)", zdo_window)
            author_raw = author_m.group(0).decode("ascii") if author_m else "Unknown"
            clean_steam_id = author_raw.replace("Steam_", "")

            author_name = steam_id_map.get(clean_steam_id) or log_names.get(author_raw, author_raw)
            player_style = PLAYER_TRACKER.get_player_style(author_name)

            cand_x = round(x, 1)
            cand_y = round(y, 1)
            cand_z = round(z, 1)
            px, py = game_to_map_pixel(cand_x, cand_z)

            idx += 1
            raw_portals.append({
                "id": f"portal_{idx}",
                "tag": display_tag,
                "raw_tag": raw_tag,
                "author": author_name,
                "author_id": author_raw,
                "author_color": player_style["color"],
                "author_avatar": player_style["avatar"],
                "x": cand_x,
                "y": cand_y,
                "z": cand_z,
                "px": px,
                "py": py,
            })
    else:
        # Fallback for non-standard chunk formats
        prev_end = 0
        pos = 0
        while True:
            pos = data.find(tag_hash, pos)
            if pos == -1 or pos + 5 > len(data):
                break
            slen = data[pos + 4]
            if slen > 100:
                pos += 4
                continue
            raw_tag = data[pos + 5 : pos + 5 + slen].decode("utf-8", errors="replace").strip()
            display_tag = raw_tag if raw_tag else "(Unlabeled)"

            window = data[max(0, pos - 120) : min(len(data), pos + 120)]
            author_m = re.search(rb"Steam_(\d+)", window)
            author_raw = author_m.group(0).decode("ascii") if author_m else "Unknown"
            clean_steam_id = author_raw.replace("Steam_", "")
            author_name = steam_id_map.get(clean_steam_id) or log_names.get(author_raw, author_raw)
            player_style = PLAYER_TRACKER.get_player_style(author_name)

            candidate = (0.0, 0.0, 0.0)
            for off in range(max(prev_end, pos - 150), pos - 11):
                try:
                    cx, cy, cz = struct.unpack_from("<fff", data, off)
                    if -GAME_WORLD_RADIUS <= cx <= GAME_WORLD_RADIUS and -100 <= cy <= 2000 and -GAME_WORLD_RADIUS <= cz <= GAME_WORLD_RADIUS:
                        if abs(cx) > 1 and abs(cz) > 1:
                            candidate = (round(cx, 1), round(cy, 1), round(cz, 1))
                except Exception:
                    pass

            px, py = game_to_map_pixel(candidate[0], candidate[2])
            idx += 1
            raw_portals.append({
                "id": f"portal_{idx}",
                "tag": display_tag,
                "raw_tag": raw_tag,
                "author": author_name,
                "author_id": author_raw,
                "author_color": player_style["color"],
                "author_avatar": player_style["avatar"],
                "x": candidate[0],
                "y": candidate[1],
                "z": candidate[2],
                "px": px,
                "py": py,
            })
            prev_end = pos + 5 + slen
            pos += 4

    # Group portals by tag to identify paired links and connection routes
    by_tag: Dict[str, List[Dict[str, Any]]] = {}
    for p in raw_portals:
        by_tag.setdefault(p["tag"].lower(), []).append(p)

    for p in raw_portals:
        terrain = sample_terrain_at(p["x"], p["z"])
        p["biome"] = terrain["biome"]
        p["biome_icon"] = terrain["biome_icon"]
        peers = by_tag[p["tag"].lower()]
        is_linked = len(peers) >= 2
        p["linked"] = is_linked
        p["pair_count"] = len(peers)
        p["status"] = f"Linked Network ({len(peers)} Nodes)" if is_linked else "Solo / Awaiting Match"
        p["paired_with"] = [
            {
                "id": o["id"],
                "tag": o["tag"],
                "x": o["x"],
                "y": o["y"],
                "z": o["z"],
                "px": o["px"],
                "py": o["py"],
                "author": o["author"],
                "author_color": o["author_color"],
            }
            for o in peers
            if o["id"] != p["id"]
        ]

    # Sort portals: linked first, then alphabetically by tag
    raw_portals.sort(key=lambda p: (not p["linked"], p["tag"].lower(), p["id"]))
    return raw_portals


_TELEM_BYTES: Optional[bytes] = None


def sample_terrain_at(x: float, z: float) -> Dict[str, Any]:
    """Query the 1024x1024 telemetry grid for biome, elevation (Y), and forest density at (x, z)."""
    if (x * x + z * z) > (GAME_WORLD_RADIUS * GAME_WORLD_RADIUS):
        return {
            "biome": "World Edge",
            "biome_icon": "🌌",
            "biome_code": 0,
            "height": 0.0,
            "altitude_asl": -30.0,
            "forest": 0.0,
        }

    global _TELEM_BYTES
    if _TELEM_BYTES is None and TELEMETRY_GRID_FILE.exists():
        try:
            _TELEM_BYTES = TELEMETRY_GRID_FILE.read_bytes()
        except Exception:
            _TELEM_BYTES = None

    if not _TELEM_BYTES or len(_TELEM_BYTES) < 1024 * 1024 * 4:
        return {"biome": "Unknown", "biome_icon": "🌲", "biome_code": 0, "height": 30.0, "altitude_asl": 0.0, "forest": 1.0}

    sx = max(0, min(1023, int(((x + GAME_WORLD_HALF_WIDTH) / GAME_WORLD_WIDTH) * 1024.0)))
    sy = max(0, min(1023, int(((GAME_WORLD_HALF_WIDTH - z) / GAME_WORLD_WIDTH) * 1024.0)))
    off = (sy * 1024 + sx) * 4
    biome_code, forest_u8, height_dm = struct.unpack_from("<BBh", _TELEM_BYTES, off)
    height = round(height_dm / 10.0, 1)
    forest = round(forest_u8 / 100.0, 2)
    return {
        "biome": BIOME_NAMES.get(biome_code, "Unknown"),
        "biome_icon": BIOME_ICONS.get(biome_code, "🌲"),
        "biome_code": biome_code,
        "height": height,
        "altitude_asl": round(height - 30.0, 1),
        "forest": forest,
    }


def read_zpackage_string(buf: bytes, pos: int) -> Tuple[str, int]:
    """Read a 7-bit variable-length encoded UTF-8 string from a Valheim ZPackage byte buffer."""
    length = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        length |= (b & 0x7F) << shift
        if not (b & 0x80):
            break
        shift += 7
    if pos + length > len(buf):
        return "", pos
    s = buf[pos : pos + length].decode("utf-8", errors="replace")
    return s, pos + length


def extract_cartography_from_world(world_name: Optional[str] = None, force_refresh: bool = False) -> Dict[str, Any]:
    """Scan world chunk data for cartography table ZDO, extract shared exploration mask and pins."""
    global _CACHED_CARTO_PINS, _CACHED_CARTO_STATS, _CACHED_CARTO_MASK, _CACHED_FOG_PNG, _CACHED_CARTO_MTIME, _CACHED_CARTO_WORLD

    if not world_name:
        world_name = get_active_world_name()

    chunked_dir = WORLD_SAVE_DIR / "worlds_local" / world_name
    if not chunked_dir.exists():
        return {"has_cartography": False, "pins": [], "stats": {"total_pins": 0, "categories": {}, "explored_pct": 0.0}, "mask": None}

    chunks = sorted(chunked_dir.glob("*.chunk"), key=lambda p: p.stat().st_mtime, reverse=True)
    carto_chunk = None
    carto_mtime = 0.0

    for cf in chunks:
        try:
            if cf.stat().st_size < 100:
                continue
            with open(cf, "rb") as fp:
                buf = fp.read()
                if CARTO_TABLE_HASH in buf and ZDO_DATA_HASH in buf:
                    carto_chunk = cf
                    carto_mtime = cf.stat().st_mtime
                    break
        except Exception:
            continue

    with _CARTO_CACHE_LOCK:
        if not force_refresh and _CACHED_CARTO_WORLD == world_name and _CACHED_CARTO_MTIME == carto_mtime and _CACHED_CARTO_MTIME is not None:
            return {
                "has_cartography": bool(_CACHED_CARTO_MASK),
                "pins": _CACHED_CARTO_PINS,
                "stats": _CACHED_CARTO_STATS,
                "mask": _CACHED_CARTO_MASK,
            }

        if not carto_chunk:
            _CACHED_CARTO_PINS = []
            _CACHED_CARTO_STATS = {"total_pins": 0, "categories": {}, "explored_pct": 0.0}
            _CACHED_CARTO_MASK = None
            _CACHED_FOG_PNG = None
            _CACHED_CARTO_MTIME = 0.0
            _CACHED_CARTO_WORLD = world_name
            return {"has_cartography": False, "pins": [], "stats": _CACHED_CARTO_STATS, "mask": None}

        try:
            with open(carto_chunk, "rb") as fp:
                chunk_data = fp.read()

            idx = chunk_data.find(CARTO_TABLE_HASH)
            if idx == -1:
                return {"has_cartography": False, "pins": [], "stats": {"total_pins": 0, "categories": {}, "explored_pct": 0.0}, "mask": None}

            data_idx = chunk_data.find(ZDO_DATA_HASH, idx, idx + 500000)
            if data_idx == -1:
                return {"has_cartography": False, "pins": [], "stats": {"total_pins": 0, "categories": {}, "explored_pct": 0.0}, "mask": None}

            payload_len = struct.unpack("<i", chunk_data[data_idx + 4 : data_idx + 8])[0]
            raw_payload = chunk_data[data_idx + 8 : data_idx + 8 + payload_len]

            decompressed = gzip.decompress(raw_payload)
            version, exp_len = struct.unpack("<ii", decompressed[:8])
            mask = decompressed[8 : 8 + exp_len]

            explored_count = sum(1 for b in mask if b != 0)
            explored_pct = round((explored_count / len(mask)) * 100.0, 1)

            offset = 8 + exp_len
            pin_count = struct.unpack("<i", decompressed[offset : offset + 4])[0]
            offset += 4

            pins = []
            category_counts: Dict[str, int] = {}

            for pin_idx in range(pin_count):
                if offset >= len(decompressed):
                    break
                owner_id = struct.unpack("<q", decompressed[offset : offset + 8])[0]
                offset += 8
                raw_name, offset = read_zpackage_string(decompressed, offset)
                x, y, z = struct.unpack("<fff", decompressed[offset : offset + 12])
                offset += 12
                ptype = struct.unpack("<i", decompressed[offset : offset + 4])[0]
                offset += 4
                checked = bool(decompressed[offset])
                offset += 1
                author_raw = ""
                if version >= 3:
                    author_raw, offset = read_zpackage_string(decompressed, offset)

                clean_name = VALHEIM_PIN_NAMES.get(raw_name)
                if not clean_name:
                    if raw_name.startswith("$"):
                        clean_name = raw_name[1:].replace("_", " ").title()
                    else:
                        clean_name = raw_name.strip()

                meta = PIN_TYPE_META.get(ptype, {"name": "Marker", "category": "pin", "icon": "📍", "color": "#a855f7"})
                if not clean_name:
                    clean_name = meta["name"]

                category = meta["category"]
                category_counts[category] = category_counts.get(category, 0) + 1

                author_steam = author_raw.replace("Steam_", "")
                author_name = PLAYER_TRACKER.steam_id_to_player.get(author_steam, author_raw or "Viking")
                player_style = PLAYER_TRACKER.get_player_style(author_name)

                px, py = game_to_map_pixel(x, z)
                terrain = sample_terrain_at(x, z)

                pins.append({
                    "id": f"pin_{pin_idx}",
                    "name": clean_name,
                    "raw_name": raw_name,
                    "x": round(x, 1),
                    "y": round(y, 1),
                    "z": round(z, 1),
                    "px": px,
                    "py": py,
                    "type": ptype,
                    "type_name": meta["name"],
                    "category": category,
                    "icon": meta["icon"],
                    "color": meta["color"],
                    "checked": checked,
                    "owner": owner_id,
                    "author": author_name,
                    "author_steam": author_steam,
                    "author_color": player_style["color"],
                    "author_avatar": player_style["avatar"],
                    "biome": terrain["biome"],
                    "biome_icon": terrain["biome_icon"],
                })

            stats = {
                "total_pins": len(pins),
                "categories": category_counts,
                "explored_pct": explored_pct,
                "explored_pixels": explored_count,
                "chunk_file": carto_chunk.name,
            }

            _CACHED_CARTO_PINS = pins
            _CACHED_CARTO_STATS = stats
            _CACHED_CARTO_MASK = mask
            _CACHED_FOG_PNG = None
            _CACHED_CARTO_MTIME = carto_mtime
            _CACHED_CARTO_WORLD = world_name

            return {
                "has_cartography": True,
                "pins": pins,
                "stats": stats,
                "mask": mask,
            }
        except Exception as e:
            print(f"[Map] Error extracting cartography table: {e}")
            return {"has_cartography": False, "pins": [], "stats": {"total_pins": 0, "categories": {}, "explored_pct": 0.0}, "mask": None}


def get_fog_overlay_png(world_name: Optional[str] = None) -> bytes:
    """Generate or retrieve cached 1024x1024 anti-aliased Fog of War PNG overlay for the Leaflet map."""
    global _CACHED_FOG_PNG
    with _CARTO_CACHE_LOCK:
        if _CACHED_FOG_PNG:
            return _CACHED_FOG_PNG

        carto_data = extract_cartography_from_world(world_name)
        mask = carto_data.get("mask")
        if not mask or len(mask) != 4194304:
            # 1x1 empty transparent PNG fallback
            return b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"

        W, H = 1024, 1024
        raw_rgba = bytearray(W * H * 4)
        fog_r, fog_g, fog_b = 9, 13, 22
        base_alpha = 220

        idx = 0
        for out_y in range(H):
            # In Leaflet imageOverlay, row 0 is top (North, high z), row H-1 is bottom (South, low z).
            # In Valheim mask, row 0 is South, row 2047 is North.
            in_y0 = 2047 - (out_y * 2)
            in_y1 = max(0, in_y0 - 1)
            row0 = in_y0 * 2048
            row1 = in_y1 * 2048
            for out_x in range(W):
                in_x0 = out_x * 2
                in_x1 = in_x0 + 1
                cnt = mask[row0 + in_x0] + mask[row0 + in_x1] + mask[row1 + in_x0] + mask[row1 + in_x1]
                if cnt < 4:
                    alpha = int(base_alpha * (4 - cnt) / 4.0)
                    raw_rgba[idx] = fog_r
                    raw_rgba[idx + 1] = fog_g
                    raw_rgba[idx + 2] = fog_b
                    raw_rgba[idx + 3] = alpha
                idx += 4

        raw_data = bytearray()
        row_bytes = W * 4
        for y in range(H):
            raw_data.append(0)
            start = y * row_bytes
            raw_data.extend(raw_rgba[start : start + row_bytes])

        def chunk(tag: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

        ihdr = struct.pack(">IIBBBBB", W, H, 8, 6, 0, 0, 0)
        idat = zlib.compress(bytes(raw_data), level=4)
        png_bytes = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")

        _CACHED_FOG_PNG = png_bytes
        return png_bytes


def get_world_map_data(world_name: Optional[str] = None, force_refresh: bool = False) -> Dict[str, Any]:
    """Retrieve complete world map dataset including spawn, portals, cartography pins, and telemetry."""
    global _CACHED_MAP_DATA, _CACHED_MTIME, _CACHED_WORLD

    if not world_name:
        world_name = get_active_world_name()

    chunked_dir = WORLD_SAVE_DIR / "worlds_local" / world_name
    latest_chunk: Optional[Path] = None
    chunk_mtime = 0.0

    if chunked_dir.exists():
        chunks = list(chunked_dir.glob("00_01__*.chunk"))
        if not chunks:
            chunks = list(chunked_dir.glob("*.chunk"))
        if chunks:
            latest_chunk = max(chunks, key=lambda p: p.stat().st_mtime)
            chunk_mtime = latest_chunk.stat().st_mtime

    with _MAP_CACHE_LOCK:
        if not force_refresh and _CACHED_MAP_DATA and _CACHED_WORLD == world_name and _CACHED_MTIME == chunk_mtime:
            return _CACHED_MAP_DATA

        portals = extract_portals_from_world(world_name)
        linked_count = sum(1 for p in portals if p["linked"])
        solo_count = sum(1 for p in portals if not p["linked"])
        unique_tags = len({p["tag"].lower() for p in portals})

        carto_info = extract_cartography_from_world(world_name, force_refresh=force_refresh)
        pins = carto_info.get("pins", [])
        has_carto = carto_info.get("has_cartography", False)
        carto_stats = carto_info.get("stats", {})

        data = {
            "world_name": world_name,
            "seed": "6d8gTfltRB",
            "spawn": DEFAULT_SPAWN,
            "bounds": {
                "min_x": -GAME_WORLD_RADIUS,
                "max_x": GAME_WORLD_RADIUS,
                "min_z": -GAME_WORLD_RADIUS,
                "max_z": GAME_WORLD_RADIUS,
                "world_width": GAME_WORLD_WIDTH,
                "width_px": MAP_IMAGE_WIDTH,
                "height_px": MAP_IMAGE_HEIGHT,
                "center_x_px": MAP_CENTER_X,
                "center_y_px": MAP_CENTER_Y,
                "scale": MAP_SCALE,
            },
            "tiles_url": "/static/img/tiles/{z}/{x}/{y}.webp?v=3",
            "tile_size": 1024,
            "max_native_zoom": 4,
            "telemetry_url": "/static/img/tiles/telemetry_1024.bin",
            "fog_url": "/api/map/fog.png?v=3",
            "image_url": "/static/img/world_map.webp",
            "has_cartography": has_carto,
            "cartography_stats": carto_stats,
            "pins": pins,
            "portals": portals,
            "stats": {
                "total_portals": len(portals),
                "linked_portals": linked_count,
                "solo_portals": solo_count,
                "unique_tags": unique_tags,
                "total_pins": len(pins),
                "explored_pct": carto_stats.get("explored_pct", 0.0),
                "chunk_file": latest_chunk.name if latest_chunk else None,
            },
        }

        _CACHED_MAP_DATA = data
        _CACHED_MTIME = chunk_mtime
        _CACHED_WORLD = world_name
        return data
