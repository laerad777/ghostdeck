"""Host-side JPEG playback on the D200.

Lifecycle lives here: `start_play`, `playing`, `stop`. Player identity and the zkswe bounce
are `playident`; the measured waits after stop are `playwait`. The names tests and the CLI
patch stay on this module -- the split files read them from here at call time.
"""
from __future__ import annotations

import os
import math
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from ghostdeck import adb, devicebuild, lifecycle, state as gdstate, studio, usb
from ghostdeck.playident import (
    TRANSPORT_READY,
    VENDOR_DIR,
    VENDOR_PLAY,
    _ADB_TIMEOUT,
    _DECK_FIELDS,
    _DECK_PROBE,
    _HOST_STATE,
    _PROBE_LIMIT,
    _PS_TIMEOUT,
    _adb_entries,
    _adb_mutate,
    _cleanup_device,
    _clear_play_records,
    _deck_serial,
    _identity_path,
    _is_our_player,
    _kill_play,
    _load_identity,
    _player_identity,
    _probe_is_deck,
    _probe_start_time,
    _record_identity,
    _remove_identity,
    _signal_host_stated_player,
    _signal_vendor_players,
    _signal_speakers,
    _vendor_player_pids,
    _write_identity,
    deck_transport,
    is_vendor_player_argv,
)
from ghostdeck.playwait import (
    _HID_RETURN_POLL,
    _HID_RETURN_TIMEOUT,
    _HID_STABLE_SAMPLES,
    _SESSION_RELEASE_POLL,
    _SESSION_RELEASE_TIMEOUT,
    _TRANSPORT_RECOVERY_POLL,
    _TRANSPORT_RECOVERY_TIMEOUT,
    _TRANSPORT_STABLE_SAMPLES,
    _await_hid_return,
    _await_transport_recovery,
    _hid_stuck_message,
    _record_owner_alive,
    _session_released,
    _usb_mode,
)

# A player that dies immediately (a bad source, a missing device-side tool) must not be reported as
# a successful start (A-103). The window is a grace period, not a health check: it is long enough to
# catch an interpreter that starts and exits, and short enough to stay invisible to the user.
_PLAY_GRACE = 1.0
_OPEN_WAIT = 20.0

_TOOL_HINTS = {
    "ffmpeg": "brew install ffmpeg",
    "ffprobe": "brew install ffmpeg",
    "yt-dlp": "brew install yt-dlp",
}


def _require_tools(source: str) -> None:
    """Fail before any device work when the player's own external tools are missing."""
    tools = ["ffmpeg", "ffprobe"]
    if "://" in source:
        tools.append("yt-dlp")
    for tool in tools:
        if shutil.which(tool) is None:
            raise RuntimeError(f"{tool} not on PATH: install it ({_TOOL_HINTS[tool]})")


def _validate_source(source: str) -> None:
    """Reject a source that is neither an existing file nor a URL before any device work (A-103).

    SOURCE is handed straight to the player's argv, so a typo used to travel all the way to a
    child process that died on its first read - and was still reported as a successful start.
    """
    if "://" in source:
        return
    if not Path(source).is_file():
        raise RuntimeError(f"source is not a file and is not a URL: {source}")


def abandon_host_session(path: Path | None = None) -> None:
    """A dead player that left phase=active must not look like a live session."""
    target = path or _HOST_STATE
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return
    if not isinstance(data, dict) or str(data.get("phase") or "") != "active":
        return
    data["phase"] = "terminal"
    data.pop("playheadAt", None)
    try:
        target.write_text(json.dumps(data) + "\n", encoding="utf-8")
    except OSError:
        return


