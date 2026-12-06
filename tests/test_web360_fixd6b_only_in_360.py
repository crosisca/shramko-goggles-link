"""Fix D6b (lead 21): deadman.STOPPING and every gate that reads it take effect ONLY in a --web360 session (dead-man
has before-exit steps only there). Without --web360 the dead-man path is the released 1.4.0 one in what the
goggles receive and when: stream bytes and keep-alives go on during the stop request, a deploy is not held, the
exit comes right after the request.

The 1.4.0 dead-man is imported from git (`git show v1.4.0:orchestrator/deadman.py`), as tests/test_t3a_fix_b2.py
does for the sender. No goggles, no adb, no window."""
import ast
import os
import re
import sys
import threading
import time
import types

import pytest
from released_source import released_source

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(ROOT, 'orchestrator'), os.path.join(ROOT, 'eyepiece-pc')):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import deadman  # noqa: E402
import deploy_goggles3  # noqa: E402
import eyepiece_pc as ep_pc  # noqa: E402


class Parked(BaseException):
    """A gate parked the thread (the park's own os._exit, patched)."""


@pytest.fixture(scope='module')
def dm140():
    text = released_source('v1.4.0', 'orchestrator/deadman.py')
    mod = types.ModuleType('deadman140_released')
    mod.__file__ = os.path.join(ROOT, 'orchestrator', 'deadman140_released.py')
    exec(compile(text, mod.__file__, 'exec'), mod.__dict__)
    return mod


@pytest.fixture
def parks_raise(monkeypatch):
    """A park ends quickly by raising in its own thread instead of ending pytest."""
    def exit_(code):
        raise Parked(code)
    monkeypatch.setattr(ep_pc, 'DEADMAN_PARK_S', 0.05)
    monkeypatch.setattr(deadman, 'PARK_S', 0.05)
    monkeypatch.setattr(os, '_exit', exit_)


def _dead_man_during_stream(dm_mod, write):
    """A stream thread writes to the goggles and ticks the keep-alive every 20 ms; a window close fires dead-man,
    whose stop request takes 0.4 s. Returns [(time, what)]."""
    rows, lock = [], threading.Lock()

    def rec(x):
        with lock:
            rows.append((time.monotonic(), x))
    done = threading.Event()
    ka = dm_mod.KeepAlive(lambda: rec('keep-alive'), active=lambda: True)
    ka.progress()

    class Sock:
        def sendall(self, data):
            rec('byte')

    def stream():
        try:
            while not done.is_set():
                write(Sock(), b'v')
                ka.tick()
                time.sleep(0.02)
        except Parked:
            rec('parked')

    def send(timeout):
        rec('stop request start')
        time.sleep(0.4)
        rec('stop request end')

    def exit_(code):
        rec('exit %d' % code)
        done.set()
    dm = dm_mod.Deadman(send=send, active=lambda: True, log=lambda s: rec('say ' + re.sub(r'[\d.]+ s', 'N s', s)),
                        exit=exit_)
    th = threading.Thread(target=stream, daemon=True)
    th.start()
    time.sleep(0.1)
    dm.request('the window was closed')
    th.join(2.0)
    return rows


def _between(rows, what, a, b):
    ta = next(t for t, x in rows if x == a)
    tb = next(t for t, x in rows if x.startswith(b))
    return sum(1 for t, x in rows if x == what and ta <= t <= tb)


