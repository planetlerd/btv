#!/usr/bin/env python3
"""
Focus-aware media guard for bTV.

Behavior:
  - When focus leaves a media/kiosk window:
      1. Sends `playerctl --all-players pause` (best-effort, non-blocking).
      2. For Firefox --kiosk (or matched Electron/Chromium) windows, mutes only
         PulseAudio/PipeWire sink-inputs owned by that PID (or its child processes).
  - When focus returns to a previously muted PID, unmutes only sink-inputs
    that btv-media-guard itself muted.
  - Never kills processes and never touches Steam or background downloads.
"""

import asyncio
import os
import re
import signal
from pathlib import Path

POLL_INTERVAL_SEC = 0.4
ELECTRON_COMM_HINTS = {"electron", "chromium", "chrome", "jellyfinmediaplayer"}
MEDIA_WINDOW_HINTS = (
    "firefox",
    "bigscreen-webapp",
    "jellyfin",
    "plex",
    "kodi",
    "vacuumtube",
    "youtube",
    "netflix",
    "hbo",
    "disney",
    "primevideo",
)


async def run_cmd(*args: str, timeout: float = 2.0) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return proc.returncode, stdout.decode("utf-8", errors="ignore").strip()
    except Exception:
        return 1, ""


def read_proc_comm(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_text(encoding="utf-8", errors="ignore").strip().lower()
    except OSError:
        return ""


def read_proc_cmdline(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        return raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore").strip().lower()
    except OSError:
        return ""


def collect_descendant_pids(root_pid: int) -> set[int]:
    """Return root_pid plus descendant PIDs using /proc/<pid>/stat PPIDs."""
    children: dict[int, list[int]] = {}
    proc_root = Path("/proc")
    try:
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            try:
                stat = (entry / "stat").read_text(encoding="utf-8", errors="ignore")
                rparen = stat.rfind(")")
                if rparen == -1:
                    continue
                fields = stat[rparen + 2 :].split()
                if len(fields) >= 2:
                    ppid = int(fields[1])
                    children.setdefault(ppid, []).append(pid)
            except (OSError, ValueError):
                continue
    except OSError:
        return {root_pid}

    seen = {root_pid}
    stack = [root_pid]
    while stack:
        cur = stack.pop()
        for child in children.get(cur, ()):
            if child not in seen:
                seen.add(child)
                stack.append(child)
    return seen


def classify_window(win_class: str, pid: int | None) -> tuple[bool, str]:
    """
    Return (is_guarded_media_window, kind) where kind is:
      - 'firefox-kiosk'
      - 'electron-app'
      - 'other-media'
      - ''
    """
    cls_l = (win_class or "").lower()
    comm = read_proc_comm(pid) if pid and pid > 1 else ""
    cmdline = read_proc_cmdline(pid) if pid and pid > 1 else ""

    if "firefox" in cls_l or "firefox" in comm:
        if "--kiosk" in cmdline or "firefox-kiosk" in cmdline or "bigscreen-webapp" in cls_l:
            return True, "firefox-kiosk"
        return True, "firefox-kiosk"

    if comm in ELECTRON_COMM_HINTS or "electron" in cls_l or "--app=" in cmdline:
        return True, "electron-app"

    if any(hint in cls_l or hint in comm for hint in MEDIA_WINDOW_HINTS):
        return True, "other-media"

    return False, ""


async def get_active_window() -> tuple[str, str, int | None]:
    rc, win_id = await run_cmd("kdotool", "getactivewindow")
    if rc != 0 or not win_id:
        return "", "", None

    _, win_class = await run_cmd("kdotool", "getwindowclassname", win_id)
    _, pid_str = await run_cmd("kdotool", "getwindowpid", win_id)
    pid = int(pid_str) if pid_str.isdigit() and int(pid_str) > 1 else None
    return win_id, win_class.lower(), pid


async def list_sink_inputs_for_pids(pids: set[int]) -> list[tuple[str, bool]]:
    """Return [(sink_input_id, is_muted), ...] matching any PID in pids."""
    if not pids:
        return []
    rc, out = await run_cmd("pactl", "list", "sink-inputs", timeout=2.5)
    if rc != 0 or not out:
        return []

    matches: list[tuple[str, bool]] = []
    cur_id: str | None = None
    cur_muted = False
    cur_pid: int | None = None

    def flush():
        if cur_id is not None and cur_pid is not None and cur_pid in pids:
            matches.append((cur_id, cur_muted))

    for line in out.splitlines():
        m_id = re.match(r"^\s*Sink Input #(\d+)\s*$", line)
        if m_id:
            flush()
            cur_id = m_id.group(1)
            cur_muted = False
            cur_pid = None
            continue

        m_mute = re.match(r"^\s*Mute:\s*(yes|no)\s*$", line, re.IGNORECASE)
        if m_mute:
            cur_muted = m_mute.group(1).lower() == "yes"
            continue

        m_pid = re.search(r'application\.process\.id\s*=\s*"?(\d+)"?', line)
        if m_pid:
            cur_pid = int(m_pid.group(1))

    flush()
    return matches


async def set_sink_input_mute(sink_input_id: str, muted: bool) -> None:
    await run_cmd("pactl", "set-sink-input-mute", sink_input_id, "1" if muted else "0")


class MediaGuard:
    def __init__(self) -> None:
        self.last_win_id = ""
        self.last_pid: int | None = None
        self.last_kind = ""
        # Maps root_pid -> set of sink-input IDs muted by this daemon
        self.guarded_mutes: dict[int, set[str]] = {}

    async def unmute_pid_if_guarded(self, pid: int | None) -> None:
        if pid is None:
            return
        sink_ids = self.guarded_mutes.pop(pid, None)
        if not sink_ids:
            return
        for sid in sink_ids:
            await set_sink_input_mute(sid, False)

    async def prune_dead_pids(self) -> None:
        dead = [pid for pid in self.guarded_mutes if not Path(f"/proc/{pid}").exists()]
        for pid in dead:
            self.guarded_mutes.pop(pid, None)

    async def on_focus_changed(self, new_win_id: str, new_class: str, new_pid: int | None) -> None:
        await self.prune_dead_pids()

        # If focus returned to a PID we previously muted, restore only those sink-inputs
        if new_pid is not None:
            await self.unmute_pid_if_guarded(new_pid)

        # If previous window was a guarded media/kiosk app and we left it, pause + mute fallback
        if self.last_pid is not None and self.last_pid != new_pid and self.last_kind:
            await run_cmd("playerctl", "--all-players", "pause")

            if self.last_kind in ("firefox-kiosk", "electron-app") and Path(f"/proc/{self.last_pid}").exists():
                tree_pids = collect_descendant_pids(self.last_pid)
                matched = await list_sink_inputs_for_pids(tree_pids)
                muted_ids: set[str] = set()
                for sid, already_muted in matched:
                    if not already_muted:
                        await set_sink_input_mute(sid, True)
                        muted_ids.add(sid)
                if muted_ids:
                    self.guarded_mutes[self.last_pid] = muted_ids

        is_guarded, kind = classify_window(new_class, new_pid)
        self.last_win_id = new_win_id
        self.last_pid = new_pid
        self.last_kind = kind if is_guarded else ""

    async def restore_all(self) -> None:
        for pid in list(self.guarded_mutes.keys()):
            await self.unmute_pid_if_guarded(pid)


async def main() -> None:
    guard = MediaGuard()
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        while not stop_event.is_set():
            win_id, win_class, pid = await get_active_window()
            if win_id != guard.last_win_id or pid != guard.last_pid:
                await guard.on_focus_changed(win_id, win_class, pid)
            await asyncio.sleep(POLL_INTERVAL_SEC)
    finally:
        await guard.restore_all()


if __name__ == "__main__":
    asyncio.run(main())