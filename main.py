"""Entrypoint for the Sunda Forex Steady predicted.gg entry.

The grader runs this file; its only job is to hand the signed
PREDICTED.json bind receipt to the output directory, unchanged.
The live trading bot itself is python/main.py, driven by cron ticks
outside the grader.
"""

import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
RECEIPT = os.path.join(HERE, "PREDICTED.json")
MAX_RECEIPT_BYTES = 16384


def load_receipt(path):
    with open(path, "rb") as handle:
        raw = handle.read()
    if len(raw) > MAX_RECEIPT_BYTES:
        raise ValueError("PREDICTED.json exceeds the size cap")
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("PREDICTED.json must hold a JSON object")
    return raw


def publish(raw, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=out_dir, prefix=".predicted-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        # mkstemp makes the file 0600; the grader reads outputs as
        # another user, so publish it world-readable.
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, os.path.join(out_dir, "PREDICTED.json"))
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def main():
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output"
    raw = load_receipt(RECEIPT)
    publish(raw, out_dir)
    print("PREDICTED.json published to", out_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
