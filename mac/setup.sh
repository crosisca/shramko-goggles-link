#!/bin/bash
# One-time setup for the macOS port of Shramko Goggles Link. Needs Homebrew (https://brew.sh).
set -e
cd "$(dirname "$0")/.."

# System tools
brew list libusb >/dev/null 2>&1 || brew install libusb
command -v ffmpeg >/dev/null || brew install ffmpeg
command -v adb >/dev/null || brew install android-platform-tools

# .venv — runs the streamer (USB + ffmpeg). Any Python 3.10+ is fine; uv is used if present.
if command -v uv >/dev/null || [ -x "$HOME/.local/bin/uv" ]; then
  UV=$(command -v uv || echo "$HOME/.local/bin/uv")
  "$UV" venv --python 3.12 .venv
  "$UV" pip install --python .venv/bin/python pyusb
else
  python3 -m venv .venv
  ./.venv/bin/pip install -q pyusb
fi

# .venv-gui — runs Goggles.app's dialogs. MUST be a Homebrew (framework) Python: uv's
# standalone Python cannot drive the macOS UI. Pick a version with pyobjc wheels (3.10–3.13).
GUI_PY=$(ls /opt/homebrew/bin/python3.1[0-3] 2>/dev/null | sort | tail -1)
[ -z "$GUI_PY" ] && GUI_PY=$(command -v /opt/homebrew/bin/python3 || true)
if [ -n "$GUI_PY" ] && [ -x "$GUI_PY" ]; then
  "$GUI_PY" -m venv .venv-gui
  ./.venv-gui/bin/pip install -q --upgrade pip
  ./.venv-gui/bin/pip install -q pyobjc-framework-Cocoa
  echo "Goggles.app ready."
else
  echo "WARNING: no Homebrew Python found. Run 'brew install python', then re-run this script."
fi

# Native screen capture helper (ScreenCaptureKit + VideoToolbox); Goggles.app uses it when it exists.
bash macos-native/build.sh || echo "WARNING: native capture helper not built; the app uses FFmpeg capture."

echo
echo "ffmpeg: $(ffmpeg -version | head -1)"
ffmpeg -hide_banner -encoders 2>/dev/null | grep -E "videotoolbox|libx264" || true
echo
echo "Done. Open mac/Goggles.app (first launch: right-click > Open), or run the no-goggles"
echo "self-test:  bash mac/selftest_mac.sh"
