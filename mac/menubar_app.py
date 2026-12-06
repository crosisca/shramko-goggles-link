#!/usr/bin/env python3
"""Goggles — dialog-driven macOS app for Shramko Goggles Link (DJI Goggles 3).

No menu-bar icon (that proved unreliable on this setup). A normal app with a Dock icon:
open it, it checks for the goggles and walks you through a couple of dialogs to start/stop
streaming your Mac screen into the goggles. The real work lives in mac/goggles_link_mac.py.

Run from Goggles.app (double-click), or: .venv-gui/bin/python mac/menubar_app.py
Needs a framework Python (.venv-gui) — see mac/setup.sh.
"""
import os
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

import objc
from AppKit import (NSAlert, NSAlertFirstButtonReturn, NSApplication,
                    NSApplicationActivationPolicyRegular)
from Foundation import NSObject
from PyObjCTools import AppHelper

ROOT = Path(__file__).resolve().parent.parent
PYTHON = str(ROOT / '.venv' / 'bin' / 'python')        # uv venv runs the actual streamer
LAUNCHER = str(ROOT / 'mac' / 'goggles_link_mac.py')
# The native ScreenCaptureKit + VideoToolbox helper (macos-native/build.sh): GPU scaling, no FFmpeg queues.
NATIVE_HELPER = ROOT / 'macos-native' / 'sgl-capture'
EXIT_UNTOUCHED = 3      # goggles_link_mac.EXIT_UNTOUCHED: that run never reached the goggles
PICTURE_LINE = 'PICTURE IN GOGGLES'

# Launcher output -> what the "Connecting..." window says. First match wins; unknown lines keep the last text.
STEPS = (
    ('PICTURE IN GOGGLES', 'Picture is up.'),
    ('Streaming with', 'Waiting for the first picture in Goggles3\u2026'),
    ('Choosing how to grab', 'Starting the screen capture\u2026'),
    ('[6/6]', 'Setting up Goggles3 (6/6): starting the receiver\u2026'),
    ('[5/6]', 'Setting up Goggles3 (5/6): restarting the DJI display with the receiver\u2026'),
    ('[4/6]', 'Setting up Goggles3 (4/6)\u2026'),
    ('[3/6]', 'Setting up Goggles3 (3/6): checking files\u2026'),
    ('[2/6]', 'Setting up Goggles3 (2/6)\u2026'),
    ('[1/6]', 'Setting up Goggles3 (1/6)\u2026'),
    ('already set up', 'Goggles3 is already set up: starting video\u2026'),
    ('Waiting for adb', 'Waiting for Goggles3 to reconnect\u2026'),
    ('Enabling temporary service mode', 'Switching Goggles3 to service mode (this step can take ~20 s)\u2026'),
    ('Already in service mode', 'Goggles3 is already in service mode\u2026'),
    ('Model:', 'Goggles3 answered. Preparing\u2026'),
    ('not answering yet', 'Goggles3 is still starting up: waiting for it to answer\u2026'),
    ('silent for', 'Goggles3 has not answered yet: is it switched on?'),
    ('Goggles found', 'Found Goggles3 on USB: waiting for it to answer\u2026'),
)
FIRST_STEP = 'Looking for Goggles3 on USB\u2026'


def step_for(line):
    """The window text for one launcher output line, or None when the line says nothing new."""
    for key, text in STEPS:
        if key in line:
            return text
    return None
_DELEGATE = None


def _log(*a):
    print('[goggles]', *a, flush=True)


def _pump(seconds):
    """Let the app's event loop run for `seconds` (plain sleep where AppKit is not loaded, as in tests)."""
    try:
        from Foundation import NSDate, NSRunLoop
    except ImportError:
        time.sleep(seconds)
        return
    NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(seconds))