def test_without_web360_stream_and_keep_alive_go_on_during_the_request_as_in_1_4_0(dm140, parks_raise):
    old = _dead_man_during_stream(dm140, lambda sock, data: sock.sendall(data))      # 1.4.0's sock.sendall
    new = _dead_man_during_stream(deadman, ep_pc.goggles_send)
    for name, rows in (('1.4.0', old), ('now', new)):
        assert 'parked' not in [x for _, x in rows], '%s: the stream thread was parked' % name
    b_old = _between(old, 'byte', 'stop request start', 'exit')
    b_new = _between(new, 'byte', 'stop request start', 'exit')
    k_old = _between(old, 'keep-alive', 'stop request start', 'exit')
    k_new = _between(new, 'keep-alive', 'stop request start', 'exit')
    assert b_old >= 5 and k_old >= 5, ('1.4.0 reference', b_old, k_old)
    assert b_new >= 5, 'no stream byte during the stop request (%d; 1.4.0 sent %d)' % (b_new, b_old)
    assert k_new >= 5, 'no keep-alive during the stop request (%d; 1.4.0 touched %d)' % (k_new, k_old)
    assert abs(b_new - b_old) <= 6 and abs(k_new - k_old) <= 6, (b_old, b_new, k_old, k_new)
    said = [[x for _, x in rows if x.startswith(('say ', 'exit ', 'stop request'))] for rows in (old, new)]
    assert said[0] == said[1], said                  # same lines, same order, same exit code
    for rows in (old, new):                          # the exit right after the request, as 1.4.0
        t_end = next(t for t, x in rows if x == 'stop request end')
        t_exit = next(t for t, x in rows if x.startswith('exit '))
        assert t_exit - t_end < 0.2, t_exit - t_end
    assert not deadman.STOPPING.is_set(), 'STOPPING was set in a run without --web360 (no before-exit step)'


def test_without_web360_a_deploy_after_dead_man_fired_is_not_held(monkeypatch, parks_raise):
    dm = deadman.Deadman(send=lambda t: None, active=lambda: True, log=lambda s: None, exit=lambda c: None)
    dm.request('the window was closed')              # no before-exit step: a run without --web360

    class Reached(Exception):
        pass

    def verify_dist(*a, **k):
        raise Reached()
    monkeypatch.setattr(deploy_goggles3, 'verify_dist', verify_dist)
    t0 = time.monotonic()
    with pytest.raises(Reached):                     # be3ec73: Parked (the gate held the deploy)
        deploy_goggles3.deploy('adb')
    assert time.monotonic() - t0 < 0.05
    assert not deadman.STOPPING.is_set()


def test_a_step_registered_during_the_request_runs_only_after_stopping_is_set():
    """Guard for the second set in request(): a 360 session that registers its step during the request's join."""
    seen = []
    dm = deadman.Deadman(send=lambda t: dm.add_before_exit(lambda: seen.append(deadman.STOPPING.is_set())),
                         active=lambda: True, log=lambda s: None, exit=lambda c: None)
    dm.request('Ctrl+Break')
    assert seen == [True], seen


# ---- (c) the deploy gate in a --web360 session: only before the first step, never inside the deploy -----------

class _Time:
    """deploy_goggles3's time without waits (its sleeps are the goggles' start-up waits)."""
    def __getattr__(self, name):
        return getattr(time, name)

    @staticmethod
    def sleep(s):
        pass


def _fake_deploy(monkeypatch, fire_at=None, dm=None):
    """Run deploy() with every device step recorded. fire_at: the step at whose start dead-man fires (a --web360
    session: a before-exit step is registered). Returns the recorded steps."""
    rec = []

    def step(name, ret=None):
        def f(*a, **k):
            if name == fire_at:
                dm.request('the window was closed')   # fake exit: the deploy thread goes on, as up to os._exit
                rec.append('<dead-man fired>')
            rec.append(name)
            return ret
        return f
    sums = {n: 'x' for n in list(deploy_goggles3.VENDOR_PAYLOAD) + ['natartos_watchdog.sh']}
    for name, ret in (('verify_dist', sums), ('model_gate', None), ('payload_kb', 1), ('vendor_gate', None),
                      ('take_guard', None), ('permissive_guarded', True), ('watchdog_cgroup', None),
                      ('ui_state', {'loop': False, 'ours': False}), ('push_verified', None),
                      ('vendor_readonly', None), ('stop_receiver', None)):
        monkeypatch.setattr(deploy_goggles3, name, step(name, ret))
    monkeypatch.setattr(deploy_goggles3, 'time', _Time())

    class Adb:
        def shell(self, cmd):
            word = ('remount,rw' if 'remount,rw' in cmd else 'mkdir' if 'mkdir' in cmd else
                    'inject' if 'inject.sh' in cmd else 'bridge' if 'eyepiece.log' in cmd else cmd.split()[0])
            step('adb ' + word)()
            return 'loader=1\n   0: 0100007F:A5B4 00000000:0000 0A'   # a listening bridge, as /proc/net/tcp writes it

        def forward(self, port):
            step('adb forward')()
    try:
        deploy_goggles3.deploy(Adb(), log=lambda *a, **k: None)
    except Parked:
        rec.append('<parked>')
    return rec


