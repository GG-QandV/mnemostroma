# SPDX-License-Identifier: FSL-1.1-MIT
"""Are the model files the published ones? The hashes are part of the package.

A download that does not match is refused. At start a difference is only reported: a file
from before the hashes were recorded may differ and still work, and a daemon that refuses
to start loses conversations.
"""
import hashlib
import json
from pathlib import Path

_PACKAGE_MANIFEST = Path(__file__).resolve().parent.parent / "models_manifest.json"


def sha256_of(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def recorded_hashes(bundle: dict) -> dict[str, str]:
    """{file: sha256} from the lines "hash  file" of a bundle, as sha256sum writes them."""
    return {name: digest for digest, name in (line.split("  ", 1) for line in bundle.get("sha256", []))}


def differing_files(models_dir: Path, manifest_path: Path = _PACKAGE_MANIFEST) -> list[str]:
    """Installed files whose hash is not the recorded one. Missing files are not reported."""
    bundles = json.loads(manifest_path.read_text(encoding="utf-8")).get("download_bundles", {})
    wrong = []
    for bundle in bundles.values():
        folder = models_dir / Path(bundle["local_dir"]).name
        for name, expected in recorded_hashes(bundle).items():
            if (folder / name).is_file() and sha256_of(folder / name) != expected:
                wrong.append(f"{folder.name}/{name}")
    return wrong
