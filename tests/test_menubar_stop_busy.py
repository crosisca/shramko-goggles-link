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
    stops = []
    app._stop_hard = lambda: stops.append(1)
    app.applicationWillTerminate_(None)
    assert done.is_set() and stops == []        # waited, and no second cleanup on top of the first
