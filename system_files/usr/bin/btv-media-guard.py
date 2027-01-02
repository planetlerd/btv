#!/usr/bin/env python3
import asyncio
import logging
import os
import re
import shutil
import subprocess
import sys

logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s: %(message)s",
)
log = logging.getLogger("btv-media-guard")

SYSTEM_ROLES = {"event", "notification", "alert", "accessibility", "test", "phone"}
SYSTEM_BINARIES = {"plasmashell", "kwin_wayland", "pipewire", "wireplumber", "pulseaudio"}


def run_cmd(args: list[str], timeout: float = 2.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except Exception as exc:
        return 1, "", str(exc)


def parse_sink_inputs(pactl_out: str) -> list[dict]:
    entries: list[dict] = []
    cur: dict | None = None
    for line in pactl_out.splitlines():
        m = re.match(r"^Sink Input #(\d+)", line)
        if m:
            if cur is not None:
                entries.append(cur)
            cur = {
                "index": m.group(1),
                "mute": "no",
                "corked": "no",
                "props": {},
            }
            continue
        if cur is None:
            continue
        s = line.strip()
        if s.startswith("Mute:"):
            cur["mute"] = s.split(":", 1)[1].strip().lower()
        elif s.startswith("Corked:"):
            cur["corked"] = s.split(":", 1)[1].strip().lower()
        elif "=" in s and not s.startswith(("Volume:", "Channel Map:", "Format:")):
            k, v = s.split("=", 1)
            cur["props"][k.strip()] = v.strip().strip('"')
    if cur is not None:
        entries.append(cur)
    return entries


def is_media_candidate(entry: dict) -> bool:
    props = entry.get("props", {})
    role = str(props.get("media.role", "")).lower()
    if role in SYSTEM_ROLES:
        return False
    binary = str(props.get("application.process.binary", "")).lower()
    if binary in SYSTEM_BINARIES:
        return False
    media_class = str(props.get("media.class", "")).lower()
    if media_class and "audio" not in media_class:
        return False
    return True


def collect_descendant_pids(root_pid: int | None) -> set[int]:
    if not root_pid:
        return set()
    seen = {root_pid}
    try:
        children: dict[int, list[int]] = {}
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            try:
                stat = open(f"/proc/{pid}/stat", encoding="utf-8").read()
                rparen = stat.rfind(")")
                if rparen == -1:
                    continue
                ppid = int(stat[rparen + 2 :].split()[1])
                children.setdefault(ppid, []).append(pid)
            except OSError:
                continue
        stack = [root_pid]
        while stack:
            cur = stack.pop()
            for ch in children.get(cur, []):
                if ch not in seen:
                    seen.add(ch)
                    stack.append(ch)
    except OSError:
        pass
    return seen


def sink_matches_focused_window(entry: dict, win_class: str, focused_pids: set[int]) -> bool:
    props = entry.get("props", {})
    pid_raw = str(props.get("application.process.id", "")).strip()
    if pid_raw.isdigit() and int(pid_raw) in focused_pids:
        return True

    cls = (win_class or "").lower().strip()
    if not cls:
        return False

    tokens = {t for t in re.split(r"[^a-z0-9]+", cls) if len(t) >= 3}
    # Drop generic reverse-DNS prefixes that match unrelated Flatpaks
    tokens -= {"org", "com", "net", "io", "app", "rocks", "shy", "tv"}
    if not tokens:
        return False

    haystack = " ".join(
        str(props.get(k, "")).lower()
        for k in (
            "pipewire.access.portal.app_id",
            "application.process.binary",
            "application.name",
            "node.name",
        )
    )
    return any(tok in haystack for tok in tokens)


def pause_mpris_except(win_class: str) -> None:
    if not shutil.which("gdbus"):
        return
    rc, out, _ = run_cmd(
        [
            "gdbus", "call", "--session",
            "--dest", "org.freedesktop.DBus",
            "--object-path", "/org/freedesktop/DBus",
            "--method", "org.freedesktop.DBus.ListNames",
        ]
    )
    if rc != 0:
        return
    cls_tokens = {
        t for t in re.split(r"[^a-z0-9]+", (win_class or "").lower()) if len(t) >= 3
    }
    for bus_name in sorted(set(re.findall(r"org\.mpris\.MediaPlayer2\.[^'\s,]+", out))):
        tail = bus_name.split("org.mpris.MediaPlayer2.", 1)[-1].lower()
        if cls_tokens and any(tok in tail for tok in cls_tokens):
            continue
        run_cmd(
            [
                "gdbus", "call", "--session",
                "--dest", bus_name,
                "--object-path", "/org/freedesktop/DBus" if False else "/org/mpris/MediaPlayer2",
                "--method", "org.mpris.MediaPlayer2.Player.Pause",
            ],
            timeout=1.0,
        )


class MediaGuard:
    def __init__(self) -> None:
        self.auto_muted_indices: set[str] = set()

    def apply_focus_policy(self, win_class: str, pid: int | None) -> None:
        pause_mpris_except(win_class)

        if not shutil.which("pactl"):
            return
        rc, out, _ = run_cmd(["pactl", "list", "sink-inputs"])
        if rc != 0:
            return

        entries = [e for e in parse_sink_inputs(out) if is_media_candidate(e)]
        active_indices = {e["index"] for e in entries}
        self.auto_muted_indices &= active_indices

        focused_pids = collect_descendant_pids(pid)
        muted_now: list[str] = []
        unmuted_now: list[str] = []

        for entry in entries:
            idx = entry["index"]
            is_muted = entry["mute"] == "yes"
            matches_focus = sink_matches_focused_window(entry, win_class, focused_pids)

            if matches_focus:
                if idx in self.auto_muted_indices and is_muted:
                    if run_cmd(["pactl", "set-sink-input-mute", idx, "0"])[0] == 0:
                        self.auto_muted_indices.discard(idx)
                        unmuted_now.append(idx)
                continue

            if not is_muted:
                if run_cmd(["pactl", "set-sink-input-mute", idx, "1"])[0] == 0:
                    self.auto_muted_indices.add(idx)
                    muted_now.append(idx)

        if muted_now or unmuted_now:
            log.info(
                "focus=%s muted=%s unmuted=%s",
                win_class or "unknown",
                muted_now,
                unmuted_now,
            )

    async def on_focus_changed(self, _new_win_id: str, new_class: str, new_pid: int | None) -> None:
        self.apply_focus_policy(new_class, new_pid)


def get_active_window() -> tuple[str, str, int | None]:
    if not shutil.which("kdotool"):
        return "", "", None
    rc, win_id, _ = run_cmd(["kdotool", "getactivewindow"])
    win_id = win_id.strip()
    if rc != 0 or not win_id:
        return "", "", None
    _, win_class, _ = run_cmd(["kdotool", "getwindowclassname", win_id])
    rc_pid, pid_str, _ = run_cmd(["kdotool", "getwindowpid", win_id])
    pid = int(pid_str.strip()) if rc_pid == 0 and pid_str.strip().isdigit() else None
    return win_id, win_class.strip(), pid


async def main() -> None:
    guard = MediaGuard()
    log.info("btv-media-guard started (behavior-based focus guard)")
    prev_state: tuple[str, str] | None = None
    poll_interval = float(os.environ.get("BTV_MEDIA_GUARD_POLL", "0.5"))

    while True:
        win_id, win_class, pid = get_active_window()
        state = (win_id, win_class)
        if win_id and state != prev_state:
            prev_state = state
            await guard.on_focus_changed(win_id, win_class, pid)
        await asyncio.sleep(poll_interval)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
