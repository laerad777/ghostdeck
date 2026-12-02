"""Local hidshim Studio copy. Official /Applications/Ulanzi Studio.app is never written."""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import time
from pathlib import Path

from ghostdeck import HID_PID, HID_VID, adb, devicebuild, lifecycle, tree, usb

ORIGINAL = Path("/Applications/Ulanzi Studio.app")
COPY = Path.home() / "Applications" / "Ulanzi Studio ADB.app"
SOCKET = Path("/tmp/d200-adb-bridge.sock")
# The bridge's own record (pid + stop endpoint), written by `--state-file`. Ownership is NOT read
# from it: macOS `tmp_cleaner` deletes /tmp files untouched for 3 days, and a bridge that had run
# for 10 days lost its record and was refused as a stranger on our own socket. `_owned_bridge_pid`
# asks the kernel who holds SOCKET instead.
BRIDGE_STATE = Path("/tmp/d200-local-bridge.pid")
# Documented in README.md: `ghostdeck studio` appends the bridge's stdout/stderr here.
BRIDGE_LOG = Path("/tmp/d200-local-bridge.log")
ROOT = tree.candidate_root()
VENDOR = ROOT / "vendor"
BRIDGE = VENDOR / "d200-local-bridge.py"
HIDSHIM_SRC = ROOT / "reference" / "hidshim.c"
SHIM = COPY / "Contents/Frameworks/libhidapi.0.dylib"
REAL = COPY / "Contents/Frameworks/libhidapi.0.real.dylib"
EXE = COPY / "Contents/MacOS/UlanziDeck"
OFFICIAL_EXE = ORIGINAL / "Contents/MacOS/UlanziDeck"

_BUILD_TOOLS = ("ditto", "xcrun", "clang", "install_name_tool", "codesign")

# Endpoint probe outcomes. `dead` is the only state that permits removing the path.
_ENDPOINT_LIVE = "live"
_ENDPOINT_DEAD = "dead"
_ENDPOINT_UNDETERMINABLE = "undeterminable"
_PROBE_TIMEOUT = 0.4
# The one phrase that means "the bridge `play` needs is not up". `play` owns the refusal (it is the
# command that needs the bridge) and the GUI matches on this phrase to decide whether running
# `studio` can fix the failure it just saw. Shared rather than duplicated so the two cannot drift:
# a reworded refusal would otherwise silently stop the window from recovering.
BRIDGE_DOWN = "the hidshim bridge is not running"
# The refusal for a host without the official app. `studio` can never work there, so the GUI and
# `reconnect` match on this phrase to fall back to the bridge alone instead of reporting it.
STUDIO_MISSING = "install official Studio at"

# A deck that has just re-enumerated through ADB answers device commands late, the HID-to-ADB
# switch report itself is flaky, and the bridge exits on the first rejected device command, so
# bridge bring-up is prepared and retried instead of reported from a single attempt.
BRIDGE_WAIT = 15.0
BRIDGE_ATTEMPTS = 3
BRIDGE_READY_TIMEOUT = 25.0
BRIDGE_RETRY_DELAY = 2.0


def _require_build_tools() -> None:
    """Fail with the missing tool named instead of a bare FileNotFoundError mid-copy."""
    for tool in _BUILD_TOOLS:
        if shutil.which(tool) is None:
            raise RuntimeError(f"{tool} not on PATH: install it (xcode-select --install)")


def copy_exists() -> bool:
    return COPY.is_dir() and SHIM.is_file() and REAL.is_file() and EXE.is_file()


def _shim_is_stale() -> bool:
    """True when the copy's shim was built from an older `hidshim.c` than the tree has now.

    `copy_exists()` alone was the whole precondition for reuse, so the copy built on 2026-09-09 kept
    serving after `hidshim.c` changed twice on 2026-09-14 (150 added lines: the bridge-unreachable
    diagnostic and its one-line hint). Measured on that copy's `libhidapi.0.dylib`: none of
    `/tmp/d200-hidshim.log`, `the hidshim bridge is not running` or `ghostdeck studio` are present,
    so a shim that could not reach the bridge said nothing and left no record -- Studio simply looked
    like it would not attach, with no way to tell why. The same defect `devicebuild._stale()` already
    closed for the ARM caches (A-166); the copy kept it.

    Only the C source is compared: `clang` has no dependency file here, so what matters is whether the
    installed image could predate a source edit, and a source that cannot be stat()ed counts as stale
    (producing the artifact is the safe answer, and it keeps this failure at the compiler, which can
    explain itself, rather than here).
    """
    if not HIDSHIM_SRC.is_file():
        return False
    try:
        return HIDSHIM_SRC.stat().st_mtime > SHIM.stat().st_mtime
    except OSError:
        return True


