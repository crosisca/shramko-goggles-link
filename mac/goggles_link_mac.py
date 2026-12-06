#!/usr/bin/env python3
"""macOS launcher for Shramko Goggles Link (DJI Goggles 3).

Does on a Mac what shramko_goggles_link.py does on Windows, minus all the Windows driver work
(winpnp.py). macOS needs no USB driver: libusb-1.0 talks to the goggles directly, and
goggles_usb.Goggles.open() already has a libusb-1.0 path for macOS/Linux.

Steps:
  1. wait for the goggles on USB (VID 2CA3 PID 0020)
  2. if they are not in service (ADB) mode yet: DUML handshake + enable  (temporary root, gone on reboot)
  3. wait for adb to see them
  4. deploy the receiver onto the goggles (deploy_goggles3.deploy, same as Windows)
  5. stream the screen (eyepiece_pc: AVFoundation capture + VideoToolbox or x264)

    python3 mac/goggles_link_mac.py                # full run
    python3 mac/goggles_link_mac.py --detect       # read-only: is it the goggles, which firmware
    python3 mac/goggles_link_mac.py --source test  # stream a test pattern instead of the screen

Part of Shramko Goggles Link (AGPL-3.0-or-later). Mac port by Dean.
"""
import argparse
import signal
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Exit code of a streaming run that failed before anything of ours reached the goggles (no receiver, no
# SELinux write): Goggles.app then has nothing to clean up and shows no "cleanup did not finish" dialog.
EXIT_UNTOUCHED = 3
_RUN = {'untouched': False}
for p in (ROOT / 'orchestrator', ROOT / 'eyepiece-pc'):
    sys.path.insert(0, str(p))

import goggles_usb  # noqa: E402
import deploy_goggles3 as deploy  # noqa: E402
import tinkerglass_guard  # noqa: E402


def say(msg):
    print(msg, flush=True)


def wait_for_goggles(timeout_s=120):
    """Open the goggles over libusb-1.0, waiting until they appear."""
    t0, told = time.monotonic(), False
    while time.monotonic() - t0 < timeout_s:
        try:
            return goggles_usb.Goggles.open()
        except goggles_usb.NotConnected:
            if not told:
                say('Waiting for the goggles on USB... (switch them on AFTER plugging the cable in)')
                told = True
            time.sleep(1)
        except goggles_usb.UsbBusy:
            say('Another app holds the goggles (DJI Assistant 2?). Quit it and try again.')
            time.sleep(2)
    raise SystemExit('Goggles not found on USB. Check the cable (data, not charge-only) and power them on.')


SILENT_HINT_S = 25      # on USB but silent this long: most likely switched off and only charging
SILENT_MAX_S = 180      # then give up
BUSY_MAX_ROUNDS = 150   # another program holds the goggles: asked every 2 s, about 5 minutes


def reach_service_mode(adb, sleep=time.sleep, clock=time.monotonic):
    """Wait until the goggles answer on USB, then turn on service mode and wait for adb.

    Goggles that were just switched on are on USB several seconds before they answer (and goggles
    that are off but charging show all their interfaces and never answer), so a silent device is
    asked again every 2 s instead of failing at once, like the Windows launcher does. (#62, IIIEBA)
    Called inside main()'s try/finally: a SystemExit here leaves nothing of ours to stop."""
    silent_since, hinted, busy_rounds = None, False, 0

    def busy():
        # the same wait as the Windows launcher: say it, keep asking, end plainly after a few minutes
        nonlocal busy_rounds
        busy_rounds += 1
        if busy_rounds == 1 or busy_rounds % 10 == 0:
            say('Another program is using the goggles over USB. Quit DJI Assistant 2 and any other DJI '
                'program - this continues by itself.')
        if busy_rounds > BUSY_MAX_ROUNDS:
            raise SystemExit('Another program keeps the goggles busy. Quit DJI Assistant 2, or restart the Mac, '
                             'and try again.')
        sleep(2.0)

    while True:
        g = wait_for_goggles()
        if tinkerglass_guard.present(g, log=say):   # read-only; before any adb query or DUML packet (tinkerglass_guard.py)
            raise SystemExit(tinkerglass_guard.GUARD_TEXT)
        if silent_since is None:
            say('Goggles found (%s).' % (g.driver or 'libusb-1.0'))
        if g.adb_mode or adb.online():
            say('Already in service mode.')
            return
        try:
            info = g.detect()
        except goggles_usb.UsbBusy:
            busy()
            continue
        if info.get('handshake_ok'):
            say('Model: %s, firmware: %s' % (info.get('model'), info.get('firmware')))
            say('Enabling temporary service mode (undone by rebooting the goggles)...')
            try:
                enabled = g.enable(log=say)
            except goggles_usb.UsbBusy:
                busy()
                continue
            if not enabled:
                raise SystemExit('The goggles did not switch to service mode.')
            break
        if info.get('refused'):
            raise SystemExit('This is not a DJI Goggles 3 (%s): %s' % (info.get('model'), info.get('why')))
        now = clock()
        if silent_since is None:
            silent_since = now
            say('The goggles are connected but not answering yet (they may still be starting up). Waiting...')
        quiet = now - silent_since
        if quiet >= SILENT_HINT_S and not hinted:
            hinted = True
            say('The goggles are on USB but have been silent for %d seconds. Most likely they are switched '
                'off and only charging: switch them on. If they are on, switch them off and on again.' % quiet)
        if quiet >= SILENT_MAX_S:
            raise SystemExit('The goggles are on USB but never answered. Switch them on (or off and on again) '
                             'and try again.')
        sleep(2.0)
    say('Waiting for adb...')
    for _ in range(60):
        sleep(1)
        if adb.online():
            say('adb sees the goggles.')
            return
    raise SystemExit('adb never saw the goggles. Try: adb devices')


def main():
    p = argparse.ArgumentParser(description='Mirror the Mac screen into DJI Goggles 3.')
    p.add_argument('--detect', action='store_true', help='only identify the goggles, change nothing')
    p.add_argument('--stop-receiver', action='store_true',
                   help='stop the receiver and restore the goggles, then exit')
    p.add_argument('--adb')
    p.add_argument('--redeploy', action='store_true', help='redo the full setup even if the receiver looks ready')
    p.add_argument('--no-stream', action='store_true')
    p.add_argument('--no-restore', action='store_true',
                   help='leave the receiver installed and the watchdog running when the stream ends')
    p.add_argument('--source', choices=('desktop', 'test'), default='desktop')
    args, rest = p.parse_known_args()

    if args.detect:
        g = wait_for_goggles()
        say('Interfaces: %s' % '; '.join(g.iface_summary))
        say('Detect: %s' % g.detect())
        return

    adb = deploy.Adb(deploy.find_adb(args.adb))
    if args.stop_receiver:
        result = deploy.stop_receiver(adb, log=say, warn=say)
        if result != 'finished':
            raise SystemExit('receiver cleanup is incomplete (%s)' % result)
        return

    # The goggles' watchdog acts when the keep-alive stops (defect D, gate 5); a receiver left by an earlier
    # run (already_deployed) has its watchdog too, so this run keeps it alive and stops it on SIGHUP as well.
    import deadman
    adopted = False
    _RUN['untouched'] = True
    try:
        adopted = not args.redeploy and already_deployed(adb)
        deadman.install(adb, active=lambda: adopted or deadman.session_active(deploy.SESSION), log=say)
        if adopted:
            say('Goggles already set up \u2014 starting video...')
            adb.forward(deploy.EP_PORT)      # ensure the port forward is in place (idempotent)
        else:
            reach_service_mode(adb)
            deploy.deploy(adb, log=deadman.marking(say))
        if args.no_stream:
            say('Deployed. Stream with: python3 eyepiece-pc/eyepiece_pc.py --headtrack')
            return
        say('Streaming to the goggles (Ctrl+C to stop)...')
        import eyepiece_pc

        # SIGTERM (the app's Stop) should unwind cleanly like Ctrl+C does
        def _on_sigterm(*_):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, _on_sigterm)
        try:
            deadman.run_stream(eyepiece_pc, ['--source', args.source, '--headtrack', *rest])
        except KeyboardInterrupt:
            pass
    finally:
        # Stop only when something of ours runs, as stop_once does in shramko_goggles_link.py: a run that
        # never reached the goggles has nothing to give back and must not print the power-cycle line.
        ours = adopted or any(deploy.SESSION.get(k) for k in ('receiver_started', 'selinux_wrote', 'unrestorable'))
        _RUN['untouched'] = not ours
        if ours and not args.no_restore and not args.no_stream:
            deploy.stop_receiver(adb, log=say, warn=say)


def already_deployed(adb):
    """True if the receiver bridge is already running on the goggles, so the slow 6-step
    deploy can be skipped and we can jump straight to streaming."""
    try:
        if not adb.online():
            return False
        return deploy.bridge_listening(adb.shell('cat /proc/net/tcp 2>/dev/null'))
    except Exception:  # noqa: BLE001
        return False


def run_main():
    """main(); a failed streaming run that never reached the goggles exits with EXIT_UNTOUCHED."""
    try:
        main()
    except SystemExit as e:
        if e.code in (None, 0) or not _RUN['untouched']:
            raise
        if not isinstance(e.code, int):
            print(e.code, file=sys.stderr)
        raise SystemExit(EXIT_UNTOUCHED) from None


if __name__ == '__main__':
    run_main()