class GogglesDelegate(NSObject):
    def applicationDidFinishLaunching_(self, _note):
        self.proc = None
        self.zoom = 1.0
        self._ever_started = False
        # True once a launcher run since the last hard Stop may have left something on the goggles
        self._touched = False
        # True after a hard Stop: the receiver was taken down, so the next start must not reuse it
        self._redeploy_next = False
        self._worker = None             # the thread of a stop in progress (see _busy)
        self._stopping = False          # a hard Stop is running (its "Stopping..." window is up)
        self._stopping_panel = None
        self._status = {'step': FIRST_STEP, 'picture': False, 'lines': deque(maxlen=40)}
        self._reader = None
        self._cancel = False
        # defer so launch finishes before the first dialog
        self.performSelector_withObject_afterDelay_('run:', None, 0.2)

    # any quit (Cmd-Q, Dock > Quit, our Quit button) cleans up and unfreezes the goggles
    def applicationWillTerminate_(self, _note):
        if self._stopping:
            if self._worker is not None and self._worker.is_alive():
                self._worker.join(timeout=70)   # a Stop is already cleaning up: let it finish
            return
        self._stop_hard()

    # clicking the Dock icon while already running re-runs the flow
    def applicationShouldHandleReopen_hasVisibleWindows_(self, _app, _flag):
        if self._stopping:
            # still stopping: show its window again; the flow continues by itself afterwards
            if self._stopping_panel is not None:
                NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
                self._stopping_panel.makeKeyAndOrderFront_(None)
            return True
        if getattr(self, '_connecting_panel', None) is not None:
            NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            self._connecting_panel.makeKeyAndOrderFront_(None)
            return True
        if not (self.proc and self.proc.poll() is None):
            self.run_(None)
        return True

    # the Cancel button of the "Connecting..." window
    def cancelConnect_(self, _sender):
        self._cancel = True

    def run_(self, _arg):
        self._flow()

    # ---- helpers --------------------------------------------------------
    @objc.python_method
    def _alert(self, title, info, buttons):
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        a = NSAlert.alloc().init()
        a.setMessageText_(title)
        a.setInformativeText_(info)
        for b in buttons:
            a.addButtonWithTitle_(b)
        return a.runModal() - NSAlertFirstButtonReturn      # 0-based button index

    @objc.python_method
    def _busy(self, fn):
        """Run fn() in a worker thread and keep the event loop running until it returns, so a slow stop
        (sender exit, then the checked cleanup on the goggles) does not leave the app "not responding".
        Returns fn's result; re-raises its error."""
        box = {}

        def work():
            try:
                box['result'] = fn()
            except BaseException as e:  # noqa: BLE001 - handed back to the caller
                box['error'] = e

        self._worker = threading.Thread(target=work, name='goggles-stop', daemon=True)
        self._worker.start()
        while self._worker.is_alive():
            _pump(0.05)
        if 'error' in box:
            raise box['error']
        return box.get('result')

    @objc.python_method
    def _goggles_connected(self):
        try:
            out = subprocess.run(['ioreg', '-p', 'IOUSB', '-w0'],
                                 capture_output=True, text=True, timeout=5).stdout.lower()
            return 'goggles' in out or '2ca3' in out
        except Exception:  # noqa: BLE001
            return False

    @objc.python_method
    def _start(self, source):
        if self.proc and self.proc.poll() is None:
            return
        cmd = [PYTHON, LAUNCHER, '--source', source, '--no-restore', '--fixed-fps']
        if self.zoom > 1.0:
            cmd += ['--zoom', str(self.zoom)]
        if source == 'desktop' and self.zoom == 1.0 and os.access(NATIVE_HELPER, os.X_OK):
            cmd += ['--capture', 'sck']     # the helper has no zoom path yet: zoomed runs use AVFoundation
            cmd.append('--low-latency')       # VideoToolbox low-latency rate control: steadier frame sizes
        if self._redeploy_next:
            cmd.append('--redeploy')
            self._redeploy_next = False
        _log('starting', source, 'zoom', self.zoom)
        self._ever_started = True
        # apps launched from Finder get a bare PATH without Homebrew: add it for adb/ffmpeg
        env = dict(os.environ)
        env['PATH'] = '/opt/homebrew/bin:/usr/local/bin:' + env.get('PATH', '/usr/bin:/bin')
        env['PYTHONUNBUFFERED'] = '1'       # each line reaches the "Connecting..." window as it is printed
        self._status = {'step': FIRST_STEP, 'picture': False, 'lines': deque(maxlen=40)}
        self.proc = subprocess.Popen(cmd, cwd=str(ROOT), start_new_session=True, env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out = getattr(self.proc, 'stdout', None)
        self._reader = None
        if out is not None:
            self._reader = threading.Thread(target=self._read_output, args=(out, self._status),
                                            name='goggles-output', daemon=True)
            self._reader.start()

    @objc.python_method
    def _read_output(self, out, status):
        """Worker thread: copy the launcher's output to the log unchanged and note the current step."""
        for raw in iter(out.readline, b''):
            line = raw.decode('utf-8', 'replace')
            sys.stdout.write(line)
            sys.stdout.flush()
            line = line.strip()
            if not line:
                continue
            status['lines'].append(line)
            step = step_for(line)
            if step:
                status['step'] = step
            if PICTURE_LINE in line:
                status['picture'] = True
        out.close()

    @objc.python_method
    def _kill_sender(self):
        p = self.proc
        if p and p.poll() != EXIT_UNTOUCHED:
            self._touched = True        # it runs, or it ended after reaching the goggles
        if p and p.poll() is None:
            try:
                os.killpg(os.getpgid(p.pid), signal.SIGTERM)
                p.wait(timeout=6)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                pass
        self.proc = None

    @objc.python_method
    def _stop_soft(self):
        # for zoom / restart: stop the video but leave the goggles deployed, so the next
        # start reconnects in a second or two instead of redoing the whole setup
        self._busy(self._kill_sender)
        _log('sender stopped (soft)')

    @objc.python_method
    def _stop_hard(self):
        # for Stop / quit: also repaint the goggles' normal view
        self._stopping = True
        self._stopping_panel = self._show_stopping()
        try:
            self._busy(self._kill_sender)
            if self._touched:
                self._restore_goggles()
                self._redeploy_next = True
            elif self._ever_started:
                _log('nothing of ours reached the goggles: no cleanup needed')
            self._touched = False
        finally:
            self._hide_stopping()
            self._stopping = False
        _log('stopped (hard)')

    @objc.python_method
    def _show_stopping(self):
        """A small "Stopping..." window with a spinner while Stop cleans up (the app has no other window,
        so without it the app looks gone). None where AppKit is not loaded (tests)."""
        try:
            from AppKit import (NSBackingStoreBuffered, NSMakeRect, NSPanel, NSProgressIndicator,
                                NSProgressIndicatorStyleSpinning, NSTextField, NSWindowStyleMaskTitled)
        except ImportError:
            return None
        panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, 380, 90), NSWindowStyleMaskTitled, NSBackingStoreBuffered, False)
        panel.setTitle_('Goggles')
        panel.setReleasedWhenClosed_(False)
        spinner = NSProgressIndicator.alloc().initWithFrame_(NSMakeRect(24, 29, 32, 32))
        spinner.setStyle_(NSProgressIndicatorStyleSpinning)
        spinner.startAnimation_(None)
        label = NSTextField.labelWithString_('Stopping\u2026 restoring the goggles\u2019 normal view.')
        label.setFrame_(NSMakeRect(70, 35, 290, 20))
        panel.contentView().addSubview_(spinner)
        panel.contentView().addSubview_(label)
        panel.center()
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        panel.makeKeyAndOrderFront_(None)
        return panel

    @objc.python_method
    def _show_connecting(self, what):
        """The "Connecting..." window: spinner, the current step, seconds so far, Cancel.
        (None, None, None) where AppKit is not loaded (tests)."""
        try:
            from AppKit import (NSBackingStoreBuffered, NSButton, NSMakeRect, NSPanel, NSProgressIndicator,
                                NSProgressIndicatorStyleSpinning, NSTextField, NSWindowStyleMaskTitled)
        except ImportError:
            return None, None, None
        panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, 460, 132), NSWindowStyleMaskTitled, NSBackingStoreBuffered, False)
        panel.setTitle_('GogglesApp')
        panel.setReleasedWhenClosed_(False)
        spinner = NSProgressIndicator.alloc().initWithFrame_(NSMakeRect(24, 72, 32, 32))
        spinner.setStyle_(NSProgressIndicatorStyleSpinning)
        spinner.startAnimation_(None)
        title = NSTextField.labelWithString_('Connecting to Goggles3 to show %s\u2026' % what)
        title.setFrame_(NSMakeRect(70, 92, 370, 20))
        step = NSTextField.wrappingLabelWithString_(FIRST_STEP)
        step.setFrame_(NSMakeRect(70, 50, 370, 36))
        elapsed = NSTextField.labelWithString_('0 s')
        elapsed.setFrame_(NSMakeRect(70, 20, 200, 18))
        cancel = NSButton.buttonWithTitle_target_action_('Cancel', self, 'cancelConnect:')
        cancel.setFrame_(NSMakeRect(350, 12, 90, 30))
        for v in (spinner, title, step, elapsed, cancel):
            panel.contentView().addSubview_(v)
        panel.center()
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        panel.makeKeyAndOrderFront_(None)
        return panel, step, elapsed

    @objc.python_method
    def _await_picture(self, what):
        """After _start: show the "Connecting..." window until the picture is in Goggles3 ('picture'), the
        launcher ends without one ('failed') or Cancel is clicked ('cancel'). Changes nothing in the start."""
        self._cancel = False
        status = self._status
        panel, step_label, elapsed_label = self._show_connecting(what)
        self._connecting_panel = panel
        t0 = time.monotonic()
        shown = None
        try:
            while True:
                if status['picture']:
                    return 'picture'
                if self._cancel:
                    return 'cancel'
                if self.proc is None or self.proc.poll() is not None:
                    if self._reader is not None:
                        self._reader.join(timeout=2)    # the last lines, then the verdict
                    return 'picture' if status['picture'] else 'failed'
                if step_label is not None:
                    if status['step'] != shown:
                        shown = status['step']
                        step_label.setStringValue_(shown)
                    elapsed_label.setStringValue_('%d s' % (time.monotonic() - t0))
                _pump(0.1)
        finally:
            self._connecting_panel = None
            if panel is not None:
                panel.orderOut_(None)

    @objc.python_method
    def _failure_text(self):
        """The launcher's last words before it ended without a picture (its own error message)."""
        noise = ('[goggles]', 'send ', 'Traceback', 'File ', '^', 'objc[')
        lines = [ln[:300] for ln in self._status['lines'] if not ln.startswith(noise)]
        return '\n'.join(lines[-3:]) or 'The stream ended before a picture reached Goggles3.'

    @objc.python_method
    def _launch(self, source, what):
        """_start, then wait for the picture. True when it is up; else stopped, told, and False."""
        self._start(source)
        result = self._await_picture(what)
        if result == 'picture':
            return True
        reason = self._failure_text() if result == 'failed' else None
        self._stop_hard()
        if reason is not None:
            self._alert('Could not start the stream', reason, ['OK'])
        return False

    @objc.python_method
    def _hide_stopping(self):
        panel, self._stopping_panel = getattr(self, '_stopping_panel', None), None
        if panel is not None:
            panel.orderOut_(None)

    @objc.python_method
    def _restore_goggles(self):
        # The launcher runs with --no-restore so Zoom and Restart can reconnect quickly.
        # A hard Stop uses a fresh launcher process for the same checked cleanup as a normal run.
        # The cleanup runs off the main thread; only the dialog stays here (AppKit is main-thread only).
        tail = self._busy(self._cleanup_goggles)
        if tail is not None:
            self._hide_stopping()           # the dialog replaces the "Stopping..." window
            self._alert('Goggles cleanup did not finish',
                        tail or 'Power the goggles off and on.', ['OK'])

    @objc.python_method
    def _cleanup_goggles(self):
        """The checked cleanup (worker thread, no UI). None when it finished, else the tail of its output."""
        cmd = [PYTHON, LAUNCHER, '--stop-receiver']
        try:
            result = subprocess.run(cmd, cwd=str(ROOT), timeout=60, capture_output=True, text=True)
            if result.returncode == 0:
                return None
            output = (result.stdout or '') + (result.stderr or '')
            _log('full goggles cleanup failed:', output)
        except Exception as e:  # noqa: BLE001
            output = str(e)
            _log('full goggles cleanup could not run:', e)

        # Last resort for a disconnected or broken cleanup process.
        adb = '/opt/homebrew/bin/adb'
        if not os.path.exists(adb):
            import shutil
            adb = shutil.which('adb') or adb
        try:
            subprocess.run([adb, 'shell', 'touch /data/local/tmp/fb_stop'],
                           timeout=8, capture_output=True)
        except Exception as e:  # noqa: BLE001
            _log('goggles repaint request could not run:', e)
        # After `ended` or `left` the goggles can stay permissive until power-off: the user sees the
        # tail of the cleanup output (its recovery line) in a dialog, not only in the log.
        return '\n'.join(output.strip().splitlines()[-6:])

    # ---- the flow -------------------------------------------------------
    @objc.python_method
    def _flow(self):
        while True:
            if not self._goggles_connected():
                i = self._alert('No goggles detected',
                                'Plug the DJI Goggles 3 into your Mac with a data cable and power '
                                'them on, then click \u201cCheck again\u201d.',
                                ['Check again', 'Quit'])
                if i == 0:
                    continue
                NSApplication.sharedApplication().terminate_(None)
                return

            i = self._alert('Goggles connected',
                            'Ready to stream. What would you like to send to the goggles?',
                            ['My screen', 'Test pattern', 'Quit'])
            if i == 2:
                NSApplication.sharedApplication().terminate_(None)
                return
            source = 'desktop' if i == 0 else 'test'

            what = 'your screen' if source == 'desktop' else 'the test pattern'
            if not self._launch(source, what):
                continue                        # back to the menu (already stopped and told)
            # this dialog stays up while streaming; the stream runs in its own process
            stopped = False
            while True:
                j = self._alert('Streaming to goggles',
                                'Sending %s to your DJI Goggles 3.\n\nZoom: %s\n\n'
                                'Click Stop when you are done.'
                                % (what, self._zoom_label()),
                                ['Stop', 'Zoom', 'Restart'])
                if j in (1, 2):
                    if j == 1:                  # cycle zoom and restart the stream (fast)
                        self.zoom = {1.0: 1.5, 1.5: 2.0, 2.0: 1.0}[self.zoom]
                    self._stop_soft()           # Zoom / Restart (e.g. after a glitch): fast reconnect
                    if not self._launch(source, what):
                        stopped = True
                        break
                    continue
                break                           # Stop
            if not stopped:
                self._stop_hard()
            # loop back to the connected menu so they can restart or quit

    @objc.python_method
    def _zoom_label(self):
        return {1.0: 'whole screen', 1.5: '1.5x', 2.0: '2x'}[self.zoom]


def main():
    global _DELEGATE
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyRegular)   # normal app, Dock icon
    _DELEGATE = GogglesDelegate.alloc().init()
    app.setDelegate_(_DELEGATE)
    _log('starting run loop')
    AppHelper.runEventLoop()


if __name__ == '__main__':
    main()
