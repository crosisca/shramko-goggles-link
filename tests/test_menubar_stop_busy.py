"""Goggles.app: Stop does its slow work off the main thread and keeps the event loop running.

Before, Stop waited for the sender (up to 6 s) and the checked cleanup (up to 60 s) on the main thread,
and macOS marked the app "not responding" until it finished.
"""
import subprocess
import threading
import time

import pytest

from test_platform_cleanup import _finished, _menubar


def _app(monkeypatch, run):
    app, alerts = _menubar(monkeypatch, run)
    app.proc = None
    app.zoom = 1.0
    app._ever_started = True
    app._touched = True         # a run reached the goggles: Stop cleans up
    app._redeploy_next = False
    app._worker = None
    module_globals = type(app)._busy.__globals__
    pumps = []
    monkeypatch.setitem(module_globals, '_pump', lambda s: (pumps.append(threading.current_thread()),
                                                            time.sleep(0.01)))
    return app, alerts, pumps


def test_stop_cleanup_runs_off_the_main_thread_and_pumps_events(monkeypatch):
    where = []

    def run(cmd, **kwargs):
        where.append(threading.current_thread())
        time.sleep(0.2)                         # a slow cleanup
        return _finished(0)

    app, alerts, pumps = _app(monkeypatch, run)
    app._stop_hard()
    assert where and all(t is not threading.main_thread() for t in where)
    assert len(pumps) >= 5 and all(t is threading.main_thread() for t in pumps)
    assert alerts == [] and app._redeploy_next is True


def test_failed_cleanup_dialog_is_shown_on_the_main_thread(monkeypatch):
    def run(cmd, **kwargs):
        if '--stop-receiver' in cmd:
            return _finished(1, 'Power the goggles off and on.\n')
        return _finished(0)

    app, alerts, _pumps = _app(monkeypatch, run)
    shown_on = []
    app._alert = lambda title, info, buttons: (shown_on.append(threading.current_thread()),
                                               alerts.append((title, info, buttons)))
    app._stop_hard()
    assert len(alerts) == 1 and 'Power the goggles off and on.' in alerts[0][1]
    assert shown_on == [threading.main_thread()]


def test_busy_hands_back_errors(monkeypatch):
    app, _alerts, _pumps = _app(monkeypatch, lambda cmd, **kwargs: _finished(0))

    def boom():
        raise subprocess.TimeoutExpired('adb', 8)

    with pytest.raises(subprocess.TimeoutExpired):
        app._busy(boom)


def test_quit_during_a_stop_waits_for_it(monkeypatch):
    app, _alerts, _pumps = _app(monkeypatch, lambda cmd, **kwargs: _finished(0))
    done = threading.Event()
    app._worker = threading.Thread(target=lambda: (time.sleep(0.2), done.set()))
    app._worker.start()
    app._stopping = True                        # a hard Stop is running
    stops = []
    app._stop_hard = lambda: stops.append(1)
    app.applicationWillTerminate_(None)
    assert done.is_set() and stops == []        # waited, and no second cleanup on top of the first


# Fork (my-mac): a "Stopping..." window stays up for the whole hard Stop, so the app does not look gone.
class Panel:
    def __init__(self, log):
        self.log = log

    def makeKeyAndOrderFront_(self, _sender):
        self.log.append('front')

    def orderOut_(self, _sender):
        self.log.append('hidden')


def _with_panel(app, log):
    def show():
        log.append('shown')
        return Panel(log)
    app._show_stopping = show
    app._stopping = False
    app._stopping_panel = None


def test_stopping_window_is_up_for_the_whole_stop(monkeypatch):
    log = []

    def run(cmd, **kwargs):
        log.append('cleanup')
        return _finished(0)

    app, alerts, _pumps = _app(monkeypatch, run)
    _with_panel(app, log)
    app._stop_hard()
    assert log == ['shown', 'cleanup', 'hidden']
    assert app._stopping is False and app._stopping_panel is None


def test_stopping_window_goes_before_the_failed_cleanup_dialog(monkeypatch):
    log = []
    app, _alerts, _pumps = _app(monkeypatch, lambda cmd, **kwargs: _finished(1, 'Power the goggles off and on.\n'))
    _with_panel(app, log)
    app._alert = lambda title, info, buttons: log.append('dialog')
    app._stop_hard()
    assert log[:3] == ['shown', 'hidden', 'dialog'] and log.count('hidden') == 1


def test_dock_click_while_stopping_fronts_the_window(monkeypatch):
    log = []
    app, _alerts, _pumps = _app(monkeypatch, lambda cmd, **kwargs: _finished(0))
    module_globals = type(app)._busy.__globals__
    monkeypatch.setitem(module_globals, 'NSApplication', type('App', (), {
        'sharedApplication': staticmethod(lambda: type('A', (), {'activateIgnoringOtherApps_': lambda s, f: None})())}))
    flows = []
    app.run_ = lambda arg: flows.append(arg)
    app._stopping = True
    app._stopping_panel = Panel(log)
    assert app.applicationShouldHandleReopen_hasVisibleWindows_(None, False) is True
    assert log == ['front'] and flows == []


def test_window_is_hidden_even_if_the_stop_fails(monkeypatch):
    log = []
    app, _alerts, _pumps = _app(monkeypatch, lambda cmd, **kwargs: _finished(0))
    _with_panel(app, log)

    def boom():
        raise RuntimeError('kill failed')

    app._kill_sender = boom
    with pytest.raises(RuntimeError):
        app._stop_hard()
    assert log == ['shown', 'hidden'] and app._stopping is False
