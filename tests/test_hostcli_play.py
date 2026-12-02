"""`ghostdeck play` must not report a successful start for a player that is not running (A-103).

Everything here is device-free: `devicebuild.ensure`, `usb.detect` and
`adb.require_adb` are stubbed, `VENDOR_PLAY` is redirected to a temp script, and HOME points at
`tmp_path`, so nothing is compiled, copied, spawned against a real deck, or written to the
operator's `~/.ghostdeck`.

T19 adds the other half of a start's preconditions: the player cannot stream without the hidshim
bridge, so `play` refuses without one. Those tests redirect the bridge endpoint (`SOCKET`,
`BRIDGE_STATE`) into `tmp_path` and poison `studio._socket_state`; none of them bind a socket, so
they cannot see or disturb a real bridge or a real deck.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))


@pytest.fixture
def deck_home(tmp_path, monkeypatch):
    """A stubbed deck path plus a temp HOME, so start_play can reach `Popen` and nothing else.

    T19 added one more precondition to reaching `Popen`: the hidshim bridge must be serving
    `SOCKET`. It is stubbed here like every other precondition (`devicebuild.ensure`,
    `usb.detect`, `adb.require_adb`) - liveness and ownership are two lambdas, so no test in this file
    opens a socket, and none can see or disturb a real bridge. A test that wants the refusal
    overrides `_socket_state` with `_ENDPOINT_DEAD`.

    `_require_tools` is stubbed for the same reason (C-157): it is the one precondition that reads
    the ambient PATH, so without this stub the two tests that reach `Popen` pass only on a host that
    happens to have `ffmpeg` installed. The tool hints themselves are covered in
    `test_hostcli_tools.py`.
    """
    from ghostdeck import devicebuild, play, state, studio, usb

    home = tmp_path / "home"
    (home / ".ghostdeck").mkdir(parents=True)
    monkeypatch.setattr(state, "HOME", home / ".ghostdeck")
    monkeypatch.setattr(state, "STATE_PATH", home / ".ghostdeck" / "state.json")
    monkeypatch.setattr(devicebuild, "ensure", lambda: None)
    monkeypatch.setattr(play, "_require_tools", lambda source: None)
    monkeypatch.setattr(play.adb, "require_adb", lambda: None)
    monkeypatch.setattr(usb, "detect", lambda: {"serial": "FAKESERIAL", "mode": "adb"})
    monkeypatch.setattr(studio, "SOCKET", tmp_path / "bridge.sock")
    monkeypatch.setattr(studio, "BRIDGE_STATE", tmp_path / "bridge.pid")
    monkeypatch.setattr(studio, "_socket_state", lambda: (studio._ENDPOINT_LIVE, ""))
    monkeypatch.setattr(studio, "_bridge_owner_live", lambda: True)
    monkeypatch.setattr(studio, "_bridge_lost_deck", lambda: False)
    monkeypatch.setattr(play, "_HOST_STATE", tmp_path / "d200-color-host.json")
    monkeypatch.setattr(play, "_host_claim", lambda pid: {"pid": pid, "phase": "active", "video": {"epoch": 1, "capability": "test-capability"}})
    # `play` chooses between `require_bridge` (refuse and name `ghostdeck studio`) and starting the
    # bridge itself, based on whether the official app is installed. That decision must be pinned, or
    # every test here would answer differently on a host that has it. The default is "installed"
    # because that is the documented contract; the Studio-free host is exercised explicitly below.
    official = tmp_path / "Ulanzi Studio.app"
    official.mkdir()
    monkeypatch.setattr(studio, "ORIGINAL", official)
    return home


def _player(tmp_path: Path, body: str) -> Path:
    """A stand-in vendor player. start_play launches it with `sys.executable`, so it is real Python."""
    path = tmp_path / "fakeplayer.py"
    path.write_text(body, encoding="utf-8")
    return path


def _source(tmp_path: Path) -> Path:
    path = tmp_path / "whatever.mov"
    path.write_bytes(b"not really a movie")
    return path


def test_start_play_raises_when_the_player_dies_on_startup(tmp_path, monkeypatch, deck_home):
    """The reported defect: `play` exited 0 with a dead player and a stale `play_pid`.

    Before the fix `start_play` returned None, `state.json` kept the dead pid, and `cli.main`
    returned 0 - the user was told playback had started while nothing was streaming.
    """
    from ghostdeck import play, state

    monkeypatch.setattr(play, "VENDOR_PLAY", _player(
        tmp_path,
        "import sys\nprint('boom', file=sys.stderr)\n"
        "print('{\"event\":\"hostVideoTerminal\"}', flush=True)\nraise SystemExit(3)\n",
    ))

    with pytest.raises(RuntimeError) as excinfo:
        play.start_play(str(_source(tmp_path)))

    assert "status 3" in str(excinfo.value), excinfo.value
    assert "nothing is playing" in str(excinfo.value), excinfo.value
    # The player's stderr goes to its log now, so its reason is read back from there -- the plain
    # line, not the JSON diagnostic record it logs after it.
    assert "boom" in str(excinfo.value), excinfo.value
    assert "hostVideoTerminal" not in str(excinfo.value), excinfo.value
    # The dead player must not be recorded as a running session.
    assert state.load()["play_pid"] is None
    assert not (deck_home / ".ghostdeck" / "play.pid").exists()
    assert play.playing() is False


def test_start_play_records_a_player_that_stays_up(tmp_path, monkeypatch, deck_home):
    """The other direction: a player that survives the grace window is still recorded as before.

    A-104 canary: `state.save` is poisoned for the whole call, so a revert to the old
    `load()`-then-`save()` record path fails here immediately rather than only under a race.
    """
    from ghostdeck import play, state

    def forbidden(data):
        raise AssertionError(
            "start_play wrote state with a whole-dict save(); that read is outside the lock (A-104)"
        )

    monkeypatch.setattr(play.gdstate, "save", forbidden)
    monkeypatch.setattr(
        play, "VENDOR_PLAY", _player(tmp_path, "import time\ntime.sleep(60)\n")
    )

    play.start_play(str(_source(tmp_path)))

    data = state.load()
    assert isinstance(data["play_pid"], int) and data["play_pid"] > 0
    # Both spellings are written by the one locked update, not by a stale whole-dict write.
    assert data["play"]["pid"] == data["play_pid"]
    assert (deck_home / ".ghostdeck" / "play.pid").is_file()
    assert play.playing() is True

    # Leave nothing running: this is the player `start_play` just launched.
    import os
    import signal

    os.kill(data["play_pid"], signal.SIGTERM)


def test_play_returns_while_the_player_keeps_running_under_captured_output(tmp_path):
    """The GUI runs `play` with captured stdout/stderr and waits for EOF.

    The player is detached and outlives `play`. When it inherited those pipes, the GUI's read never
    saw EOF, so every track switch took the GUI's whole 30s timeout (measured 20.5s for a 20s clip,
    returning only when the player itself exited). `play` has to return in about its own grace time.
    """
    home = tmp_path / "home"
    (home / ".ghostdeck").mkdir(parents=True)
    player = _player(tmp_path, "import time\nprint('player says hi', flush=True)\ntime.sleep(30)\n")
    driver = tmp_path / "driver.py"
    driver.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parents[1] / 'src')!r})\n"
        "from pathlib import Path\n"
        "from ghostdeck import devicebuild, play, state, studio, usb\n"
        f"state.HOME = Path({str(home / '.ghostdeck')!r})\n"
        "state.STATE_PATH = state.HOME / 'state.json'\n"
        "devicebuild.ensure = lambda: None\n"
        "play._require_tools = lambda source: None\n"
        "play.adb.require_adb = lambda: None\n"
        "usb.detect = lambda: {'serial': 'FAKESERIAL', 'mode': 'adb'}\n"
        "studio.require_bridge_or_start_it = lambda: None\n"
        "play._kill_play = lambda **k: None\n"
        "play._signal_speakers = lambda: None\n"
        "play.abandon_host_session = lambda *a: None\n"
        f"play._HOST_STATE = Path({str(tmp_path / 'host.json')!r})\n"
        "play._host_claim = lambda pid: {'pid': pid, 'phase': 'active', 'video': {'epoch': 1, 'capability': 'test'}}\n"
        f"play.VENDOR_PLAY = Path({str(player)!r})\n"
        f"play.start_play({str(_source(tmp_path))!r})\n"
        "print(state.load()['play_pid'])\n",
        encoding="utf-8",
    )
    began = time.monotonic()
    result = subprocess.run([sys.executable, str(driver)], capture_output=True, text=True, timeout=25)
    elapsed = time.monotonic() - began
    pid = int(result.stdout.strip().splitlines()[-1])
    try:
        assert result.returncode == 0, result.stderr
        assert elapsed < 8, f"play blocked for {elapsed:.1f}s on the detached player's pipes"
        assert "player says hi" not in result.stdout + result.stderr
        deadline = time.monotonic() + 5
        log = home / ".ghostdeck" / "player.log"
        while "player says hi" not in (log.read_text() if log.exists() else "") and time.monotonic() < deadline:
            time.sleep(0.1)
        assert "player says hi" in log.read_text(), "the player's output was lost instead of logged"
    finally:
        os.kill(pid, signal.SIGKILL)


def test_start_play_leaves_the_studio_copy_running(tmp_path, monkeypatch, deck_home):
    """Video sits behind Studio through the zkgui color-key. play must not quit the copy."""
    from ghostdeck import play, studio, state
    import os
    import signal

    monkeypatch.setattr(studio, "running", lambda: True)

    def forbidden(**kwargs):
        raise AssertionError("start_play quit the hidshim copy")

    monkeypatch.setattr(studio, "_quit_copy", forbidden)
    monkeypatch.setattr(play, "VENDOR_PLAY", _player(tmp_path, "import time\ntime.sleep(60)\n"))
    play.start_play(str(_source(tmp_path)))
    os.kill(state.load()["play_pid"], signal.SIGTERM)



def test_start_play_rejects_an_unusable_source_before_any_device_work(tmp_path, monkeypatch, deck_home):
    """A-103's second half: SOURCE was passed straight to the child argv with no validation.

    The check must be ordered before the compile/detect steps, and it must not touch the device path
    or even create `~/.ghostdeck` - a typo should cost nothing and name the input the user typed.
    `deck_home` is required, not decorative: without it `state.load()` below would read the
    operator's real `~/.ghostdeck/state.json` and this test would be asserting on live state.
    """
    from ghostdeck import play, state

    reached: list[str] = []
    monkeypatch.setattr(play, "_require_tools", lambda source: reached.append("tools"))
    monkeypatch.setattr(play.adb, "require_adb", lambda: reached.append("adb"))
    monkeypatch.setattr(play.devicebuild, "ensure", lambda: reached.append("devicebuild"))
    monkeypatch.setattr(play.usb, "detect", lambda: reached.append("detect") or {"mode": "adb"})
    monkeypatch.setattr(play.gdstate, "ensure_dirs", lambda: reached.append("ensure_dirs"))

    with pytest.raises(RuntimeError) as excinfo:
        play.start_play(str(tmp_path / "typo.mov"))

    assert "not a file and is not a URL" in str(excinfo.value), excinfo.value
    assert "typo.mov" in str(excinfo.value), excinfo.value
    # Everything before the check ran exactly once; nothing past it ran at all.
    assert reached == ["tools", "adb"], reached
    assert state.load()["play_pid"] is None


def test_validate_source_accepts_urls_and_rejects_missing_paths(tmp_path):
    """The source check itself: a URL is not a file, and a missing path is neither."""
    from ghostdeck import play

    play._validate_source("https://example.com/clip.mp4")  # must not raise
    existing = tmp_path / "real.mov"
    existing.write_bytes(b"x")
    play._validate_source(str(existing))  # must not raise

    with pytest.raises(RuntimeError) as excinfo:
        play._validate_source(str(tmp_path / "absent.mov"))
    assert "not a file and is not a URL" in str(excinfo.value)


def test_start_play_refuses_without_the_bridge_and_spawns_nothing(tmp_path, monkeypatch, deck_home):
    """T19: with no bridge, `play` must refuse with the command that starts one, and do nothing else.

    The live report was a raw `ConnectionRefusedError: [Errno 61] Connection refused` out of the
    player, because the player's first device-side act is `connect_bridge(BRIDGE_SOCKET)` and
    `play` never checked. The refusal has to be the same one line whether the user typed the command
    or called this function, and it must come before anything that costs something: no state dir, no
    device-binary build, no USB probe, no virtual HID, no player. `_ENDPOINT_DEAD` covers both "no
    socket file" and "socket file nobody listens on", so it is exercised here with the absent path.
    """
    from ghostdeck import play, studio

    # The fixture presents a live bridge of ours; this is the report's case instead: nothing is
    # listening. (`_ENDPOINT_DEAD` is also what a socket file nobody listens on returns.)
    monkeypatch.setattr(studio, "_socket_state", lambda: (studio._ENDPOINT_DEAD, "endpoint is absent"))

    def forbidden(*args, **kwargs):
        raise AssertionError("start_play ran a step it must reach only with a live bridge")

    spawned: list[list[str]] = []
    monkeypatch.setattr(play, "_require_tools", lambda source: None)
    monkeypatch.setattr(play.gdstate, "ensure_dirs", forbidden)
    monkeypatch.setattr(play.devicebuild, "ensure", forbidden)
    monkeypatch.setattr(play.usb, "detect", forbidden)
    monkeypatch.setattr(play.gdstate, "update", forbidden)
    monkeypatch.setattr(
        play,
        "subprocess",
        types.SimpleNamespace(
            Popen=lambda *args, **kwargs: spawned.append(args[0]),
            TimeoutExpired=subprocess.TimeoutExpired,
        ),
    )

    with pytest.raises(RuntimeError) as excinfo:
        play.start_play(str(_source(tmp_path)))

    message = str(excinfo.value)
    assert "\n" not in message, message
    assert "hidshim bridge is not running" in message, message
    assert "ghostdeck studio" in message, message
    assert spawned == [], spawned
    # `ensure_dirs` is poisoned above, so a state file here would mean the refusal ran late.
    assert not (deck_home / ".ghostdeck" / "state.json").exists()


def test_play_brings_up_the_bridge_itself_when_studio_is_not_installed(tmp_path, monkeypatch, deck_home):
    """Video playback must not require the official Studio app (the whole point of decoupling).

    The bridge is a byte-transparent transport started from `--adb`/`--serial` alone; Studio is only
    the keys glued to that transport. `launch()` ran `ensure_copy()` -- which hard-fails with
    "install official Studio at ..." -- before `_ensure_bridge()`, so a host without
    `/Applications/Ulanzi Studio.app` could not start a bridge, and `play` therefore refused for a
    reason that had nothing to do with playing video. With no app there is no `studio` command to
    run, so `play` owns the bridge itself.
    """
    from ghostdeck import play, studio

    monkeypatch.setattr(studio, "ORIGINAL", tmp_path / "no-official-studio.app")
    monkeypatch.setattr(
        studio, "_socket_state", lambda: (studio._ENDPOINT_DEAD, "absent"))
    # `bridge_up()` is the Studio-free path and is what `play` must choose here.
    started: list[int] = []
    monkeypatch.setattr(studio, "bridge_up", lambda: started.append(1))
    monkeypatch.setattr(play, "VENDOR_PLAY", _player(tmp_path, "import time\ntime.sleep(60)\n"))

    play.start_play(str(_source(tmp_path)))
    assert started == [1], "play did not bring the bridge up itself"

    import os
    import signal

    from ghostdeck import state

    os.kill(state.load()["play_pid"], signal.SIGTERM)


def test_play_still_requires_studio_to_have_started_the_bridge_when_it_is_installed(
    tmp_path, monkeypatch, deck_home
):
    """With the app present the old contract stands: `play` refuses and names the command to run.

    That is the documented rule -- a tool that starts a bridge owns exactly that process, and `play`
    returns before the session ends, so it has no lifecycle for one. The exemption above exists only
    for the host where that rule leaves no way forward at all.
    """
    from ghostdeck import play, studio

    # The fixture already pins `ORIGINAL` at an existing directory (Studio installed) and a live
    # bridge; this test makes the bridge absent, which is the state whose remedy is `ghostdeck
    # studio`. `bridge_up` must not be reached: Studio is what starts the bridge on this host.
    monkeypatch.setattr(studio, "_socket_state", lambda: (studio._ENDPOINT_DEAD, "absent"))
    monkeypatch.setattr(
        studio, "bridge_up", lambda: pytest.fail("play started a bridge Studio should have started")
    )

    with pytest.raises(RuntimeError) as excinfo:
        play.start_play(str(_source(tmp_path)))
    message = str(excinfo.value)
    assert "hidshim bridge is not running" in message, message
    assert "ghostdeck studio" in message, message


def test_bridge_up_alone_refuses_a_stranger_and_an_undeterminable_endpoint(tmp_path, monkeypatch):
    """The Studio-free path must not become a way to adopt a listener that is not ours (A-133)."""
    from ghostdeck import studio

    monkeypatch.setattr(studio, "SOCKET", tmp_path / "bridge.sock")
    monkeypatch.setattr(studio, "_socket_state", lambda: (studio._ENDPOINT_LIVE, ""))
    monkeypatch.setattr(studio, "_bridge_owner_live", lambda: False)
    with pytest.raises(RuntimeError) as excinfo:
        studio.bridge_up()
    assert f"no live {studio.BRIDGE.name} of ours owns it" in str(excinfo.value)

    monkeypatch.setattr(
        studio, "_socket_state", lambda: (studio._ENDPOINT_UNDETERMINABLE, "EMFILE")
    )
    with pytest.raises(RuntimeError) as excinfo:
        studio.bridge_up()
    assert "leaving the endpoint alone" in str(excinfo.value), excinfo.value


def test_require_bridge_accepts_only_a_live_bridge_of_ours(tmp_path, monkeypatch):
    """Ownership, not liveness (A-133): only our own live bridge may satisfy the check.

    A listener that no live bridge of ours owns would leave the player talking to a stranger, and an
    endpoint that cannot be classified must not be reported as either. Both refusals are one line
    that names the socket and what to do, never a bare `socket.error`.
    """
    from ghostdeck import studio

    monkeypatch.setattr(studio, "SOCKET", tmp_path / "bridge.sock")
    monkeypatch.setattr(studio, "_socket_state", lambda: (studio._ENDPOINT_LIVE, ""))
    monkeypatch.setattr(studio, "_bridge_owner_live", lambda: True)
    monkeypatch.setattr(studio, "_bridge_lost_deck", lambda: False)
    studio.require_bridge()  # our own live bridge: the only case that may proceed

    # Ours, but the deck fell back to HID under it: the bridge lost the deck. `play` must not stop
    # it on a Studio host, so it reports the bridge as down -- the phrase that makes the window run
    # `studio`, which replaces it.
    monkeypatch.setattr(studio, "_bridge_lost_deck", lambda: True)
    with pytest.raises(RuntimeError) as excinfo:
        studio.require_bridge()
    assert studio.BRIDGE_DOWN in str(excinfo.value)
    assert "ghostdeck studio" in str(excinfo.value)
    monkeypatch.setattr(studio, "_bridge_lost_deck", lambda: False)

    monkeypatch.setattr(studio, "_bridge_owner_live", lambda: False)
    with pytest.raises(RuntimeError) as excinfo:
        studio.require_bridge()
    owner_message = str(excinfo.value)
    assert "\n" not in owner_message, owner_message
    assert f"no live {studio.BRIDGE.name} of ours owns it" in owner_message, owner_message
    assert "ghostdeck studio" not in owner_message, owner_message  # nothing to start here

    monkeypatch.setattr(
        studio,
        "_socket_state",
        lambda: (studio._ENDPOINT_UNDETERMINABLE, "EMFILE: too many open files"),
    )
    with pytest.raises(RuntimeError) as excinfo:
        studio.require_bridge()
    assert "leaving the endpoint alone" in str(excinfo.value), excinfo.value


def test_stop_detect_and_status_stay_usable_without_the_bridge(tmp_path, monkeypatch, deck_home):
    """T19: `play`/`studio` require a live bridge; recovery/reporting must not.

    `stop` may *read* socket liveness (to skip the zkswe bounce while Studio is
    up). It must not call `require_bridge`, must not fail when the probe says
    dead, and `detect`/`status` still must not touch the bridge at all.
    """
    from ghostdeck import cli, play, studio, usb

    def forbidden(*args, **kwargs):
        raise AssertionError("a recovery or reporting command consulted the bridge")

    monkeypatch.setattr(studio, "require_bridge", forbidden)
    monkeypatch.setattr(studio, "_bridge_owner_live", forbidden)
    monkeypatch.setattr(studio, "_socket_state", lambda: ("dead", "no listener accepted the connection"))
    monkeypatch.setattr(studio, "running", lambda: False)
    monkeypatch.setattr(studio, "copy_exists", lambda: False)
    monkeypatch.setattr(
        usb,
        "detect",
        lambda: {"serial": "FAKESERIAL", "vid": 0x18D1, "pid": 0xD002, "mode": "adb"},
    )
    monkeypatch.setattr(play, "deck_transport", lambda **kwargs: (None, "", []))

    assert cli._detect() == 0
    assert cli._status() == 0

    monkeypatch.setattr(play, "deck_transport", lambda **kwargs: ("FAKESERIAL", "device", []))
    monkeypatch.setattr(play, "_adb_mutate", lambda argv: None)
    monkeypatch.setattr(
        play.adb,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args=args, returncode=1, stdout="", stderr=""
        ),
    )
    play.stop()


def test_play_lifecycle_is_not_the_identity_or_wait_modules():
    """play.py was one 950-line file. Lifecycle, identity, and waits are now separate modules.

    The public names stay on `ghostdeck.play` so callers and tests keep patching one place; the
    bodies live in the modules named here. A revert that pastes the waits back into play.py fails
    because play.py must not define `_session_released`.
    """
    from ghostdeck import play, playident, playwait

    assert play.start_play is not None
    assert play.stop.__module__ == "ghostdeck.play"
    assert play.start_play.__module__ == "ghostdeck.play"
    assert play._session_released.__module__ == "ghostdeck.playwait"
    assert play._await_hid_return.__module__ == "ghostdeck.playwait"
    assert play._kill_play.__module__ == "ghostdeck.playident"
    assert play.deck_transport.__module__ == "ghostdeck.playident"
    assert playident._kill_play is play._kill_play
    assert playwait._session_released is play._session_released
    text = (ROOT / "src" / "ghostdeck" / "play.py").read_text(encoding="utf-8")
    assert "def _session_released" not in text
    assert "def _kill_play" not in text
    assert "def start_play" in text
    assert "def stop" in text


@pytest.mark.parametrize('claim', [None, {'phase': 'active', 'video': {'epoch': 0, 'capability': None}}, {'phase': 'terminal', 'video': {'epoch': 1, 'capability': 'old'}}])
def test_unopened_player_fails_and_reaps_only_owned_child(tmp_path, monkeypatch, deck_home, claim):
    from ghostdeck import play, state
    monkeypatch.setattr(play, '_OPEN_WAIT', 0.1)
    monkeypatch.setattr(play, '_PLAY_GRACE', 0.05)
    monkeypatch.setattr(play, '_host_claim', lambda pid: claim)
    monkeypatch.setattr(play, '_kill_play', lambda: None)
    monkeypatch.setattr(play, '_session_released', lambda **kwargs: True)
    monkeypatch.setattr(play, '_signal_speakers', lambda: None)
    player = _player(tmp_path, 'import time\ntime.sleep(60)\n')
    monkeypatch.setattr(play, 'VENDOR_PLAY', player)
    children = []
    popen = subprocess.Popen
    def spawn(*args, **kwargs):
        child = popen(*args, **kwargs)
        children.append(child)
        return child
    monkeypatch.setattr(play.subprocess, 'Popen', spawn)
    state.update(play_pid=987654)
    with pytest.raises(RuntimeError, match='video OPEN'):
        play.start_play(str(_source(tmp_path)))
    assert len(children) == 1
    assert children[0].poll() is not None
    assert state.load()['play_pid'] == 987654


def test_interrupted_grace_cancels_only_spawned_player(tmp_path, monkeypatch, deck_home):
    from ghostdeck import play
    class Child:
        pid = 123456
        stopped = False
        def wait(self, timeout):
            if self.stopped:
                return -15
            raise KeyboardInterrupt()
        def poll(self):
            return -15 if self.stopped else None
        def terminate(self):
            self.stopped = True
    child = Child()
    monkeypatch.setattr(play, '_kill_play', lambda: None)
    monkeypatch.setattr(play, '_signal_speakers', lambda: None)
    monkeypatch.setattr(play.subprocess, 'Popen', lambda *a, **k: child)
    with pytest.raises(KeyboardInterrupt):
        play.start_play(str(_source(tmp_path)))
    assert child.stopped


def test_delayed_claim_must_reach_open_before_success(tmp_path, monkeypatch, deck_home):
    from ghostdeck import play, state
    monkeypatch.setattr(play, '_PLAY_GRACE', 0.01)
    monkeypatch.setattr(play, '_OPEN_WAIT', 2)
    claims = iter([None, None, {'phase': 'active', 'video': {'epoch': 0}},
                   {'phase': 'active', 'video': {'epoch': 1, 'capability': 'valid'}}])
    monkeypatch.setattr(play, '_host_claim', lambda pid: next(claims))
    monkeypatch.setattr(play, 'VENDOR_PLAY', _player(tmp_path, 'import time\ntime.sleep(60)\n'))
    play.start_play(str(_source(tmp_path)))
    os.kill(state.load()['play_pid'], signal.SIGTERM)


def test_claim_replaced_during_open_cancels_owned_player(tmp_path, monkeypatch, deck_home):
    from ghostdeck import play
    monkeypatch.setattr(play, '_PLAY_GRACE', 0.01)
    monkeypatch.setattr(play, '_OPEN_WAIT', 1)
    claims = iter([{'phase': 'active', 'video': {'epoch': 0}}, None])
    monkeypatch.setattr(play, '_host_claim', lambda pid: next(claims))
    monkeypatch.setattr(play, 'VENDOR_PLAY', _player(tmp_path, 'import time\ntime.sleep(60)\n'))
    children = []
    popen = subprocess.Popen
    def spawn(*args, **kwargs):
        child = popen(*args, **kwargs)
        children.append(child)
        return child
    monkeypatch.setattr(play.subprocess, 'Popen', spawn)
    with pytest.raises(RuntimeError, match='ownership changed'):
        play.start_play(str(_source(tmp_path)))
    assert children[0].poll() is not None


@pytest.mark.parametrize("bad", [float("inf"), float("nan"), -1.0])
def test_start_play_rejects_a_bad_start_before_touching_the_running_session(
    tmp_path, monkeypatch, deck_home, bad
):
    """`--start inf|nan|-1` used to reach the vendor player (which rejects it) only after
    `_kill_play` had already ended the session that was running; nan and negatives were silently
    dropped and playback began at 0. Same rule as the player: finite and >= 0, checked first."""
    from ghostdeck import devicebuild, play, usb

    touched = []

    def tripwire(name):
        def hit(*args, **kwargs):
            touched.append(name)
            raise AssertionError(f"{name} ran before --start was validated")
        return hit

    monkeypatch.setattr(play, "_kill_play", tripwire("_kill_play"))
    monkeypatch.setattr(usb, "detect", tripwire("usb.detect"))
    monkeypatch.setattr(devicebuild, "ensure", tripwire("devicebuild.ensure"))
    monkeypatch.setattr(play.subprocess, "Popen", tripwire("Popen"))

    with pytest.raises(RuntimeError, match="--start"):
        play.start_play(str(_source(tmp_path)), start=bad)
    assert touched == []


@pytest.mark.parametrize("start, expected", [(0, None), (12.5, "12.500")])
def test_start_play_keeps_the_start_argv_for_valid_values(
    tmp_path, monkeypatch, deck_home, start, expected
):
    from ghostdeck import play

    argvs = []

    class FakePopen:
        pid = 4242

        def __init__(self, argv, *args, **kwargs):
            argvs.append(list(argv))

        returncode = None

        def poll(self):
            return None

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("fake", timeout)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(play, "_kill_play", lambda: None)
    monkeypatch.setattr(play, "_signal_speakers", lambda: None)
    monkeypatch.setattr(play.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(play, "VENDOR_PLAY", _player(tmp_path, "pass\n"))
    monkeypatch.setattr(play.time, "sleep", lambda s: None)
    try:
        play.start_play(str(_source(tmp_path)), start=start)
    except Exception:
        pass  # post-launch bookkeeping is out of scope; only the argv matters
    assert argvs, "Popen was never reached"
    argv = argvs[0]
    if expected is None:
        assert "--start" not in argv
    else:
        assert argv[argv.index("--start") + 1] == expected


def test_play_crop_rejects_non_ascii_signs_underscores_and_padding():
    """`play_crop` promises junk becomes auto, but `int()` let unrelated strings ride to ffmpeg.

    The vendor player parses `--crop` with a strict `w:h:x:y` regex and hands the string straight
    to the ffmpeg crop filter, so anything `play_crop` returns must be plain decimal with a positive
    width/height and non-negative offsets. `int()` accepts Arabic-Indic digits, `_` separators,
    `+`/`-` signs and internal padding, each of which previously fell through and reached the player.
    """
    from ghostdeck.play import play_crop

    for junk in (
        "\u0666\u0664\u0660:360:0:0",  # non-ASCII decimal digits
        "6_40:360:0:0",                # underscore digit separator
        "640:360:-8:0",                # negative offset
        "+640:360:0:0",                # leading sign
        "640 :360:0:0",                # internal padding
    ):
        assert play_crop(junk) == "auto"

    assert play_crop("auto") == "auto"
    assert play_crop("none") == "none"
    assert play_crop("640:360:0:8") == "640:360:0:8"
    assert play_crop("1920:804:0:138") == "1920:804:0:138"
    assert play_crop("0:360:0:0") == "auto"
    assert play_crop("0640:360:0:0") == "auto"


def test_player_died_reports_the_last_line_after_more_than_64_kib(tmp_path):
    """The docstring promises the player's own last line, so a chatty player (>64 KiB of
    frames before the Error line) must still be reported with that Error, not an early frame.
    The 64 KiB window is anchored at the end of the log, never before the start offset, and
    the partial line at the window's head is dropped instead of reported as a reason.
    """
    from ghostdeck import play

    log = tmp_path / "player.log"
    frames = b"".join(b"frame %06d ok\n" % i for i in range(8000))
    error = b"Error: decoder exploded\n"
    log.write_bytes(frames + error)
    message = str(play._player_died(1, log, 0))
    assert message == (
        "player exited with status 1 before it started: Error: decoder exploded; nothing is playing"
    )
    # The offset still fences off earlier sessions, even when the log has grown past 64 KiB.
    log.write_bytes(frames + error + b"frame 000000 ok\n")
    message = str(play._player_died(2, log, len(frames) + len(error)))
    assert message == (
        "player exited with status 2 before it started: frame 000000 ok; nothing is playing"
    )