def _host_claim(pid: int):
    try:
        data = json.loads(_HOST_STATE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return None
    if not isinstance(data, dict) or data.get("pid") != pid:
        return None
    return data


def _host_session_active() -> bool:
    try:
        data = json.loads(_HOST_STATE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return False
    return isinstance(data, dict) and str(data.get("phase") or "") == "active"


# The vendor player passes --crop verbatim to ffmpeg's crop filter, and its own argument check
# accepts only plain decimal w:h:x:y rects. Mirror that boundary here: int() would accept Unicode
# digits, underscores, signs and padding that reach the player byte-for-byte (A-283).
_CROP_RECT = re.compile(r"[1-9][0-9]*:[1-9][0-9]*:[0-9]+:[0-9]+")


def play_crop(crop: str) -> str:
    """auto, none, or a letterbox rect. Junk becomes auto so crop stays on."""
    crop = (crop or "auto").strip()
    if crop in ("auto", "none"):
        return crop
    if _CROP_RECT.fullmatch(crop):
        return crop
    return "auto"

def start_play(source: str, fit: str = "auto", start: float = 0.0, loop: bool = True, crop: str = "auto", volume: float = 1.0) -> None:
    # The vendor player rejects a non-finite or negative --start only after this function has built
    # the device and killed the running session; nan and negatives would otherwise be dropped below.
    if not math.isfinite(start) or start < 0:
        raise RuntimeError(f"--start must be a finite number of seconds >= 0, got {start!r}")
    _require_tools(source)
    adb.require_adb()
    # Before any device work: an unusable SOURCE must fail cheaply and name the user's own input,
    # not travel to a child process that dies on its first read (A-103).
    _validate_source(source)
    # T19: the player's first device-side act is `connect_bridge(BRIDGE_SOCKET)` (before
    # `videoOpen`), so with nothing listening it dies inside the child with a raw
    # `ConnectionRefusedError` and the user is told nothing actionable. The refusal therefore comes
    # before anything that costs something: no state dir, no device-binary build, no USB probe, no
    # player.
    #
    # What differs by host is only the *remedy*. `require_bridge` is right while Studio is installed,
    # because `studio` is then the command that owns a bridge -- a tool that starts one owns exactly
    # that process, and `play` returns before the session ends, so it has no lifecycle for one. The
    # bridge itself is a byte-transparent transport started from `--adb`/`--serial` alone, and Studio
    # is only the keys glued to it, so with no official app there is no `studio` command to run and
    # requiring it blocked video playback outright. On that host `play` brings the bridge up and owns
    # it, which is the same rule applied by the only command left that can.
    studio.require_bridge_or_start_it()
    gdstate.ensure_dirs()
    devicebuild.ensure()
    lifecycle.check()
    found = usb.detect()
    if found is None or found.get("mode") in (None, "none"):
        # A missing backend is not a missing deck (A-102): `detect()` attaches the hint when it
        # could not reach a hardware conclusion, and reporting "no D200 on USB" here would blame
        # the hardware for an incomplete Python environment.
        dependency = (found or {}).get("dependency")
        if dependency:
            raise usb.MissingDependency(dependency)
        raise RuntimeError("no D200 on USB")
    lifecycle.check()
    if found["mode"] == "hid":
        usb.switch_hid_to_adb()
        found = usb.detect()
    if found is None or found.get("mode") != "adb":
        raise RuntimeError("deck is not in ADB after switch")
    lifecycle.check()
    predecessor = gdstate.load().get("play_pid") is not None
    try:
        _kill_play()
    except RuntimeError as error:
        predecessor = True
        print(f"warning: {error}", file=sys.stderr)
    _signal_speakers()
    if predecessor:
        _session_released(timeout=1.5)
    lifecycle.check()
    abandon_host_session()
    if not VENDOR_PLAY.is_file():
        raise RuntimeError(f"vendor player missing: {VENDOR_PLAY}")
    env = dict(os.environ)
    env["GHOSTDECK_SERIAL"] = found.get("serial") or _deck_serial() or ""
    env["PYTHONPATH"] = str(VENDOR_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    argv = [
        sys.executable,
        "-B",
        "-u",
        str(VENDOR_PLAY),
        source,
        "--fps",
        "source",
        "--quality",
        "12",
        "--crop",
        play_crop(crop),
        "--fit",
        fit,
    ]
    if loop:
        argv.append("--loop")
    if start > 0:
        argv.extend(["--start", f"{start:.3f}"])
    try:
        gain = float(volume)
    except (TypeError, ValueError):
        gain = 1.0
    if not math.isfinite(gain):
        gain = 1.0
    if gain < 0:
        gain = 0.0
    if gain > 1:
        gain = 1.0
    argv.extend(["--volume", f"{gain:.4f}"])
    gdstate.ensure_dirs()
    # The player outlives this command, so it must not inherit this command's stdout/stderr. The GUI
    # runs `play` with captured output and waits for EOF on those pipes; a detached player holding
    # them kept `play` "running" until the GUI's 30s timeout, which was every track switch (observed:
    # 20.5s for a 20s clip, returning only when the player exited).
    log_path = _player_log_path()
    log = open(log_path, "ab")
    log_start = log.tell()
    try:
        proc = lifecycle.spawn(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=env,
        )
    finally:
        log.close()
    # A-103: a player that died on startup must not be recorded as a running session, and the
    # command must not exit 0 - the user would be told playback started while nothing is playing.
    # Nothing is written before this check, so there is no stale record to clear on the way out.
    try:
        try:
            returncode = proc.wait(timeout=_PLAY_GRACE)
        except subprocess.TimeoutExpired:
            returncode = None
        lifecycle.check()
        if returncode is not None:
            raise _player_died(returncode, log_path, log_start)
        open_deadline = time.monotonic() + _OPEN_WAIT
        saw_self = False
        while time.monotonic() < open_deadline:
            lifecycle.check()
            returncode = proc.poll()
            if returncode is not None:
                raise _player_died(returncode, log_path, log_start)
            host = _host_claim(proc.pid)
            if host is not None:
                saw_self = True
                video = host.get("video") if isinstance(host.get("video"), dict) else {}
                if str(host.get("phase") or "") == "terminal":
                    raise RuntimeError("video OPEN failed; nothing is playing")
                if video.get("epoch") == 1 and video.get("capability"):
                    break
            elif saw_self:
                raise RuntimeError("video OPEN ownership changed; startup cancelled")
            time.sleep(0.1)
        else:
            raise RuntimeError(f"video OPEN timed out after {_OPEN_WAIT:g}s; startup cancelled")
        lifecycle.check()
        data = gdstate.update(play_pid=proc.pid)
        if data.get("play_pid") != proc.pid:
            # A-104: fail loudly rather than silently reporting a session that was never recorded.
            raise RuntimeError(f"could not record the player pid {proc.pid} in {gdstate.STATE_PATH}")
        _record_identity(proc.pid)
    except BaseException:
        # Popen owns precisely this child. Never use the global stop sweep or
        # erase host/state records: another session may have replaced ours.
        if lifecycle.managed():
            # The command owns the lease and waits for graceful restoration on unwind.
            raise
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                raise RuntimeError(
                    "video OPEN did not complete; player cleanup is still pending"
                ) from None
        raise


def _player_log_path() -> Path:
    """Where the detached player's own output goes, next to the state it belongs to."""
    return gdstate.STATE_PATH.parent / "player.log"


def _player_died(returncode: int, log_path: Path, offset: int) -> RuntimeError:
    """The start failure, with the player's own last line (it printed that to its log, not to us)."""
    try:
        with open(log_path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            end = handle.tell()
            start = max(offset, end - 64 * 1024)
            handle.seek(start)
            tail = handle.read(end - start).decode("utf-8", "replace")
        if start > offset:
            # The window may begin mid-line; the first fragment is not a line of its own.
            tail = tail.partition("\n")[2]
    except OSError:
        tail = ""
    # The player also logs JSON diagnostic records; the reason is its one plain `Error: detail` line.
    lines = [line.strip() for line in tail.splitlines() if line.strip() and not line.lstrip().startswith("{")]
    reason = f": {lines[-1]}" if lines else ""
    return RuntimeError(
        f"player exited with status {returncode} before it started{reason}; nothing is playing"
    )


def playing() -> bool:
    return _is_our_player(gdstate.load().get("play_pid")) is True

def stop() -> None:
    """Stop our player, then restore the deck.

    The player's identity decides the exit code only, never whether the deck is restored: an
    unverifiable pid is left exactly as it is (nothing signalled, nothing erased) and the cleanup
    still runs *when Studio is not holding the gadget*, because skipping it would leave the stock
    UI stopped with no other command able to restore them.

    The parent `launch-studio-adb.py --play` path only stops the loop player. It never restarts
    `zkswe` while the copied Studio and the local bridge are up. Ghostdeck `stop` used to bounce
    anyway, which is what made a working parent-style session look broken: the bounce drops HID,
    transportRevive yanks ADB back, and the keys go with the gadget.
    """
    identity_error = None
    record_is_disposable = True
    session_was_playing = gdstate.load().get("play_pid") is not None
    keep_gadget = studio._socket_live()
    try:
        _kill_play(keep_record=True)
    except RuntimeError as error:
        identity_error = error
        record_is_disposable = False
    # The stock-UI restart in `_cleanup_device()` tears down a live media session, so wait for the
    # player to release first (see `_session_released`). Only a session that was actually playing can
    # be holding the transport, so a stop with nothing playing skips the wait entirely.
    if session_was_playing:
        wait = 1.5 if keep_gadget else _SESSION_RELEASE_TIMEOUT
        if not _session_released(timeout=wait):
            if identity_error is not None:
                raise RuntimeError(
                    f"the media session did not release within {wait:.0f}s, so the "
                    f"stock UI was left alone rather than cut the transport mid-stream; "
                    f"re-run `ghostdeck stop` (as well as: {identity_error})"
                )
            raise RuntimeError(
                f"the media session did not release within {wait:.0f}s, so the stock "
                f"UI was left alone rather than cut the transport mid-stream; re-run `ghostdeck stop`"
            )
    if keep_gadget:
        try:
            if not studio.running():
                studio.launch()
        except Exception as error:
            print(f"hidshim Studio copy skipped: {error}", file=sys.stderr)
    else:
        try:
            _cleanup_device()
        except RuntimeError as cleanup_error:
            if identity_error is None:
                raise
            raise RuntimeError(f"{cleanup_error} (as well as: {identity_error})") from cleanup_error
        if session_was_playing and not _await_hid_return(require_hid=True):
            hid_error = RuntimeError(_hid_stuck_message())
            if identity_error is not None:
                raise RuntimeError(
                    f"{hid_error} (as well as: {identity_error})"
                ) from hid_error
            raise hid_error
    if record_is_disposable:
        _clear_play_records()
    abandon_host_session()
    if identity_error is not None:
        raise identity_error
