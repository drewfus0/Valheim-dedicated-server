import datetime
import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.paths import GAME_LOG, LOGS_DIR, PLAYER_HISTORY_FILE

# Regex patterns for Valheim dedicated server log lines
RE_LOG_TIMESTAMP = re.compile(r"^(\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}):\s*(.*)$")
RE_GOT_ZDOID = re.compile(r"^(\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}):\s*Got character ZDOID from\s+(.+?)\s*:\s*(.+)$")
RE_CONNECTIONS_COUNT = re.compile(r"^(\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}):\s*Connections\s+(\d+)\s+ZDOS:")
RE_STEAM_CONNECT = re.compile(r"^(\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}):\s*Got connection SteamID\s+(\d+)")
RE_CLOSING_SOCKET = re.compile(r"^(\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}):\s*Closing socket\s+(\d+)")
RE_PLAYER_HISTORY_ENTRY = re.compile(
    r"^(\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}):\s*Player history entry with index \d+:\s*(.*?)\s*\(Steam_(\d+),"
)
RE_SENT_TO = re.compile(r"^(\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}):\s*Sent to\s+(\d+)")
RE_SERVER_SHUTDOWN = re.compile(
    r"^(\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}):\s*(?:Game - OnApplicationQuit|ZNet Shutdown|Shutting down|ZNet OnDestroy|Sending disconnect msg)"
)


def parse_timestamp(ts_str: str) -> Optional[datetime.datetime]:
    """Parse 'MM/DD/YYYY HH:MM:SS' string to datetime object."""
    try:
        return datetime.datetime.strptime(ts_str.strip(), "%m/%d/%Y %H:%M:%S")
    except Exception:
        return None


def format_duration(seconds: Optional[int]) -> str:
    """Format seconds into readable Viking duration (e.g. '12m 45s', '2h 10m')."""
    if seconds is None or seconds < 0:
        return "--"
    if seconds < 60:
        return f"{seconds}s"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {sec:02d}s"
    hours, mins = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {mins:02d}m"
    days, hrs = divmod(hours, 24)
    return f"{days}d {hrs:02d}h"


def format_time_ago(seconds: Optional[int]) -> str:
    """Format elapsed seconds into concise relative time ago (e.g. 'Just now', '15m ago', '2h ago', '3d ago')."""
    if seconds is None or seconds < 0:
        return "--"
    if seconds < 60:
        return "Just now"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h ago"
    days = hours // 24
    if days < 30:
        return f"{days}d ago"
    months = days // 30
    if months < 12:
        return f"{months}mo ago"
    years = days // 365
    return f"{years}y ago"


# Curated palette of unique Viking colors and avatars
DEFAULT_PLAYER_PALETTES: List[Dict[str, str]] = [
    {"name": "Sky Cyan", "color": "#38bdf8", "avatar": "🛡️"},
    {"name": "Emerald Mint", "color": "#34d399", "avatar": "⚔️"},
    {"name": "Amber Gold", "color": "#fbbf24", "avatar": "🏹"},
    {"name": "Amethyst Purple", "color": "#c084fc", "avatar": "⚡"},
    {"name": "Rose Ruby", "color": "#fb7185", "avatar": "🪓"},
    {"name": "Flaming Orange", "color": "#f97316", "avatar": "🔥"},
    {"name": "Hot Pink", "color": "#f472b6", "avatar": "🗡️"},
    {"name": "Lime Green", "color": "#a3e635", "avatar": "🌿"},
    {"name": "Teal Wave", "color": "#2dd4bf", "avatar": "🌊"},
    {"name": "Cobalt Blue", "color": "#60a5fa", "avatar": "🧭"},
    {"name": "Violet Rune", "color": "#a855f7", "avatar": "🔮"},
    {"name": "Crimson Blood", "color": "#ef4444", "avatar": "🩸"},
]

NAMED_PLAYER_DEFAULTS: Dict[str, Dict[str, str]] = {
    "Drewfus": {"color": "#38bdf8", "avatar": "🛡️"},
    "Pentone": {"color": "#34d399", "avatar": "⚔️"},
    "Shrub Nubbins": {"color": "#fbbf24", "avatar": "🏹"},
    "BiG BeRtHa": {"color": "#c084fc", "avatar": "⚡"},
    "Redmane": {"color": "#fb7185", "avatar": "🪓"},
}


