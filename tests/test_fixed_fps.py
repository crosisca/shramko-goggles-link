"""Fork (my-mac): --fixed-fps keeps 100 fps when fewer frames go out (the simulator dips), and keeps the
bitrate step for a picture over the goggles' 1 MiB limit."""
import pytest

import autotune
import eyepiece_pc
from test_redeploy_after_stop import _app
from test_step_policy import run


@pytest.fixture
def fixed(monkeypatch):
    monkeypatch.setattr(autotune, 'LOAD_STEPS', False)


def test_without_it_a_dip_halves_the_rate():
    changes, plan = run(120, lambda t, f: 85 if 10 <= t < 20 else f)
    assert changes[0][1] == 50


def test_a_dip_keeps_100(fixed):
    changes, plan = run(120, lambda t, f: 85 if 10 <= t < 20 else f)
    assert changes == [] and plan.fps == 100


def test_a_long_low_rate_keeps_100(fixed):
    changes, plan = run(300, lambda t, f: 40)
    assert changes == [] and plan.fps == 100


def test_the_1mib_bitrate_step_stays(fixed):
    changes, plan = run(20, lambda t, f: f, idr_at=(4, 7))
    assert changes == [(4, 100, 45.0), (7, 100, 40.5)]


def test_option_is_parsed():
    assert eyepiece_pc.parse_args(['--fixed-fps']).fixed_fps is True
    assert eyepiece_pc.parse_args([]).fixed_fps is False


def test_mac_gui_passes_it(monkeypatch):
    app, started = _app(monkeypatch)
    app._start('desktop')
    assert '--fixed-fps' in started[0]
