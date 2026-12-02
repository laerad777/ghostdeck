"""An unsupported host may inspect state, but must never acquire ownership by default."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from ghostdeck import lifecycle, state, studio


@pytest.fixture
def bridge(monkeypatch):
    vendor = Path(__file__).resolve().parents[1] / "vendor"
    monkeypatch.syspath_prepend(str(vendor))
    spec = importlib.util.spec_from_file_location("bridge_platform_test", vendor / "d200-local-bridge.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_unsupported_host_refuses_writers_before_creating_files(monkeypatch, tmp_path):
    path = tmp_path / "state" / "state.json"
    monkeypatch.setattr(state, "STATE_PATH", path)
    for module in (state, lifecycle):
        monkeypatch.setattr(module, "os", SimpleNamespace(name="nt"))
    with pytest.raises(RuntimeError, match="POSIX locking"):
        state.save({})
    with pytest.raises(RuntimeError, match="POSIX locks"):
        with lifecycle.command("play"):
            pytest.fail("must refuse before command dispatch")
    assert not path.parent.exists()


def test_unsupported_host_never_signals_a_pid_to_probe_it(monkeypatch, bridge):
    import d200_process_control as control

    for module, probe in ((state, state.pid_alive), (state, state.reap),
                          (studio, studio._process_still_exists), (control, control._pid_alive)):
        monkeypatch.setattr(module, "os", SimpleNamespace(name="nt"))
        with pytest.raises(RuntimeError, match="POSIX"):
            probe(42)
    monkeypatch.setattr(bridge, "os", SimpleNamespace(name="nt"))
    assert bridge._pid_alive(42)  # Unknown ownership must not permit reclamation.


def test_unsupported_host_refuses_admission_and_preserves_socket(monkeypatch, tmp_path, bridge):
    import d200_process_control as control

    path = tmp_path / "lockdir" / "admission.lock"
    monkeypatch.setattr(control, "os", SimpleNamespace(name="nt"))
    with pytest.raises(control.DeviceAdmissionError, match="POSIX locks"):
        with control.managed_device_admission(lock_path=path):
            pytest.fail("admission must not be granted")
    assert not path.parent.exists()

    endpoint = tmp_path / "endpoint"
    endpoint.write_bytes(b"foreign")
    monkeypatch.delattr(bridge.socketserver, "UnixStreamServer", raising=False)
    with pytest.raises(RuntimeError, match="Unix-domain sockets"):
        bridge.BridgeServer(endpoint, None)
    assert endpoint.read_bytes() == b"foreign"
