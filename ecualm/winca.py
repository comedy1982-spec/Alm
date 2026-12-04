"""CA bundle for pip on networks that inspect HTTPS (company proxies).

Such networks re-sign every HTTPS connection with the company's own root certificate.
Windows trusts it (IT installs it in the certificate store), pip does not: pip only knows
its built-in certifi bundle, so it stops with CERTIFICATE_VERIFY_FAILED.

This writes pip's own bundle plus the certificates Windows trusts into one PEM file, so
pip keeps verifying certificates and simply trusts what this PC trusts. Standard library
only - it runs before any package is installed:

    python -I winca.py <out.pem>          exit 0: written, 2: not Windows / nothing found
"""
from __future__ import annotations

import ssl
import sys
from pathlib import Path

STORES = ("ROOT", "CA")          # trusted roots and intermediate authorities


def pip_bundle() -> str:
    for mod in ("pip._vendor.certifi", "certifi"):
        try:
            certifi = __import__(mod, fromlist=["where"])
            return Path(certifi.where()).read_text(encoding="ascii", errors="ignore")
        except Exception:
            continue
    return ""        # the Windows root store holds the public authorities too


def windows_certs(enum=None) -> list[str]:
    """PEM text of every certificate in the Windows stores that is trusted for server authentication."""
    enum = enum or getattr(ssl, "enum_certificates", None)
    if enum is None:
        return []
    out, seen = [], set()
    for store in STORES:
        try:
            entries = enum(store)
        except (OSError, PermissionError):
            continue
        for der, encoding, trust in entries:
            if encoding != "x509_asn" or der in seen:
                continue
            # trust is True (all purposes) or a set of usage OIDs; 1.3.6.1.5.5.7.3.1 = server authentication
            if trust is not True and "1.3.6.1.5.5.7.3.1" not in trust:
                continue
            seen.add(der)
            out.append(ssl.DER_cert_to_PEM_cert(der))
    return out


def build(out: Path, enum=None) -> int:
    extra = windows_certs(enum)
    if not extra:
        return 0
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(pip_bundle().rstrip() + "\n\n# --- certificates trusted by Windows on this PC ---\n" + "".join(extra), encoding="ascii")
    return len(extra)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(1)
    n = build(Path(sys.argv[1]))
    print(f"{n} Windows certificates added" if n else "no Windows certificate store on this system")
    sys.exit(0 if n else 2)