def _copy_pids() -> list[int]:
    """PIDs whose live command line IS this copy's own executable, as argv[0].

    The marker must be the whole argv[0], not a substring of the command line: a stranger that
    merely mentions the path (an editor, a `grep`, a `python -c` carrier) is not our copy. That
    difference is the C-103 defect class, which `play.py` had already closed; `studio.py` had not
    been brought along, so `running()` false-positived and `_quit_copy()` SIGTERM'd a stranger
    (A-105).

    Matching argv[0] exactly is also what keeps the official /Applications/Ulanzi Studio.app and a
    recycled pid safe: neither has this copy's resolved executable as its argv[0].

    The marker contains spaces ("Ulanzi Studio ADB.app"), so this cannot be a token comparison:
    argv[0] is the marker exactly, or the marker followed by its own arguments. `-ww` genuinely
    prevents ps truncation here and `LC_ALL=C` keeps the output stable, which the previous argv
    (`ps -axo pid=,command=`) did not deliver despite this docstring claiming it.
    """
    if not COPY.is_dir() or not EXE.is_file():
        return []
    marker = str(EXE.resolve())
    try:
        listed = subprocess.check_output(
            ["ps", "-ww", "-axo", "pid=,command="],
            text=True,
            env=dict(os.environ, LC_ALL="C"),
        )
    except (subprocess.CalledProcessError, OSError):
        return []
    pids = []
    for line in listed.splitlines():
        pid, _, command = line.strip().partition(" ")
        if not pid.isdigit():
            continue
        command = command.strip()
        if command == marker or command.startswith(f"{marker} "):
            pids.append(int(pid))
    return pids


def running() -> bool:
    return bool(_copy_pids())


def _quit_copy(*, timeout: float = 15.0) -> None:
    """Stop only this copy, never the official app. A dead shim needs a fresh Studio."""
    pids = _copy_pids()
    if not pids:
        return
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _copy_pids():
            return
        time.sleep(0.25)
    raise RuntimeError("hidshim Studio copy did not stop")


def _official_pids() -> list[int]:
    """PIDs whose argv[0] is the official Studio executable, never the hidshim copy."""
    if not ORIGINAL.is_dir() or not OFFICIAL_EXE.is_file():
        return []
    marker = str(OFFICIAL_EXE.resolve())
    try:
        listed = subprocess.check_output(
            ["ps", "-ww", "-axo", "pid=,command="],
            text=True,
            env=dict(os.environ, LC_ALL="C"),
        )
    except (subprocess.CalledProcessError, OSError):
        return []
    pids = []
    for line in listed.splitlines():
        pid, _, command = line.strip().partition(" ")
        if not pid.isdigit():
            continue
        command = command.strip()
        if command == marker or command.startswith(f"{marker} "):
            pids.append(int(pid))
    return pids


def _quit_official(*, timeout: float = 15.0) -> None:
    """Official Studio holds HID iface 0, so the hidshim copy cannot switch the deck to ADB."""
    pids = _official_pids()
    if not pids:
        return
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _official_pids():
            return
        time.sleep(0.25)
    raise RuntimeError("official Studio did not stop")


def _open_copy() -> None:
    subprocess.run(["/usr/bin/open", str(COPY)], check=True, timeout=15)


def bridge_up() -> None:
    """Bring up the bridge alone -- no Studio copy, no build, no official app.

    The bridge is a byte-transparent transport to the deck's own zkgui process; `_spawn_bridge`
    starts it from `--adb` and `--serial` and nothing else. Studio is only the *keys*, glued to the
    same transport through the hidshim copy, so a host without `/Applications/Ulanzi Studio.app` can
    still play video -- it just loses the button/key surface. `launch()` did not allow that: it ran
    `ensure_copy()` (which hard-fails with "install official Studio at ...") before `_ensure_bridge()`,
    so a missing app made `ghostdeck studio` fail, and therefore made `play` fail with it.

    This exists so those two capabilities stop sharing a failure. It is the same ownership rule
    `launch()` follows -- whoever starts a bridge owns exactly that process -- and the same
    refusals (A-133 ownership, undeterminable endpoint) apply, so neither path can adopt a stranger's
    listener.
    """
    lifecycle.check()
    endpoint, reason = _socket_state()
    if endpoint == _ENDPOINT_UNDETERMINABLE:
        raise _undeterminable_endpoint(reason)
    if endpoint == _ENDPOINT_LIVE and not _bridge_owner_live():
        raise _stranger_refusal("use")
    if endpoint == _ENDPOINT_LIVE:
        _replace_lost_bridge()
    _ensure_bridge()


