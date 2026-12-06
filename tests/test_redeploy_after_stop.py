"""After a hard Stop the next start does the full setup instead of reusing a receiver that is gone.

Seen live on macOS: Stop took the receiver down, My screen a few seconds later found 127.0.0.1:42420 in
/proc/net/tcp (the just-closed connection, TIME_WAIT), skipped the setup and connected to nothing:
"GogglesLost: the goggles stopped answering (connection closed)", the goggles stayed on the DJI screen.
"""
import subprocess
import types

import pytest

import deploy_goggles3 as deploy
from test_platform_cleanup import _finished, _load, _menubar, _rig

HEADER = '  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n'
LISTEN = '   2: 0100007F:A5B4 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 351165 1\n'
CLIENT = '   3: 0100007F:A5B4 0100007F:9C40 01 00000000:00000000 00:00000000 00000000     0        0 351166 1\n'
TIME_WAIT = '   4: 0100007F:A5B4 0100007F:9C40 06 00000000:00000000 03:00000F9C 00000000     0        0 0 3\n'
OTHER_LISTEN = '   5: 0100007F:13AD 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 351167 1\n'


@pytest.mark.parametrize('tcp, expected', [
    (HEADER + LISTEN, True),
    (HEADER + TIME_WAIT + LISTEN + CLIENT, True),
    (HEADER + TIME_WAIT, False),               # the bridge is gone, its last connection is still listed
    (HEADER + CLIENT, False),                  # a connection but no listening socket
    (HEADER + OTHER_LISTEN, False),            # another port
    (HEADER, False),
    ('', False),
    (None, False),                             # no answer from adb
])
def test_bridge_listening_needs_the_listening_socket(tcp, expected):
    assert deploy.bridge_listening(tcp) is expected


@pytest.mark.parametrize('name', ['mac/goggles_link_mac.py', 'linux/goggles_link_linux.py'])
@pytest.mark.parametrize('tcp, expected', [(HEADER + TIME_WAIT, False), (HEADER + LISTEN, True)])
def test_already_deployed_ignores_a_closed_connection(name, tcp, expected):
    module = _load(name)
    adb = types.SimpleNamespace(online=lambda: True, shell=lambda cmd: tcp)
    assert module.already_deployed(adb) is expected


@pytest.mark.parametrize('name', ['mac/goggles_link_mac.py', 'linux/goggles_link_linux.py'])
def test_redeploy_does_the_full_setup_over_a_ready_receiver(monkeypatch, name):
    module, calls = _rig(monkeypatch, name, ['--redeploy'])
    monkeypatch.setattr(module, 'already_deployed', lambda _adb: True)
    module.main()
    assert ('service-mode',) in calls and ('deploy',) in calls


def _app(monkeypatch):
    app, _alerts = _menubar(monkeypatch, lambda cmd, **kwargs: _finished(0))
    app.proc = None
    app.zoom = 1.0
    app._ever_started = False
    app._touched = False
    app._redeploy_next = False
    started = []

    class Proc:
        pid = 4242

        def __init__(self, cmd, **kwargs):
            started.append(cmd)

        def poll(self):
            return 0          # ended, so the next _start is allowed

    monkeypatch.setattr(subprocess, 'Popen', Proc)      # the app's module uses the shared subprocess module
    return app, started


def test_mac_gui_first_start_after_stop_redeploys(monkeypatch):
    app, started = _app(monkeypatch)
    app._start('test')
    app._stop_hard()
    app._start('desktop')
    assert '--redeploy' not in started[0]
    assert '--redeploy' in started[1]


def test_mac_gui_soft_restart_keeps_the_fast_reuse(monkeypatch):
    app, started = _app(monkeypatch)
    app._start('desktop')
    app._stop_soft()
    app._start('desktop')                       # Zoom / Restart
    app._stop_hard()
    app._start('desktop')
    app._stop_soft()
    app._start('desktop')
    assert ['--redeploy' in c for c in started] == [False, False, True, False]