def test_the_deploy_gate_is_the_first_statement_of_deploy_and_the_only_one():
    """Where the gate sits: before verify_dist, model_gate (read-only) and every step that changes the goggles
    (take_guard: the watchdog; permissive_guarded: SELinux; remount; push); nowhere else in the module."""
    tree = ast.parse(open(deploy_goggles3.__file__, encoding='utf-8').read())
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'deploy')
    gate = [i for i, st in enumerate(fn.body) if 'park_if_stopping' in ast.dump(st) or 'park' in
            [getattr(t, 'id', None) for t in ast.walk(st) if isinstance(t, ast.Name)]]
    first_call = next(i for i, st in enumerate(fn.body) if 'verify_dist' in ast.dump(st))
    assert gate and max(gate) < first_call, (gate, first_call)
    uses = [n.lineno for n in ast.walk(tree) if isinstance(n, (ast.Name, ast.Attribute, ast.Constant))
            and ('STOPPING' in str(getattr(n, 'id', getattr(n, 'attr', getattr(n, 'value', ''))))
                 or 'park_if_stopping' in str(getattr(n, 'id', getattr(n, 'attr', getattr(n, 'value', '')))))]
    body_lines = range(fn.body[0].lineno, fn.body[first_call].lineno)
    assert uses and all(ln in body_lines for ln in uses), ('a gate outside the head of deploy()', uses)


def test_in_a_web360_session_a_deploy_reaching_the_gate_after_dead_man_does_nothing(monkeypatch, parks_raise):
    dm = deadman.Deadman(send=lambda t: None, active=lambda: True, log=lambda s: None, exit=lambda c: None)
    dm.add_before_exit(lambda: None)                 # a --web360 session (display hold / browser)
    dm.request('the window was closed')
    rec = _fake_deploy(monkeypatch)
    assert rec == ['<parked>'], 'a deploy step ran after dead-man fired: %r' % (rec,)


@pytest.mark.parametrize('fire_at', ['take_guard', 'permissive_guarded', 'adb remount,rw', 'adb mkdir',
                                     'push_verified', 'adb inject'])
def test_in_a_web360_session_dead_man_never_interrupts_a_deploy_already_started(monkeypatch, parks_raise, fire_at):
    """Dead-man fires while a deploy runs (its os._exit ends the process later; here exit is a fake): every step
    that opened something on the goggles (watchdog, SELinux, /vendor rw) reaches the step that closes it exactly as
    without the event: the gate never cuts between remount,rw and vendor_readonly, or SELinux and the stop."""
    base = _fake_deploy(monkeypatch)
    assert '<parked>' not in base and 'vendor_readonly' in base, base
    dm = deadman.Deadman(send=lambda t: None, active=lambda: True, log=lambda s: None, exit=lambda c: None)
    dm.add_before_exit(lambda: None)
    rec = _fake_deploy(monkeypatch, fire_at=fire_at, dm=dm)
    assert deadman.STOPPING.is_set()
    assert [x for x in rec if x != '<dead-man fired>'] == base, \
        'the deploy was cut after dead-man fired at %s: %r' % (fire_at, rec)
