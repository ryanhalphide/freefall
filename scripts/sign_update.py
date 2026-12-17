"""Sign a Freefall release so built-in updates accept it.

Builds freefall-update.json for the given installers, signs it with the
Ed25519 key kept in 1Password (never written to disk or printed), checks the
result against the public key shipped in src/freefall/update_keys.json, and
writes both files to --out. With --upload it attaches them to the GitHub
release vX.Y.Z on the feed repo (freefall.update.FEED_REPO).

    .venv/bin/python scripts/sign_update.py --version 0.2.1 \
        --asset macos-arm64=dist/Freefall-macOS.dmg --out dist [--upload]

The release must already exist (gh release create vX.Y.Z ...) and carry the
installers under the same names. Key: FREEFALL_SIGNING_KEY_REF, default
op://AIBR-Dev/xxy2owkryy5f76yxzrjgvlwf5y/credential.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

from freefall import update as u

KEY_REF = os.environ.get(
    "FREEFALL_SIGNING_KEY_REF", "op://AIBR-Dev/xxy2owkryy5f76yxzrjgvlwf5y/credential"
)


def build_manifest(version: str, assets: dict[str, Path], team_id: str | None) -> bytes:
    out = {}
    for plat, path in assets.items():
        if plat not in u.ASSET_KEYS:
            sys.exit(f"unknown platform {plat!r}; one of {sorted(u.ASSET_KEYS)}")
        data = path.read_bytes()
        a = {"name": path.name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        if plat == "macos-arm64":
            a["team_id"] = team_id
        if plat == "windows-x64":
            a["publisher"] = None
        out[plat] = a
    m = {
        "schema": 1,
        "version": version,
        "tag": f"v{version}",
        "published": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "notes_url": f"https://github.com/{u.FEED_REPO}/releases/tag/v{version}",
        "assets": out,
    }
    raw = (json.dumps(m, indent=2) + "\n").encode()
    u.parse_manifest(raw)  # same rules the app applies
    return raw


def sign(raw: bytes) -> bytes:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    r = subprocess.run(["op", "read", KEY_REF], capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit("could not read the signing key from 1Password: " + r.stderr.strip()[:200])
    key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(r.stdout.strip()))
    return base64.b64encode(key.sign(raw)) + b"\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", required=True)
    p.add_argument("--asset", action="append", required=True, metavar="PLATFORM=PATH")
    p.add_argument("--team-id", default=None)
    p.add_argument("--out", type=Path, default=Path("dist"))
    p.add_argument("--upload", action="store_true")
    a = p.parse_args(argv)
    assets = {}
    for spec in a.asset:
        plat, _, path = spec.partition("=")
        assets[plat] = Path(path)
    raw = build_manifest(a.version, assets, a.team_id)
    sig = sign(raw)
    u.verify_signature(raw, sig, u.load_keys())  # refuses unless the shipped key accepts it
    a.out.mkdir(parents=True, exist_ok=True)
    mpath, spath = a.out / u.MANIFEST_NAME, a.out / u.SIGNATURE_NAME
    mpath.write_bytes(raw)
    spath.write_bytes(sig)
    print(f"signed {u.MANIFEST_NAME} for v{a.version} ({', '.join(assets)}), verified against update_keys.json")
    if a.upload:
        subprocess.run(
            ["gh", "release", "upload", f"v{a.version}", str(mpath), str(spath), "--clobber", "-R", u.FEED_REPO],
            check=True,
        )
        print(f"uploaded to https://github.com/{u.FEED_REPO}/releases/tag/v{a.version}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
