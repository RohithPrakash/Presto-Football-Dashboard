#!/usr/bin/env python3
"""Copy the dashboard onto a Presto and restart it. Works on Linux, macOS,
Windows and the BSDs.

    uv run deploy.py              # finds the board by itself
    uv run deploy.py COM3         # or name the port: /dev/ttyACM0 (Linux),
                                  # /dev/cu.usbmodem101 (macOS), /dev/cuaU0 (BSD)

Without uv: pip install mpremote, then python deploy.py.
"""
import glob
import importlib.util
import os
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.abspath(__file__))
PORT = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("PORT", "auto")


def mp(*args, timeout=60):
    """Run one mpremote command against the board; None if it failed or hung."""
    try:
        result = subprocess.run([sys.executable, "-m", "mpremote", "connect", PORT, *args],
                                capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return None
    return result if result.returncode == 0 else None


def main():
    if importlib.util.find_spec("mpremote") is None:
        sys.exit("mpremote is missing - run `uv sync` (or `pip install mpremote`).")
    if not os.path.isfile(os.path.join(REPO, "secrets.py")):
        sys.exit("No secrets.py - copy secrets.example.py to secrets.py and fill it in.")

    # main.py waits 8s before starting the dashboard, so even a board that is
    # already running can be reached by retrying through a reset.
    print("== reaching the board on %s ==" % PORT)
    for _ in range(90):
        result = mp("exec", "print('ok')", timeout=6)
        if result and "ok" in result.stdout:
            break
        time.sleep(1)
    else:
        sys.exit("Could not reach the board - unplug it, plug it back in, and try again.")

    print("== uploading ==")
    files = sorted(glob.glob(os.path.join(REPO, "device", "*.py")) +
                   glob.glob(os.path.join(REPO, "device", "*.af"))) + [os.path.join(REPO, "secrets.py")]
    for path in files:
        name = os.path.basename(path)
        for _ in range(5):
            if mp("fs", "cp", path, ":" + name):
                print("  " + name)
                break
            time.sleep(1)
        else:
            sys.exit("Failed to upload %s - the board may be half updated; run deploy again." % name)

    print("== restarting ==")
    mp("exec", "import os\ntry:\n    os.remove('/noboot')\nexcept OSError:\n    pass", timeout=30)
    mp("reset", timeout=20)
    print("done - the dashboard starts about 8 seconds from now")


if __name__ == "__main__":
    main()