def launch() -> None:
    lifecycle.check()
    endpoint, reason = _socket_state()
    if endpoint == _ENDPOINT_UNDETERMINABLE:
        # Refuse before touching the copy: quitting a healthy shim for a bridge that then cannot
        # be started would leave the user with neither.
        raise _undeterminable_endpoint(reason)
    if endpoint == _ENDPOINT_LIVE and not _bridge_owner_live():
        # A-133: something is listening on our predictable socket path, and it is not the bridge we
        # spawn (the kernel names a listener that is not our bridge script). Opening Studio here would point the shim at a
        # stranger's socket and silently report success. Refuse instead — and note that the A-114
        # property is untouched: nothing is unlinked, and no second bridge is spawned over it.
        raise _stranger_refusal("open Studio against")
    if endpoint == _ENDPOINT_LIVE:
        # Ours, but possibly dead inside: replace it rather than open Studio against it. Re-probe so
        # a replaced bridge takes the `dead` branch below and the copy is relaunched onto the new one.
        _replace_lost_bridge()
        lifecycle.check()
        endpoint, reason = _socket_state()
        if endpoint == _ENDPOINT_UNDETERMINABLE:
            raise _undeterminable_endpoint(reason)
    if endpoint == _ENDPOINT_DEAD or (copy_exists() and _shim_is_stale()):
        # Studio holds HID interface 0 while it runs, so the HID-to-ADB switch needs
        # the copy stopped first; a restarted bridge also leaves an already running
        # copy holding a dead shim, so it is relaunched either way. A stale shim needs the same
        # treatment for a different reason: `ensure_copy()` replaces the bundle, and a running
        # process keeps its OLD image mapped, so without this the freshly built shim would sit on
        # disk while the stale one went on serving.
        _quit_copy()
    # After the refusals, so nothing is rebuilt or copied on a path that then declines to open
    # Studio.
    lifecycle.check()
    ensure_copy()
    lifecycle.check()
    devicebuild.ensure()
    _ensure_bridge()
    settle = time.monotonic() + 2.0
    while time.monotonic() < settle:
        lifecycle.check()
        if not _socket_live() or not _bridge_owner_live():
            raise RuntimeError(
                BRIDGE_DOWN + " (bridge died before Studio opened)"
            )
        time.sleep(0.2)
    lifecycle.check()
    subprocess.run(["/usr/bin/open", str(COPY)], check=True, timeout=15)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        lifecycle.check()
        if running() and _socket_live() and _bridge_owner_live():
            return
        time.sleep(0.25)
    if running() and not _socket_live():
        raise RuntimeError(BRIDGE_DOWN + " after Studio opened")
    raise RuntimeError("hidshim Studio copy did not stay running")


def reconnect(*, wait: float = 12.0) -> None:
    """After a replug: restart the host adb server, wait for the deck, relaunch Studio.

    A copy that survived unplug still holds a dead HID handle, and the next play
    then times out on video OPEN. Always quit the copy first. Does not switch
    HID to ADB — that is play.
    """
    _refuse_pending_bridge_cleanup()
    if running():
        _quit_copy()
    _quit_official()
    _stop_our_bridge()
    lifecycle.check()
    adb.restart_server()
    found = usb.detect()
    deadline = time.monotonic() + wait
    while (found or {}).get("mode") not in ("hid", "adb") and time.monotonic() < deadline:
        lifecycle.check()
        time.sleep(0.4)
        found = usb.detect()
    if (found or {}).get("mode") not in ("hid", "adb"):
        raise RuntimeError("덱이 USB에 없습니다. 케이블을 꽂은 다음 다시 연결하십시오")
    try:
        launch()
    except RuntimeError as error:
        if STUDIO_MISSING not in str(error):
            raise
        bridge_up()


def ensure_copy() -> None:
    if copy_exists() and not _shim_is_stale():
        return
    _require_build_tools()
    if not ORIGINAL.is_dir():
        raise RuntimeError(f"{STUDIO_MISSING} {ORIGINAL}")
    if not HIDSHIM_SRC.is_file():
        raise RuntimeError(f"missing hidshim source: {HIDSHIM_SRC}")
    COPY.parent.mkdir(parents=True, exist_ok=True)
    if COPY.exists():
        subprocess.run(["/bin/rm", "-rf", str(COPY)], check=True, timeout=60)
    subprocess.run(["/usr/bin/ditto", str(ORIGINAL), str(COPY)], check=True, timeout=120)
    info_path = COPY / "Contents/Info.plist"
    info = plistlib.loads(info_path.read_bytes())
    info["CFBundleIdentifier"] = "ulanzi.UlanziStudioADB"
    info["CFBundleName"] = "Ulanzi Studio ADB"
    info["CFBundleDisplayName"] = "Ulanzi Studio ADB"
    info_path.write_bytes(plistlib.dumps(info, sort_keys=False))
    frameworks = COPY / "Contents/Frameworks"
    shim = frameworks / "libhidapi.0.dylib"
    real = frameworks / "libhidapi.0.real.dylib"
    if real.exists():
        real.unlink()
    shim.rename(real)
    subprocess.run(
        ["install_name_tool", "-id", "@rpath/libhidapi.0.real.dylib", str(real)],
        check=True,
        timeout=30,
    )
    sdk = subprocess.check_output(
        ["xcrun", "--sdk", "macosx", "--show-sdk-path"], text=True, timeout=30
    ).strip()
    subprocess.run(
        [
            "clang",
            "-arch",
            "arm64",
            "-dynamiclib",
            "-O2",
            "-isysroot",
            sdk,
            str(HIDSHIM_SRC),
            "-o",
            str(shim),
            "-framework",
            "IOKit",
            "-framework",
            "CoreFoundation",
            "-lpthread",
        ],
        check=True,
        timeout=60,
    )
    subprocess.run(
        ["install_name_tool", "-id", "@rpath/libhidapi.0.dylib", str(shim)],
        check=True,
        timeout=30,
    )
    subprocess.run(
        ["codesign", "--force", "--deep", "--sign", "-", str(COPY)],
        check=True,
        timeout=120,
    )


