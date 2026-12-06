"""Fork (my-mac): a start that never reached the goggles needs no cleanup, so Stop shows no
"Goggles cleanup did not finish" dialog (seen live: the goggles did not answer over ADB, nothing was
changed, and Stop still ran the cleanup, which failed the same way)."""
import pytest

from test_platform_cleanup import _finished, _menubar, _rig


def _exit_code(module):
    with pytest.raises(SystemExit) as e:
        module.run_main()
    return e.value.code


def test_launcher_failing_before_the_goggles_exits_untouched(monkeypatch):
    module, _calls = _rig(monkeypatch, 'mac/goggles_link_mac.py', [])

    def no_adb(_adb):
        raise SystemExit('the goggles did not answer over ADB; nothing was changed')

    monkeypatch.setattr(module, 'reach_service_mode', no_adb)
    assert _exit_code(module) == module.EXIT_UNTOUCHED


def test_launcher_failing_after_the_goggles_keeps_its_error(monkeypatch):
    module, _calls = _rig(monkeypatch, 'mac/goggles_link_mac.py', ['--no-restore'])

    def half_way(*args, **kwargs):
        module.deploy.SESSION['selinux_wrote'] = True
        raise SystemExit('bridge not listening on 42420')

    monkeypatch.setattr(module.deploy, 'deploy', half_way)
    assert _exit_code(module) == 'bridge not listening on 42420'


def test_failed_stop_receiver_keeps_its_error(monkeypatch):
    module, _calls = _rig(monkeypatch, 'mac/goggles_link_mac.py', ['--stop-receiver'])
    monkeypatch.setattr(module.deploy, 'stop_receiver', lambda *a, **k: 'left')
    assert _exit_code(module) == 'receiver cleanup is incomplete (left)'


class Proc:
    def __init__(self, rc):
        self.rc = rc
        self.pid = 4242

    def poll(self):
        return self.rc


def _app(monkeypatch):
    calls = []
    app, alerts = _menubar(monkeypatch, lambda cmd, **kwargs: calls.append(cmd) or _finished(1, 'did not answer'))
    app.zoom = 1.0
    app._ever_started = True
    app._touched = False
    app._redeploy_next = False
    app._worker = None
    return app, alerts, calls


def test_stop_after_an_untouched_run_does_no_cleanup(monkeypatch):
    app, alerts, calls = _app(monkeypatch)
    app.proc = Proc(3)
    app._stop_hard()
    assert calls == [] and alerts == []


@pytest.mark.parametrize('rc', [None, 0, 1, -15])
def test_stop_after_a_run_that_may_have_reached_them_cleans_up(monkeypatch, rc):
    app, alerts, calls = _app(monkeypatch)
    app.proc = Proc(rc)
    if rc is None:
        monkeypatch.setattr(type(app)._kill_sender.__globals__['os'], 'killpg', lambda *a: None)
        monkeypatch.setattr(type(app)._kill_sender.__globals__['os'], 'getpgid', lambda pid: pid)
        app.proc.wait = lambda timeout=None: 0
    app._stop_hard()
    assert any('--stop-receiver' in c for c in calls) and len(alerts) == 1


def test_an_untouched_restart_after_a_real_run_still_cleans_up(monkeypatch):
    app, _alerts, calls = _app(monkeypatch)
    app.proc = Proc(0)                  # streamed, then Zoom / Restart (soft stop)
    app._stop_soft()
    app.proc = Proc(3)                  # the restart failed before the goggles
    app._stop_hard()
    assert any('--stop-receiver' in c for c in calls)


def test_the_next_stop_starts_clean(monkeypatch):
    app, _alerts, calls = _app(monkeypatch)
    app.proc = Proc(0)
    app._stop_hard()
    calls.clear()
    app.proc = Proc(3)
    app._stop_hard()
    assert calls == []
