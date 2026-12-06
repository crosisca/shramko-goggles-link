"""Fork (my-mac): GogglesApp shows a "Connecting..." window with the current step until the picture is in
Goggles3, and says why when the start ends without one (before: a silent "Streaming" dialog)."""
import io
import threading
from collections import deque

import pytest

from test_platform_cleanup import _finished, _menubar


def _module(app):
    return type(app)._start.__globals__


def _app(monkeypatch):
    app, alerts = _menubar(monkeypatch, lambda cmd, **kwargs: _finished(0))
    g = _module(app)
    monkeypatch.setitem(g, '_pump', lambda s: None)
    app.proc = None
    app.zoom = 1.0
    app._ever_started = True
    app._touched = False
    app._redeploy_next = False
    app._worker = None
    app._stopping = False
    app._stopping_panel = None
    app._cancel = False
    app._reader = None
    app._status = {'step': g['FIRST_STEP'], 'picture': False, 'lines': deque(maxlen=40)}
    return app, alerts


@pytest.mark.parametrize('line, step', [
    ('Goggles found (libusb-1.0).', 'Found Goggles3 on USB'),
    ('Enabling temporary service mode (undone by rebooting the goggles)...', 'service mode'),
    ('[5/6] inject loader into dji_glasses...', '(5/6)'),
    ('Goggles already set up — starting video...', 'already set up'),
    ('Streaming with Apple VideoToolbox (sck), 100 frames per second.', 'first picture'),
    ('send  86.9 fps avg |   2.3 Mbit/s', None),
])
def test_step_for(monkeypatch, line, step):
    app, _alerts = _app(monkeypatch)
    got = _module(app)['step_for'](line)
    assert (got is None) if step is None else (step in got)


def test_reader_copies_lines_and_notes_the_picture(monkeypatch, capsys):
    app, _alerts = _app(monkeypatch)
    out = io.BytesIO(b'Goggles found (libusb-1.0).\n[3/6] push...\n'
                     b'PICTURE IN GOGGLES: 30 frames displayed\nsend 90 fps\n')
    app._read_output(out, app._status)
    assert 'PICTURE IN GOGGLES' in capsys.readouterr().out        # the log is unchanged
    assert app._status['picture'] is True and app._status['step'] == 'Picture is up.'


class Proc:
    def __init__(self, rc=None):
        self.rc = rc
        self.pid = 4242

    def poll(self):
        return self.rc


def test_await_returns_on_the_picture(monkeypatch):
    app, _alerts = _app(monkeypatch)
    app.proc = Proc()
    app._status['picture'] = True
    assert app._await_picture('your screen') == 'picture'


def test_await_returns_failed_when_the_launcher_ends(monkeypatch):
    app, _alerts = _app(monkeypatch)
    app.proc = Proc(3)
    assert app._await_picture('your screen') == 'failed'


def test_await_returns_cancel(monkeypatch):
    app, _alerts = _app(monkeypatch)
    app.proc = Proc()
    monkeypatch.setitem(_module(app), '_pump', lambda s: app.cancelConnect_(None))   # Cancel clicked while waiting
    assert app._await_picture('your screen') == 'cancel'


def test_failed_start_is_stopped_and_explained(monkeypatch):
    app, alerts = _app(monkeypatch)
    stops = []
    app._stop_hard = lambda: stops.append(1)

    def start(source):
        app.proc = Proc(3)
        app._status['lines'].extend(['Goggles found (libusb-1.0).', 'Already in service mode.',
                                     'the goggles did not answer over ADB; nothing was changed'])
    app._start = start
    assert app._launch('desktop', 'your screen') is False
    assert stops == [1] and len(alerts) == 1
    assert 'did not answer over ADB' in alerts[0][1]


def test_cancel_stops_without_a_dialog(monkeypatch):
    app, alerts = _app(monkeypatch)
    stops = []
    app._stop_hard = lambda: stops.append(1)

    def start(source):
        app.proc = Proc()
        app._cancel = True
    app._start = start
    monkeypatch.setattr(type(app), '_await_picture', lambda self, what: 'cancel')
    assert app._launch('desktop', 'your screen') is False
    assert stops == [1] and alerts == []


def test_failure_text_skips_receiver_and_traceback_noise(monkeypatch):
    app, _alerts = _app(monkeypatch)
    app._status['lines'].extend(['Streaming to the goggles (Ctrl+C to stop)...', '[goggles] client connected',
                                 'Traceback (most recent call last):', 'File "x.py", line 1',
                                 'eyepiece_pc.GogglesLost: the goggles stopped answering'])
    text = app._failure_text()
    assert 'GogglesLost' in text and '[goggles]' not in text and 'Traceback' not in text


def test_start_pipes_output_to_a_reader(monkeypatch):
    import subprocess
    app, _alerts = _app(monkeypatch)
    seen = {}

    class P(Proc):
        def __init__(self, cmd, **kwargs):
            super().__init__()
            seen.update(kwargs)
            self.stdout = io.BytesIO(b'Goggles found (libusb-1.0).\n')
    monkeypatch.setattr(subprocess, 'Popen', P)
    app._start('desktop')
    app._reader.join(timeout=2)
    assert seen['stdout'] is subprocess.PIPE and seen['stderr'] is subprocess.STDOUT
    assert seen['env']['PYTHONUNBUFFERED'] == '1'
    assert 'Found Goggles3' in app._status['step']
    assert isinstance(app._reader, threading.Thread)