def hex_to_rgb(hex_str: str) -> Tuple[int, int, int]:
    """Convert hex color string to RGB integer tuple."""
    h = hex_str.strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        val = int(h, 16)
        return ((val >> 16) & 255, (val >> 8) & 255, val & 255)
    except Exception:
        return (56, 189, 248)


def build_player_style_tokens(color: str, avatar: str = "🛡️") -> Dict[str, str]:
    """Build standardized CSS styling tokens for a given color and avatar."""
    r, g, b = hex_to_rgb(color)
    return {
        "color": color,
        "avatar": avatar or "🛡️",
        "bg": f"rgba({r}, {g}, {b}, 0.22)",
        "border": f"rgba({r}, {g}, {b}, 0.6)",
        "glow": f"0 0 12px rgba({r}, {g}, {b}, 0.55)",
        "rgb": f"{r}, {g}, {b}",
    }


class PlayerTracker:
    """Thread-safe persistent player tracker and log event parser with Steam ID correlation."""

    def __init__(self, auto_load: bool = True):
        self.lock = threading.RLock()
        self.auto_load = auto_load
        self.known_players: Dict[str, Dict[str, Any]] = {}
        self.sessions: List[Dict[str, Any]] = []
        self.events: List[Dict[str, Any]] = []
        self.steam_id_to_player: Dict[str, str] = {}
        self.player_to_steam_id: Dict[str, str] = {}
        self._pending_steam_connects: List[str] = []
        self.deleted_players: List[str] = []
        self._last_log_offset: int = 0
        self._last_log_inode: Optional[int] = None
        self._last_disk_mtime: Optional[float] = None

        if self.auto_load:
            self._load_from_disk()
            self._backfill_history_if_needed()

    def _load_from_disk(self) -> None:
        """Load persistent history from player_history.json if it exists."""
        with self.lock:
            if not PLAYER_HISTORY_FILE.exists():
                return
            try:
                self._last_disk_mtime = PLAYER_HISTORY_FILE.stat().st_mtime
                with open(PLAYER_HISTORY_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self.known_players = data.get("known_players", {})
                    self.sessions = data.get("sessions", [])
                    self.events = data.get("events", [])
                    self.steam_id_to_player = data.get("steam_id_to_player", {})
                    self.player_to_steam_id = data.get("player_to_steam_id", {})
                    self.deleted_players = data.get("deleted_players", [])
                    self._last_log_offset = data.get("last_log_offset", 0)
                    self._last_log_inode = data.get("last_log_inode")

                    # Re-sync bidirectional mappings from known_players if present
                    for p_name, p_data in self.known_players.items():
                        s_id = p_data.get("steam_id")
                        if s_id:
                            self.player_to_steam_id[p_name] = s_id
                            self.steam_id_to_player[s_id] = p_name

                    # Ensure all known players have a unique color and avatar
                    need_save = False
                    for idx, (p_name, p_data) in enumerate(self.known_players.items()):
                        if not p_data.get("color"):
                            st = self.get_player_style(p_name, idx)
                            p_data["color"] = st["color"]
                            p_data["avatar"] = st["avatar"]
                            need_save = True
                    if need_save and self.auto_load:
                        self._save_to_disk()
            except Exception as e:
                print(f"[PlayerTracker] Error loading {PLAYER_HISTORY_FILE}: {e}")

    def _save_to_disk(self) -> None:
        """Atomically persist player state and history to disk."""
        if not self.auto_load:
            return
        with self.lock:
            try:
                data = {
                    "known_players": self.known_players,
                    "sessions": self.sessions,
                    "events": self.events[-500:],  # Retain last 500 events
                    "steam_id_to_player": self.steam_id_to_player,
                    "player_to_steam_id": self.player_to_steam_id,
                    "deleted_players": self.deleted_players,
                    "last_log_offset": self._last_log_offset,
                    "last_log_inode": self._last_log_inode,
                }
                tmp_path = PLAYER_HISTORY_FILE.with_suffix(".tmp")
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
                os.replace(tmp_path, PLAYER_HISTORY_FILE)
                self._last_disk_mtime = PLAYER_HISTORY_FILE.stat().st_mtime
            except Exception as e:
                print(f"[PlayerTracker] Error saving {PLAYER_HISTORY_FILE}: {e}")

    def _check_and_reload_if_external_change(self) -> None:
        """Detect if player_history.json was modified externally and reload."""
        try:
            if PLAYER_HISTORY_FILE.exists():
                mtime = PLAYER_HISTORY_FILE.stat().st_mtime
                if self._last_disk_mtime is not None and mtime > self._last_disk_mtime:
                    print(f"[PlayerTracker] Detected external change to {PLAYER_HISTORY_FILE.name}. Reloading from disk...")
                    self._load_from_disk()
        except Exception:
            pass

    def _backfill_history_if_needed(self) -> None:
        """Perform initial backfill from historical and current logs."""
        with self.lock:
            # Only backfill if we have no prior recorded players/sessions
            if self.known_players or self.sessions:
                return

            if LOGS_DIR.exists():
                for log_file in sorted(LOGS_DIR.glob("valheim_server_*.log")):
                    self._parse_log_file(log_file)

            if GAME_LOG.exists():
                self._parse_log_file(GAME_LOG)
                stat = GAME_LOG.stat()
                self._last_log_offset = stat.st_size
                self._last_log_inode = getattr(stat, "st_ino", None)

            self._save_to_disk()

    def rebuild_from_logs(self) -> None:
        """Fully re-parse all log files from scratch to reconstruct history accurately."""
        with self.lock:
            self.known_players = {}
            self.sessions = []
            self.events = []
            self.steam_id_to_player = {}
            self.player_to_steam_id = {}
            self._pending_steam_connects = []
            self._last_log_offset = 0
            self._last_log_inode = None

            if LOGS_DIR.exists():
                for log_file in sorted(LOGS_DIR.glob("valheim_server_*.log")):
                    self._parse_log_file(log_file)

            if GAME_LOG.exists():
                self._parse_log_file(GAME_LOG)
                stat = GAME_LOG.stat()
                self._last_log_offset = stat.st_size
                self._last_log_inode = getattr(stat, "st_ino", None)

            self._save_to_disk()

    def _parse_log_file(self, log_path: Path) -> None:
        """Parse all lines of a log file to reconstruct events."""
        if not log_path.exists():
            return
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
                self._process_log_lines(lines)
        except Exception as e:
            print(f"[PlayerTracker] Error reading {log_path}: {e}")

    def process_new_logs(self) -> None:
        """Incrementally read newly appended lines from GAME_LOG."""
        if not self.auto_load:
            return
        with self.lock:
            self._check_and_reload_if_external_change()
            if not GAME_LOG.exists():
                self._last_log_offset = 0
                return

            try:
                stat = GAME_LOG.stat()
                curr_size = stat.st_size
                curr_inode = getattr(stat, "st_ino", None)

                # Detect log rotation or truncation
                if curr_size < self._last_log_offset or (self._last_log_inode and curr_inode != self._last_log_inode):
                    self._last_log_offset = 0

                self._last_log_inode = curr_inode

                if curr_size <= self._last_log_offset:
                    return

                with open(GAME_LOG, "r", encoding="utf-8", errors="replace") as f:
                    f.seek(self._last_log_offset)
                    new_lines = f.readlines()
                    self._last_log_offset = f.tell()

                if new_lines:
                    self._process_log_lines(new_lines)
                    self._save_to_disk()
            except Exception as e:
                print(f"[PlayerTracker] Error in incremental log reading: {e}")

    def _find_online_player_by_socket(self, socket_id: str) -> Optional[str]:
        """Find the active online player name corresponding to a closed socket/SteamID."""
        # 1. Direct check: online player with matching steam_id
        for name, data in self.known_players.items():
            if data.get("is_online", False) and data.get("steam_id") == socket_id:
                return name
        # 2. Check if mapped player name is currently online
        mapped_name = self.steam_id_to_player.get(socket_id)
        if mapped_name and self.known_players.get(mapped_name, {}).get("is_online", False):
            return mapped_name
        return None

    def _process_log_lines(self, lines: List[str]) -> None:
        """Process log lines and update state and event history with Steam ID tracking."""
        for raw_line in lines:
            line = raw_line.strip()
            if not line:
                continue

            # Check player history startup entry (maps Steam name and SteamID)
            hist_match = RE_PLAYER_HISTORY_ENTRY.match(line)
            if hist_match:
                ts_str, profile_name, steam_id = hist_match.groups()
                profile_name = profile_name.strip()
                steam_id = steam_id.strip()
                if profile_name and steam_id:
                    self.steam_id_to_player[steam_id] = profile_name
                continue

            # Check Steam client connection handshake
            steam_conn_match = RE_STEAM_CONNECT.match(line)
            if steam_conn_match:
                ts_str, steam_id = steam_conn_match.groups()
                steam_id = steam_id.strip()
                if steam_id and steam_id not in self._pending_steam_connects:
                    self._pending_steam_connects.append(steam_id)
                continue

            # Check character ZDOID event
            zdoid_match = RE_GOT_ZDOID.match(line)
            if zdoid_match:
                ts_str, player_name, zdoid = zdoid_match.groups()
                player_name = player_name.strip()
                zdoid = zdoid.strip()

                if not player_name:
                    continue

                if zdoid in ("0:0", "0"):
                    self._record_death(player_name, ts_str)
                else:
                    matched_steam_id = self.player_to_steam_id.get(player_name)
                    if not matched_steam_id and self._pending_steam_connects:
                        matched_steam_id = self._pending_steam_connects.pop(0)
                        self.player_to_steam_id[player_name] = matched_steam_id
                        self.steam_id_to_player[matched_steam_id] = player_name
                    elif matched_steam_id:
                        self.steam_id_to_player[matched_steam_id] = player_name
                        if matched_steam_id in self._pending_steam_connects:
                            self._pending_steam_connects.remove(matched_steam_id)

                    self._record_login(player_name, ts_str, steam_id=matched_steam_id)
                continue

            # Check explicit socket closure
            closing_match = RE_CLOSING_SOCKET.match(line)
            if closing_match:
                ts_str, socket_id = closing_match.groups()
                socket_id = socket_id.strip()
                for name, data in self.known_players.items():
                    if data.get("is_online", False) and data.get("steam_id") == socket_id:
                        self._record_logout(name, ts_str)
                continue

            # Check periodic profile save confirmation (update last_seen only for currently online players)
            sent_match = RE_SENT_TO.match(line)
            if sent_match:
                ts_str, steam_id = sent_match.groups()
                steam_id = steam_id.strip()
                for name, data in self.known_players.items():
                    if data.get("is_online", False) and data.get("steam_id") == steam_id:
                        data["last_seen"] = ts_str
                continue

            # Check server connection count zero
            conn_match = RE_CONNECTIONS_COUNT.match(line)
            if conn_match:
                ts_str, count_str = conn_match.groups()
                count = int(count_str)
                if count == 0:
                    self._record_all_offline(ts_str)
                continue

            # Check server shutdown line
            shutdown_match = RE_SERVER_SHUTDOWN.match(line)
            if shutdown_match:
                ts_str = shutdown_match.group(1)
                self._record_all_offline(ts_str)

    def _record_death(self, player_name: str, ts_str: str) -> None:
        """Record player death event without closing their active session."""
        if player_name in self.deleted_players:
            self.deleted_players.remove(player_name)
        s_id = self.player_to_steam_id.get(player_name)
        if player_name not in self.known_players:
            init_style = self.get_player_style(player_name)
            self.known_players[player_name] = {
                "name": player_name,
                "steam_id": s_id,
                "is_hidden": False,
                "color": init_style["color"],
                "avatar": init_style["avatar"],
                "first_seen": ts_str,
                "last_seen": ts_str,
                "last_login": ts_str,
                "is_online": True,
                "current_session_start": ts_str,
                "total_playtime_seconds": 0,
                "total_sessions": 1,
                "deaths": 1,
                "last_death": ts_str,
            }
        else:
            player = self.known_players[player_name]
            player["deaths"] = player.get("deaths", 0) + 1
            player["last_death"] = ts_str
            player["last_seen"] = ts_str
            if not s_id:
                s_id = player.get("steam_id")

        # Associate with open session if one exists
        open_session = next(
            (s for s in reversed(self.sessions) if s["player_name"] == player_name and s.get("logout_time") is None),
            None,
        )
        sess_id = open_session["session_id"] if open_session else None

        self.events.append(
            {
                "id": f"evt_{len(self.events) + 1}",
                "player_name": player_name,
                "steam_id": s_id,
                "event": "death",
                "timestamp": ts_str,
                "session_id": sess_id,
            }
        )

    def _record_login(self, player_name: str, ts_str: str, steam_id: Optional[str] = None) -> None:
        """Record player login event and activate session."""
        if player_name in self.deleted_players:
            self.deleted_players.remove(player_name)
        now_dt = parse_timestamp(ts_str)
        s_id = steam_id or self.player_to_steam_id.get(player_name)
        if player_name not in self.known_players:
            init_style = self.get_player_style(player_name)
            self.known_players[player_name] = {
                "name": player_name,
                "steam_id": s_id,
                "is_hidden": False,
                "color": init_style["color"],
                "avatar": init_style["avatar"],
                "first_seen": ts_str,
                "last_seen": ts_str,
                "last_login": ts_str,
                "is_online": True,
                "current_session_start": ts_str,
                "total_playtime_seconds": 0,
                "total_sessions": 1,
                "deaths": 0,
                "last_death": None,
            }
        else:
            player = self.known_players[player_name]
            if s_id and not player.get("steam_id"):
                player["steam_id"] = s_id
            player["last_seen"] = ts_str
            player["last_login"] = ts_str
            if not player.get("is_online", False):
                player["is_online"] = True
                player["current_session_start"] = ts_str
                player["total_sessions"] = player.get("total_sessions", 0) + 1

        # Check if an open session already exists
        open_session = next(
            (s for s in reversed(self.sessions) if s["player_name"] == player_name and s.get("logout_time") is None),
            None,
        )

        if not open_session:
            new_sess_id = f"sess_{len(self.sessions) + 1}_{int(now_dt.timestamp() if now_dt else 0)}"
            new_session = {
                "session_id": new_sess_id,
                "player_name": player_name,
                "steam_id": s_id,
                "login_time": ts_str,
                "logout_time": None,
                "duration_seconds": None,
            }
            self.sessions.append(new_session)

            self.events.append(
                {
                    "id": f"evt_{len(self.events) + 1}",
                    "player_name": player_name,
                    "steam_id": s_id,
                    "event": "login",
                    "timestamp": ts_str,
                    "session_id": new_sess_id,
                }
            )

    def _record_logout(self, player_name: str, ts_str: str) -> None:
        """Record player logout event and close open session."""
        logout_dt = parse_timestamp(ts_str)
        s_id = self.player_to_steam_id.get(player_name)
        if player_name in self.known_players:
            player = self.known_players[player_name]
            if not player.get("is_online", False):
                # Already marked offline, avoid duplicate logout events
                return
            player["is_online"] = False
            player["last_seen"] = ts_str
            player["current_session_start"] = None
            if not s_id:
                s_id = player.get("steam_id")

        # Close open session for player
        open_session = next(
            (s for s in reversed(self.sessions) if s["player_name"] == player_name and s.get("logout_time") is None),
            None,
        )

        if open_session:
            open_session["logout_time"] = ts_str
            if not open_session.get("steam_id") and s_id:
                open_session["steam_id"] = s_id
            login_dt = parse_timestamp(open_session["login_time"])
            if login_dt and logout_dt and logout_dt >= login_dt:
                dur = int((logout_dt - login_dt).total_seconds())
                open_session["duration_seconds"] = dur
                if player_name in self.known_players:
                    self.known_players[player_name]["total_playtime_seconds"] = (
                        self.known_players[player_name].get("total_playtime_seconds", 0) + dur
                    )
            else:
                open_session["duration_seconds"] = 0

            self.events.append(
                {
                    "id": f"evt_{len(self.events) + 1}",
                    "player_name": player_name,
                    "steam_id": s_id,
                    "event": "logout",
                    "timestamp": ts_str,
                    "session_id": open_session["session_id"],
                    "duration_seconds": open_session.get("duration_seconds"),
                    "duration_str": format_duration(open_session.get("duration_seconds")),
                }
            )

    def _record_all_offline(self, ts_str: str) -> None:
        """Mark all currently online players as offline (e.g. on server stop/empty)."""
        for player_name, pdata in self.known_players.items():
            if pdata.get("is_online", False):
                self._record_logout(player_name, ts_str)

    def on_server_stop(self, ts_str: Optional[str] = None) -> None:
        """Callback when Valheim server process stops."""
        with self.lock:
            if not ts_str:
                ts_str = datetime.datetime.now().strftime("%m/%d/%Y %H:%M:%S")
            self._record_all_offline(ts_str)
            self._save_to_disk()

    def get_summary(self, server_running: bool = True) -> Dict[str, Any]:
        """Generate player summary for UI and API endpoints."""
        with self.lock:
            # First process any pending log lines
            self.process_new_logs()

            now = datetime.datetime.now()
            all_players_list: List[Dict[str, Any]] = []

            for idx, (name, data) in enumerate(self.known_players.items()):
                is_online = data.get("is_online", False) and server_running
                is_hidden = bool(data.get("is_hidden", False))

                # Compute current session duration if online
                session_time_str = None
                start_ts_str = data.get("current_session_start")
                if is_online and start_ts_str:
                    s_dt = parse_timestamp(start_ts_str)
                    if s_dt:
                        diff = max(0, int((now - s_dt).total_seconds()))
                        session_time_str = format_duration(diff)

                steam_id = data.get("steam_id") or self.player_to_steam_id.get(name)
                style = self.get_player_style(name, idx)

                # Determine last login timestamp
                last_login_ts = data.get("last_login")
                if not last_login_ts:
                    # Fallback to most recent session login time
                    p_sess = [s for s in self.sessions if s.get("player_name") == name and s.get("login_time")]
                    if p_sess:
                        last_login_ts = p_sess[-1].get("login_time")
                    else:
                        last_login_ts = data.get("first_seen")

                # Format relative time since last login
                time_since_login_str = "--"
                if last_login_ts and last_login_ts != "--":
                    ll_dt = parse_timestamp(last_login_ts)
                    if ll_dt:
                        diff_sec = max(0, int((now - ll_dt).total_seconds()))
                        time_since_login_str = format_time_ago(diff_sec)

                all_players_list.append(
                    {
                        "name": name,
                        "steam_id": steam_id,
                        "is_online": is_online,
                        "is_hidden": is_hidden,
                        "color": style["color"],
                        "avatar": style["avatar"],
                        "bg": style["bg"],
                        "border": style["border"],
                        "glow": style["glow"],
                        "rgb": style["rgb"],
                        "first_seen": data.get("first_seen", "--"),
                        "last_seen": data.get("last_seen", "--"),
                        "last_login": last_login_ts or "--",
                        "time_since_last_login": time_since_login_str,
                        "session_time": session_time_str,
                        "total_playtime": format_duration(data.get("total_playtime_seconds", 0)),
                        "total_sessions": data.get("total_sessions", 0),
                        "deaths": data.get("deaths", 0),
                        "last_death": data.get("last_death", "--"),
                    }
                )

            # Sort: hidden players last, then online first, then alphabetically by name
            all_players_list.sort(key=lambda x: (x["is_hidden"], not x["is_online"], x["name"].lower()))

            # Prepare formatted recent events (admin timeline)
            recent_events = []
            for evt in reversed(self.events[-100:]):
                e_type = evt.get("event")
                dur_str = evt.get("duration_str")
                if not dur_str and evt.get("duration_seconds") is not None:
                    dur_str = format_duration(evt["duration_seconds"])

                p_name = evt.get("player_name", "")
                s_id = evt.get("steam_id") or self.player_to_steam_id.get(p_name)
                is_p_hidden = self.known_players.get(p_name, {}).get("is_hidden", False)
                p_style = self.get_player_style(p_name)

                recent_events.append(
                    {
                        "id": evt.get("id"),
                        "player_name": p_name,
                        "player_color": p_style["color"],
                        "player_avatar": p_style["avatar"],
                        "player_bg": p_style["bg"],
                        "player_border": p_style["border"],
                        "player_glow": p_style["glow"],
                        "player_rgb": p_style["rgb"],
                        "steam_id": s_id,
                        "is_hidden": is_p_hidden,
                        "event": e_type,
                        "timestamp": evt.get("timestamp"),
                        "duration_str": dur_str or ("Active Now" if e_type == "login" else "--"),
                    }
                )

            visible_players = [p for p in all_players_list if not p["is_hidden"]]
            hidden_players = [p for p in all_players_list if p["is_hidden"]]
            visible_online = [p for p in visible_players if p["is_online"]]
            total_online = [p for p in all_players_list if p["is_online"]]

            total_deaths = sum(int(d.get("deaths", 0)) for d in self.known_players.values())

            return {
                "online_count": len(visible_online),
                "total_online_count": len(total_online),
                "online_players": [p["name"] for p in visible_online],
                "all_online_players": [p["name"] for p in total_online],
                "known_count": len(visible_players),
                "total_known_count": len(all_players_list),
                "hidden_count": len(hidden_players),
                "all_players": all_players_list,
                "recent_events": recent_events,
                "total_deaths": total_deaths,
            }

    def get_player_style(self, player_name: str, index: int = 0) -> Dict[str, str]:
        """Retrieve player visual styling tokens (color, avatar, bg, border, glow, rgb)."""
        with self.lock:
            key = self._find_player_key(player_name) or player_name
            p_data = self.known_players.get(key, {})

            color = p_data.get("color")
            avatar = p_data.get("avatar")

            if not color:
                if key in NAMED_PLAYER_DEFAULTS:
                    color = NAMED_PLAYER_DEFAULTS[key]["color"]
                    if not avatar:
                        avatar = NAMED_PLAYER_DEFAULTS[key]["avatar"]
                else:
                    idx = index if index > 0 else (abs(hash(key.lower())) % len(DEFAULT_PLAYER_PALETTES))
                    palette = DEFAULT_PLAYER_PALETTES[idx % len(DEFAULT_PLAYER_PALETTES)]
                    color = palette["color"]
                    if not avatar:
                        avatar = palette["avatar"]

            return build_player_style_tokens(color, avatar or "🛡️")

    def set_player_color(self, player_name: str, color: str, avatar: Optional[str] = None) -> bool:
        """Set a custom unique color and optional avatar for a player."""
        with self.lock:
            key = self._find_player_key(player_name)
            if not key:
                return False
            cleaned_color = color.strip()
            if not cleaned_color.startswith("#"):
                cleaned_color = f"#{cleaned_color}"
            hex_part = cleaned_color.lstrip("#")
            if len(hex_part) not in (3, 6):
                return False
            try:
                int(hex_part, 16)
            except ValueError:
                return False

            self.known_players[key]["color"] = cleaned_color
            if avatar:
                self.known_players[key]["avatar"] = avatar
            self._save_to_disk()
            return True

    def _find_player_key(self, player_name: str) -> Optional[str]:
        """Case-insensitive player key lookup."""
        if player_name in self.known_players:
            return player_name
        for k in self.known_players:
            if k.lower() == player_name.lower():
                return k
        return None

    def hide_player(self, player_name: str) -> bool:
        """Mark a player as hidden from public roster and views."""
        with self.lock:
            key = self._find_player_key(player_name)
            if key:
                self.known_players[key]["is_hidden"] = True
                self._save_to_disk()
                return True
            return False

    def unhide_player(self, player_name: str) -> bool:
        """Mark a player as visible on public roster and views."""
        with self.lock:
            key = self._find_player_key(player_name)
            if key:
                self.known_players[key]["is_hidden"] = False
                self._save_to_disk()
                return True
            return False

    def delete_player(self, player_name: str) -> bool:
        """Permanently delete a player and their historical sessions/events."""
        with self.lock:
            key = self._find_player_key(player_name) or player_name
            removed = False

            if key in self.known_players:
                del self.known_players[key]
                removed = True

            if key not in self.deleted_players:
                self.deleted_players.append(key)

            # Clean bidirectional SteamID mappings
            s_id = self.player_to_steam_id.pop(key, None)
            if s_id and self.steam_id_to_player.get(s_id) == key:
                del self.steam_id_to_player[s_id]

            # Also check if another casing of name mapped to steam_id
            for sid, pname in list(self.steam_id_to_player.items()):
                if pname.lower() == key.lower():
                    del self.steam_id_to_player[sid]
                    self.player_to_steam_id.pop(pname, None)

            # Clean sessions and events (case-insensitive)
            initial_sess_len = len(self.sessions)
            self.sessions = [s for s in self.sessions if s.get("player_name", "").lower() != key.lower()]
            initial_evt_len = len(self.events)
            self.events = [e for e in self.events if e.get("player_name", "").lower() != key.lower()]

            if initial_sess_len != len(self.sessions) or initial_evt_len != len(self.events):
                removed = True

            if removed:
                self._save_to_disk()
            return removed


# Singleton PlayerTracker instance
PLAYER_TRACKER = PlayerTracker()
