"""User-facing play arguments, without a lock, a checkout probe, or a device."""
from contextlib import nullcontext
from unittest.mock import Mock

import pytest


@pytest.mark.parametrize("offset", ["-0.5", "nan", "inf", "-inf", "1e999"])
def test_invalid_seek_is_a_usage_error_before_startup(monkeypatch, capsys, offset):
    from ghostdeck import cli

    monkeypatch.setattr(cli.lifecycle, "command", lambda _: pytest.fail("entered command startup"))
    with pytest.raises(SystemExit) as error:
        cli.main(["play", "clip.mp4", f"--start={offset}"])
    assert error.value.code == 2
    assert "--start" in capsys.readouterr().err


@pytest.mark.parametrize("mute, gain", [([], 0.25), (["--mute"], 0.0)])
def test_play_accepts_fractional_seek_and_honors_mute(monkeypatch, mute, gain):
    from ghostdeck import cli

    monkeypatch.setattr(cli.lifecycle, "command", lambda _: nullcontext())
    monkeypatch.setattr(cli.tree, "root", lambda: None)
    player = Mock()
    monkeypatch.setattr(cli.playmod, "start_play", player)
    # End-of-options lets a local filename start with a dash.
    assert cli.main(["play", "--start", "1.5", "--fit", "pad", "--crop", "none",
                     "--no-loop", "--volume", "0.25", *mute, "--", "-test clip.mp4"]) == 0
    player.assert_called_once_with("-test clip.mp4", fit="pad", start=1.5, loop=False,
                                   crop="none", volume=gain)
