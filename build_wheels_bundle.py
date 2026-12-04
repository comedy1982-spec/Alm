"""Build ecualm-wheels-win64.zip: every library ECU-ALM needs, as Windows wheels, for Python 3.9-3.14.

For PCs whose network blocks pypi.org (company networks). Put the zip next to
run_windows.bat; the launcher unpacks it into wheels/ and installs from there
without internet. Run this on any machine that can reach pypi.org:

    python build_wheels_bundle.py
"""
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VERSIONS = ["3.9", "3.10", "3.11", "3.12", "3.13", "3.14"]


def main() -> int:
    out = ROOT / "ecualm-wheels-win64.zip"
    with tempfile.TemporaryDirectory() as td:
        w = Path(td) / "w"
        for v in VERSIONS:
            print(f"Python {v} ...", flush=True)
            subprocess.check_call([sys.executable, "-m", "pip", "download", "-q", "--disable-pip-version-check",
                                   "--only-binary=:all:", "--platform", "win_amd64", "--python-version", v,
                                   "--implementation", "cp", "-d", str(w), "-r", str(ROOT / "requirements.txt")])
        subprocess.check_call([sys.executable, "-m", "pip", "download", "-q", "--disable-pip-version-check",
                               "--only-binary=:all:", "--platform", "win_amd64", "--python-version", "3.9",
                               "-d", str(w), "pip>=24"])
        shutil.copy(ROOT / "requirements.txt", w / "requirements.txt")
        with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
            for f in sorted(w.iterdir()):
                z.write(f, f.name)
    print(f"{out}  ({out.stat().st_size / 1e6:.0f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
