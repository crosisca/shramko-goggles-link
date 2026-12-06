"""Fork (my-mac): Goggles.app streams the screen with the native helper when it is built."""
import pytest

from test_redeploy_after_stop import _app


@pytest.mark.parametrize('source, zoom, built, expected', [
    ('desktop', 1.0, True, True),
    ('desktop', 1.5, True, False),          # the helper has no zoom path yet: AVFoundation
    ('test', 1.0, True, False),
    ('desktop', 1.0, False, False),         # not built: AVFoundation, as before
])
def test_mac_gui_uses_native_capture_when_built(monkeypatch, tmp_path, source, zoom, built, expected):
    app, started = _app(monkeypatch)
    helper = tmp_path / 'sgl-capture'
    if built:
        helper.write_text('#!/bin/sh\n')
        helper.chmod(0o755)
    monkeypatch.setitem(type(app)._start.__globals__, 'NATIVE_HELPER', helper)
    app.zoom = zoom
    app._start(source)
    cmd = started[0]
    native = '--capture' in cmd and cmd[cmd.index('--capture') + 1] == 'sck'
    assert native is expected
    assert ('--low-latency' in cmd) is expected     # low-latency rate control goes with the native helper
