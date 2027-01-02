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

APP_MATCHERS = {
    "firefox": ("firefox", "org.mozilla.firefox", "firefox-bin"),
    "vacuumtube": ("vacuumtube", "rocks.shy.vacuumtube"),
    "steam": ("steam", "steamwebhelper", "com.valvesoftware.steam"),
}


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
            cur = {"index": m.group(1), "mute": "no", "props": {}}
            continue
        if cur is None:
            continue
        s = line.strip()
        if s.startswith("Mute:"):
            cur["mute"] = s.split(":", 1)[1].strip().lower()
        elif "=" in s and not s.startswith(("Volume:", "Channel Map:", "Format:")):
            k, v = s.split("=", 1)
            cur["props"][k.strip()] = v.strip().strip('"')
    if cur is not None:
        entries.append(cur)
    return entries


def classify_window(win_class: str) -> str | None:
    cls = (win_class or "").lower()
    for family, tokens in APP_MATCHERS.items():
        if any(tok in cls for tok in tokens):
            return family
    return None


def classify_sink_input(entry: dict) -> str | None:
    props = entry.get("props", {})
    haystack = " ".join(
        str(props.get(k, "")).lower()
        for k in (
            "pipewire.access.portal.app_id",
            "application.process.binary",
            "application.name",
            "node.name",
            "media.name",
        )
    )
    for family, tokens in APP_MATCHERS.items():
        if any(tok in haystack for tok in tokens):
            return family
    return "other"


def pause_mpris_except(focused_family: str | None) -> None:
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
    for bus_name in sorted(set(re.findall(r"org\.mpris\.MediaPlayer2\.[^'\s,]+", out))):
        low = bus_name.lower()
        if focused_family and focused_family in low:
            continue
        run_cmd(
            [
                "gdbus", "call", "--session",
                "--dest", bus_name,
                "--object-path", "/org/mpris/MediaPlayer2",
                "--method", "org.mpris.MediaPlayer2.Player.Pause",
            ],
            timeout=1.0,
        )


class MediaGuard:
    def __init__(self) -> None:
        self.auto_muted_indices: set[str] = set()
        self.last_win_id: str | None = None

    def apply_focus_policy(self, win_id: str, win_class: str) -> None:
        focused_family = classify_window(win_class)
        pause_mpris_except(focused_family)

        if not shutil.which("pactl"):
            return
        rc, out, _ = run_cmd(["pactl", "list", "sink-inputs"])
        if rc != 0:
            return

        entries = parse_sink_inputs(out)
        active_indices = {e["index"] for e in entries}
        self.auto_muted_indices &= active_indices

        muted_now: list[str] = []
        unmuted_now: list[str] = []

        for entry in entries:
            idx = entry["index"]
            family = classify_sink_input(entry)
            is_muted = entry["mute"] == "yes"

            # Unmute anything we previously muted if its family now has focus
            if focused_family and family == focused_family:
                if idx in self.auto_muted_indices and is_muted:
                    if run_cmd(["pactl", "set-sink-input-mute", idx, "0"])[0] == 0:
                        self.auto_muted_indices.discard(idx)
                        unmuted_now.append(f"{idx}:{family}")
                continue

            # Mute known media families (Firefox/kiosk, VacuumTube, Steam) when unfocused
            if family in ("firefox", "vacuumtube", "steam") and not is_muted:
                if run_cmd(["pactl", "set-sink-input-mute", idx, "1"])[0] == 0:
                    self.auto_muted_indices.add(idx)
                    muted_now.append(f"{idx}:{family}")

        if muted_now or unmuted_now:
            log.info(
                "focus=%s (%s) muted=%s unmuted=%s",
                win_class or "unknown",
                focused_family or "none",
                muted_now,
                unmuted_now,
            )

    async def on_focus_changed(self, new_win_id: str, new_class: str, _new_pid: int | None) -> None:
        self.last_win_id = new_win_id
        self.apply_focus_policy(new_win_id, new_class)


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
    log.info("btv-media-guard started (focus-aware MPRIS pause + sink-input mute)")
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