def _open_bridge_log():
    """Open the bridge log privately: 0600, and never through a planted symlink or FIFO (A-115).

    The path is predictable and lives in world-writable `/tmp`, so a bare `open(..., "ab")` happily
    writes through a symlink somebody planted there and creates the file at the ambient umask. Both
    were observed on this host: `/tmp/d200-local-bridge.log` was mode 0644, 213 KB.

    `O_NOFOLLOW` refuses to traverse a symlink, and the mode (plus `fchmod`, so an older
    world-readable file is remediated rather than inherited) makes the file private. A path that
    cannot be opened safely is refused rather than written through — the same rule the endpoint probe
    already follows for a path it cannot classify.

    `O_NOFOLLOW` constrains one symlink hop and nothing else: a planted FIFO at the same path was
    adopted, and with no reader its blocking `O_WRONLY` open never returned, so `studio` hung during
    bridge bring-up with no message. `O_NONBLOCK` turns that open into an immediate refusal (ENXIO)
    when there is no reader, and the descriptor's own `fstat` refuses a FIFO that does have one. The
    check is on the inode this call opened, never on the path, so a later swap cannot change the
    verdict.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        descriptor = os.open(BRIDGE_LOG, flags, 0o600)
    except OSError as error:
        raise RuntimeError(
            f"cannot open the bridge log {BRIDGE_LOG} ({type(error).__name__}: {error}); refusing to "
            f"write through a path that is not a regular file"
        ) from error
    try:
        information = os.fstat(descriptor)
        if not stat.S_ISREG(information.st_mode):
            raise RuntimeError(
                f"cannot open the bridge log {BRIDGE_LOG} (mode "
                f"{oct(information.st_mode)} is not a regular file); refusing to write through a "
                f"path that is not a regular file"
            )
        os.fchmod(descriptor, 0o600)
    except BaseException:
        os.close(descriptor)
        raise
    return os.fdopen(descriptor, "ab", buffering=0)


def _pid_argv(pid: int) -> str:
    """The live argv of `pid`, or "" when it cannot be read. `-ww` + LC_ALL=C, as in `_copy_pids`."""
    try:
        listed = subprocess.check_output(
            ["ps", "-ww", "-axo", "pid=,command="],
            text=True,
            env=dict(os.environ, LC_ALL="C"),
        )
    except (subprocess.CalledProcessError, OSError):
        return ""
    for line in listed.splitlines():
        found, _, command = line.strip().partition(" ")
        if found.isdigit() and int(found) == pid:
            return command.strip()
    return ""


def _peer_pid(connection) -> int | None:
    """The pid on the far end of a connected AF_UNIX socket, or None when the kernel will not say.

    The same two reads as `_peer_pid` in vendor/d200-local-bridge.py (that process runs with only
    `vendor/` on its path, so the two cannot share code): Darwin `LOCAL_PEERPID` at `SOL_LOCAL`, whose
    numbers live in `sys/un.h` rather than Python's `socket`, and Linux `SO_PEERCRED`.
    """
    if sys.platform == "darwin":
        sol_local, local_peerpid = 0, 0x002
        try:
            raw = connection.getsockopt(sol_local, local_peerpid, struct.calcsize("i"))
            pid = struct.unpack("i", raw)[0]
        except (OSError, struct.error):
            return None
        return pid if pid > 0 else None
    option = getattr(socket, "SO_PEERCRED", None)
    if type(option) is not int:
        return None
    try:
        raw = connection.getsockopt(socket.SOL_SOCKET, option, struct.calcsize("3i"))
        pid = struct.unpack("3i", raw)[0]
    except (OSError, struct.error):
        return None
    return pid if pid > 0 else None


def _socket_owner_pid() -> int | None:
    """The pid of the process listening on SOCKET, as the kernel reports it, or None."""
    probe = None
    try:
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(_PROBE_TIMEOUT)
        probe.connect(str(SOCKET))
        return _peer_pid(probe)
    except OSError:
        return None
    finally:
        if probe is not None:
            probe.close()


def _owned_bridge_pid() -> int | None:
    """The pid of the bridge serving SOCKET when that bridge is ours, else None (A-133).

    `_socket_state()` cannot tell our bridge from any other listener: a successful `connect()` is all
    it has, and that verdict is deliberately ownership-agnostic because it exists to answer "may this
    path be unlinked?" (A-114), not "who owns it?".

    Ownership is the process the kernel names as the socket's listener, and its argv must name this
    checkout's bridge script -- the same argv discipline `play._player_identity` and `_copy_pids`
    use, so a recycled pid cannot satisfy it. Nothing on disk is consulted. The previous source was
    the bridge's `/tmp` state record, and a record is only a claim: it can be deleted under a live
    bridge (`tmp_cleaner`, observed) or name a pid that does not hold the socket at all.
    """
    pid = _socket_owner_pid()
    if pid is None:
        return None
    argv = _pid_argv(pid)
    return pid if argv and str(BRIDGE) in argv else None


def _bridge_owner_live() -> bool:
    """True only when the listener on SOCKET is a bridge of ours (see `_owned_bridge_pid`)."""
    return _owned_bridge_pid() is not None


def _bridge_lost_deck() -> bool:
    """True when the deck is back in HID mode although a bridge of ours holds SOCKET.

    Call only once the listener is known to be ours. A running bridge keeps the deck in ADB (its
    preload suppresses zkgui's switch back to HID), so a deck that enumerates as HID under it means
    the bridge lost the deck: its revive failed and it kept accepting clients with nothing behind
    them (observed: pid 4799 for 10 days, `adb devices` empty, every play refused). An absent deck or
    a USB backend that cannot answer is not this case; the checks after this one report those.
    """
    try:
        found = usb.detect()
    except Exception:
        return False
    return (found or {}).get("mode") == "hid"


def _replace_lost_bridge() -> None:
    """Stop our bridge when it has lost the deck, so the caller brings a working one up."""
    if _bridge_owner_live() and _bridge_lost_deck():
        print(f"{BRIDGE.name} lost the deck (it is back in HID mode); replacing it", file=sys.stderr)
        _stop_our_bridge()


def _stranger_refusal(action: str) -> RuntimeError:
    """The one-line refusal for a live listener that is not our bridge, naming its pid if known."""
    pid = _socket_owner_pid()
    holder = f"a listener (pid {pid})" if pid is not None else "a listener"
    return RuntimeError(
        f"{holder} holds {SOCKET} but no live {BRIDGE.name} of ours owns it; refusing to {action} "
        f"an unidentified bridge. Stop that process, or remove {SOCKET} if it is a leftover, and retry"
    )


def _socket_state() -> tuple[str, str]:
    """Classify the bridge endpoint: ``("live" | "dead" | "undeterminable", reason)``.

    Same discipline as `socket_listener_live` in vendor/d200-local-bridge.py: only a refused
    connection or a missing path proves that no listener owns the endpoint. Every other failure
    (EMFILE, a drain timeout, EACCES, a path that is not a socket) means liveness cannot be
    excluded, so a caller must not unlink the path.

    The socket construction sits inside the `try`, so fd exhaustion cannot escape as a raise: this
    is a probe, and its answer is a state, not an exception.
    """
    if not SOCKET.exists():
        return _ENDPOINT_DEAD, "endpoint is absent"
    try:
        if not SOCKET.is_socket():
            return _ENDPOINT_UNDETERMINABLE, "path exists and is not a socket"
    except OSError as error:
        return _ENDPOINT_UNDETERMINABLE, f"{type(error).__name__}: {error}"
    probe = None
    try:
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(_PROBE_TIMEOUT)
        probe.connect(str(SOCKET))
        return _ENDPOINT_LIVE, ""
    except (ConnectionRefusedError, FileNotFoundError):
        return _ENDPOINT_DEAD, "no listener accepted the connection"
    except OSError as error:
        return _ENDPOINT_UNDETERMINABLE, f"{type(error).__name__}: {error}"
    finally:
        if probe is not None:
            probe.close()


def _socket_live() -> bool:
    """True only when a probe reached a listening bridge. Undeterminable is not live.

    Only for callers whose question really is "is the bridge up yet?" — the post-spawn readiness
    poll. Every decision that can *destroy* something (reclaiming the path, spawning a second
    bridge) goes through `_socket_state()`, because collapsing undeterminable into False is what
    let the caller remove a live endpoint.
    """
    return _socket_state()[0] == _ENDPOINT_LIVE


def _undeterminable_endpoint(reason: str) -> RuntimeError:
    """One-line refusal used wherever the endpoint cannot be classified."""
    return RuntimeError(
        f"cannot verify whether a bridge is already listening on {SOCKET} ({reason}); "
        f"leaving the endpoint alone and not starting a second bridge"
    )


def _bus_serial() -> str:
    """The deck's serial as reported by the bus. Never stored, never hard-coded."""
    found = usb.detect()
    if found and found.get("mode") == "adb" and found.get("serial"):
        return str(found["serial"])
    # HID is positive evidence that this deck is not an ADB transport yet.
    # Never substitute an unrelated phone from `adb devices`.
    return ""


def _usb_reports_adb(serial: str) -> bool:
    """True only when the USB layer itself reports this serial in ADB mode (H3).

    Deliberately not `_bus_serial()`, which falls back to `adb devices`: a server that can
    already see the deck is not a stale server, and restarting it would kill a healthy one.
    An unusable backend is not evidence either, so it means "do not touch the server".
    """
    try:
        found = usb.detect()
    except Exception:
        return False
    if not found or found.get("mode") != "adb":
        return False
    reported = found.get("serial")
    return reported is not None and str(reported) == serial


def _adb_serial() -> str:
    """Bus serial, switching the deck off HID first.

    The deck enumerates as HID or as ADB, never both, so a deck that is still on
    HID is moved over with the same 0x00ff report `play` uses before the bridge
    can open a session.
    """
    serial = _bus_serial()
    if serial:
        return serial
    usb.enable_adb()
    serial = _bus_serial()
    if not serial:
        raise RuntimeError("D200 is not enumerating through ADB: no bridge serial")
    return serial


def _device_ready(serial: str, *, timeout: float) -> bool:
    """Wait until the deck runs an allowlisted shell command again.

    `getprop` is the cheapest command the adb allowlist already permits, and a
    successful one proves the device shell is answering, which is what the
    bridge's own staging needs.
    """
    deadline = time.monotonic() + timeout
    while True:
        lifecycle.check()
        try:
            result = adb.run(
                ["-s", serial, "shell", "getprop sys.usb.config"],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except subprocess.SubprocessError:
            result = None
        if result is not None and result.returncode == 0:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)


def _spawn_bridge(serial: str, log, *, detach: bool = True) -> subprocess.Popen:
    env = os.environ.copy()
    previous = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(VENDOR) if not previous else str(VENDOR) + os.pathsep + previous
    # Detach from the caller: a CLI/GUI/tool parent exiting must not take the
    # bridge with it. The wrapper double-forks, then execs the real argv.
    wrapper = (
        "import os, sys\n"
        "if os.fork():\n"
        "    os._exit(0)\n"
        "os.setsid()\n"
        "if os.fork():\n"
        "    os._exit(0)\n"
        "os.execvpe(sys.argv[1], sys.argv[1:], os.environ)\n"
    )
    argv = [
        sys.executable,
        "-B",
        "-u",
        str(BRIDGE),
        "--adb",
        adb.require_adb(),
        "--serial",
        serial,
        "--state-file",
        str(BRIDGE_STATE),
        "--hid-vid",
        f"{HID_VID:04x}",
        "--hid-pid",
        f"{HID_PID:04x}",
    ]
    return lifecycle.spawn(
        [sys.executable, "-c", wrapper, *argv] if detach and not lifecycle.managed() else argv,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        env=env,
    )


def _stop_owned_bridge(child: subprocess.Popen, *, timeout: float = 5.0) -> None:
    """Reap this attempt's own child only; a foreign bridge is never touched."""
    if child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError("bridge cleanup is still pending; not replacing it") from None


def _stop_verifier_bridge(child: subprocess.Popen, *, timeout: float = 60.0) -> bool:
    """Allow device restoration to finish; never SIGKILL the verifier's bridge.

    DeviceProxy.close can spend 12 seconds waiting for restoration, then perform
    several bounded device cleanup steps. A five-second kill truncates that work.
    A timeout means cleanup is still pending, not permission to force the deck down.
    """
    if child.poll() is not None:
        return True
    child.terminate()
    try:
        child.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return False
    return True


def _bridge_process_pids() -> set[int]:
    """Conservative veto census, never authority to signal or adopt a process."""
    try:
        listed = subprocess.check_output(
            ["ps", "-ww", "-axo", "pid=,command="], text=True,
            env=dict(os.environ, LC_ALL="C"), timeout=5.0,
        )
    except (subprocess.SubprocessError, OSError) as error:
        raise RuntimeError(
            "cannot rule out pending bridge cleanup; not restarting or replacing it"
        ) from error
    candidates = set()
    for line in listed.splitlines():
        pid, _, argv = line.strip().partition(" ")
        if pid.isdigit() and str(BRIDGE) in argv:
            candidates.add(int(pid))
    return candidates


def _refuse_pending_bridge_cleanup() -> None:
    """A disconnected listener can still be restoring the device.

    Records and the process census are vetoes only. The census also covers a
    long-lived bridge whose /tmp record was removed by the system's cleaner.
    Socket ownership remains the only authority to signal or adopt a bridge.
    """
    candidates = _bridge_process_pids()
    try:
        record = json.loads(BRIDGE_STATE.read_text())
        pid = record.get("pid") if isinstance(record, dict) else None
    except (OSError, ValueError):
        pid = None
    if type(pid) is int and pid > 0 and str(BRIDGE) in _pid_argv(pid):
        candidates.add(pid)
    if candidates - {_owned_bridge_pid()}:
        raise RuntimeError("bridge cleanup is still pending; not restarting or replacing it")


def _process_still_exists(pid: int) -> bool:
    """Only ESRCH proves exit; unreadable argv or EPERM does not."""
    if os.name != "posix":
        raise RuntimeError("process liveness checks require POSIX signals")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _stop_our_bridge(*, timeout: float = 60.0) -> None:
    """Request graceful restoration and refuse replacement until it finishes."""
    _refuse_pending_bridge_cleanup()
    pid = _owned_bridge_pid()
    if pid is None:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _process_still_exists(pid):
            return
        time.sleep(0.2)
    raise RuntimeError(
        f"bridge cleanup is still pending after {timeout:g}s; leaving it to restore "
        "the deck without SIGKILL and not starting another bridge"
    )


def require_bridge_or_start_it() -> None:
    """`require_bridge()`, or start one when this host has no Studio to start it instead.

    `play` calls this. The distinction exists because the two hosts have different remedies for the
    same missing bridge:

    * Studio installed -- `studio` is the command that owns a bridge, and a tool that starts one owns
      exactly that process. `play` returns as soon as the player survives its grace window while the
      bridge must serve the whole session, so it has no lifecycle for one. Refuse, and name
      `ghostdeck studio` as the fix -- T19 unchanged.
    * No Studio -- there is no `studio` command that can work (it hard-fails at `ensure_copy()` with
      "install official Studio at ..."), so refusing would name a command the user cannot run and
      block video playback for a reason unrelated to playing video. The bridge is a
      byte-transparent transport started from `--adb`/`--serial` alone; Studio is only the keys
      glued to it. So `play` brings it up and owns it.

    Both branches run through the same refusals first, so neither can adopt a stranger's listener
    (A-133) or act on an endpoint it cannot classify. Nothing device-side happens until the endpoint
    has been classified, which is what keeps T19's "costs nothing" property intact for the refusal
    path.
    """
    if ORIGINAL.is_dir():
        require_bridge()
        return
    lifecycle.check()
    endpoint, reason = _socket_state()
    if endpoint == _ENDPOINT_UNDETERMINABLE:
        raise _undeterminable_endpoint(reason)
    if endpoint == _ENDPOINT_LIVE:
        if not _bridge_owner_live():
            raise _stranger_refusal("use")
        if not _bridge_lost_deck():
            return
        # Ours but it lost the deck. On this host `play` owns the bridge, so it replaces it.
        _stop_our_bridge()
    # No Studio and no bridge: this is the one path where `play` owns the process it starts.
    bridge_up()


def require_bridge() -> None:
    """One-line refusal when the bridge this project spawns is not serving `SOCKET`, else return.

    `play` needs a bridge and must not start one. The player's first device-side act is
    `connect_bridge(BRIDGE_SOCKET)` before `videoOpen` (vendor/d200-color-play.py), so with nothing
    listening the child dies with a raw `ConnectionRefusedError` and the user is told neither what
    was missing nor what to run. `_ensure_bridge()` is the thing that *starts* a bridge, and it does
    real device work (it moves the deck off HID and waits for it to answer device commands), so it
    stays where it is: `studio`, the command that owns the copied app the bridge exists to serve.
    The documented rule is that a tool which starts a bridge owns exactly the process it created and
    releases only that one; `play` has no lifecycle for a long-lived process it outlives (it returns
    as soon as the player survives the grace window, while the bridge must serve the whole session).
    The user needs `ghostdeck studio` anyway: simultaneous operation *is* the shim, so there is no
    path where `play` works without the copy running.

    Only `play` and `studio` depend on the bridge. `stop` - the recovery command - and the read-only
    `detect`/`status` never touch it, and that must stay true: they are exactly what a user
    needs while the bridge is down. Do not move this call into `stop`.

    Liveness is not ownership (A-133): a live listener that no live bridge of ours owns would leave
    the player talking to a stranger, so it is refused with the same reasoning `launch()` uses.
    """
    endpoint, probe_reason = _socket_state()
    if endpoint == _ENDPOINT_LIVE:
        if not _bridge_owner_live():
            raise _stranger_refusal("start the player against")
        if not _bridge_lost_deck():
            return
        # `play` must not start or stop a bridge on a Studio host, so it says the bridge is down. The
        # phrase is `BRIDGE_DOWN`, which is what makes the window run `studio`, and `launch()`
        # replaces the lost bridge.
        raise RuntimeError(
            f"{BRIDGE_DOWN} for the deck (it is back in HID mode): run `ghostdeck studio` to replace "
            f"the bridge, then re-run `ghostdeck play`"
        )
    if endpoint == _ENDPOINT_UNDETERMINABLE:
        raise _undeterminable_endpoint(probe_reason)
    raise RuntimeError(
        f"{BRIDGE_DOWN} ({probe_reason}), and the player reaches the deck "
        f"through it: run `ghostdeck studio` first (it starts the bridge and the Studio copy), then "
        f"re-run `ghostdeck play`"
    )


def _require_reusable_bridge(reuse_existing: bool) -> None:
    if not reuse_existing:
        raise RuntimeError(
            f"a listener already holds {SOCKET}; refusing to adopt an existing session. "
            "Close the session in its owning application, then re-run the hardware check"
        )
    if not _bridge_owner_live():
        raise _stranger_refusal("use")


def _ensure_bridge(*, reuse_existing: bool = True) -> subprocess.Popen | None:
    """Start a bridge, reusing a verified listener only when the caller permits it."""
    _refuse_pending_bridge_cleanup()
    endpoint, probe_reason = _socket_state()
    if endpoint == _ENDPOINT_LIVE:
        _require_reusable_bridge(reuse_existing)
        return
    if endpoint == _ENDPOINT_UNDETERMINABLE:
        raise _undeterminable_endpoint(probe_reason)
    if not BRIDGE.is_file():
        raise RuntimeError(f"bridge missing: {BRIDGE}")
    log = _open_bridge_log()
    reason = "hidshim bridge socket did not come up"
    server_restarted = False
    try:
        for attempt in range(BRIDGE_ATTEMPTS):
            lifecycle.check()
            if attempt:
                time.sleep(BRIDGE_RETRY_DELAY)
            try:
                serial = _adb_serial()
            except Exception as error:
                reason = str(error) or type(error).__name__
                continue
            lifecycle.check()
            ready = _device_ready(serial, timeout=BRIDGE_READY_TIMEOUT)
            lifecycle.check()
            if not ready and not server_restarted and _usb_reports_adb(serial):
                # H3, observed on the physical deck: the USB layer reports the deck in ADB mode
                # while the *host adb server* still has no transport for it, so `adb devices` is
                # empty and every allowlisted device command fails. That server will never start
                # answering on its own, so the 25s wait above cannot succeed however often it is
                # repeated; restarting the server is what fixed it on the deck. Bounded to one
                # restart per bring-up: a genuinely dead deck must not make this loop kill a
                # server that other tools are using, once per attempt.
                server_restarted = True
                try:
                    adb.restart_server()
                except Exception as error:
                    reason = f"the host adb server could not be restarted: {error}"
                    continue
                ready = _device_ready(serial, timeout=BRIDGE_READY_TIMEOUT)
            if not ready:
                reason = "D200 stopped answering device commands after switching to ADB"
                if server_restarted:
                    reason += (
                        "; the host adb server was restarted (adb kill-server; adb start-server) "
                        "because the deck already enumerated through ADB, and it still does not answer"
                    )
                continue
            # Re-probe immediately before spawning: a bridge that came up meanwhile is used as
            # is, an unclassifiable endpoint refuses, and only a proven-dead path is reclaimed.
            _refuse_pending_bridge_cleanup()
            endpoint, probe_reason = _socket_state()
            if endpoint == _ENDPOINT_LIVE:
                _require_reusable_bridge(reuse_existing)
                return
            if endpoint == _ENDPOINT_UNDETERMINABLE:
                raise _undeterminable_endpoint(probe_reason)
            try:
                SOCKET.unlink()
            except FileNotFoundError:
                pass
            # A verifier needs exact process ownership, not a detached wrapper PID.
            child = (_spawn_bridge(serial, log) if reuse_existing
                     else _spawn_bridge(serial, log, detach=False))
            retained = False
            try:
                deadline = time.monotonic() + BRIDGE_WAIT
                while time.monotonic() < deadline:
                    lifecycle.check()
                    if _socket_live() and _bridge_owner_live():
                        if reuse_existing:
                            if lifecycle.managed() and _owned_bridge_pid() != child.pid:
                                raise RuntimeError("bridge listener changed during bring-up; refusing to adopt it")
                            return
                        if _owned_bridge_pid() == child.pid and child.poll() is None:
                            retained = True
                            return child
                        raise RuntimeError("bridge listener changed during bring-up; refusing to adopt it")
                    if child.poll() is not None and child.returncode != 0:
                        reason = f"hidshim bridge exited with status {child.returncode}"
                        break
                    time.sleep(0.2)
            finally:
                # Strict callers cannot clean up a child they never received, including
                # when a probe raises or the verifier is interrupted during startup.
                if not reuse_existing and not retained:
                    if not _stop_verifier_bridge(child):
                        raise RuntimeError(
                            "bridge cleanup is still pending after 60s; leaving it to restore "
                            "the deck without SIGKILL and not starting another bridge"
                        )
            if reuse_existing:
                _stop_owned_bridge(child)
    finally:
        log.close()
    raise RuntimeError(reason)
