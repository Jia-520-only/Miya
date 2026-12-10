"""Reproduce the attributed MIT KEMAR horizontal HRIR subset (no runtime downloads)."""

import hashlib
import io
import json
from pathlib import Path
from urllib.request import urlopen
from zipfile import ZipFile

import numpy as np
import soundfile as sf

URL = "https://sound.media.mit.edu/resources/KEMAR/diffuse.zip"
ARCHIVE_SHA256 = "a48e73137390626ef1e45d1de6a4d98530c6aa570e71b40f7c4442241ed5fa22"
DIRECTORY = Path(__file__).resolve().parents[1] / "assets/asmr/hrtf/mit_kemar_diffuse"


def main():
    with urlopen(URL, timeout=60) as response:
        # Read the reviewed archive size: some origin connections linger at EOF.
        archive = response.read(226611)
    if hashlib.sha256(archive).hexdigest() != ARCHIVE_SHA256:
        raise ValueError("MIT archive differs from the reviewed version; check source before updating.")
    filters = []
    with ZipFile(io.BytesIO(archive)) as source:
        for angle in range(-90, 91, 5):
            wav = source.read(f"elev0/H0e{abs(angle):03d}a.wav")
            samples, rate = sf.read(io.BytesIO(wav), dtype="float32", always_2d=True)
            if samples.shape != (128, 2) or rate != 44100:
                raise ValueError("Unexpected MIT HRIR format.")
            # MIT positive azimuth points RIGHT; negative azimuth mirrors the ears.
            filters.append(samples[:, ::-1] if angle < 0 else samples)
    DIRECTORY.mkdir(parents=True, exist_ok=True)
    path = DIRECTORY / "hrir.npy"
    np.save(path, np.asarray(filters, dtype="<f4"), allow_pickle=False)
    manifest = {
        "id": "mit-kemar-diffuse-horizontal-v1",
        "authors": ["Bill Gardner", "Keith Martin"],
        "copyright": "Copyright 1994 MIT Media Laboratory",
        "citation": "Bill Gardner and Keith Martin, HRTF Measurements of a KEMAR Dummy-Head Microphone, MIT Media Lab, 1994.",
        "source": "https://sound.media.mit.edu/resources/KEMAR.html",
        "archive_url": URL,
        "archive_sha256": ARCHIVE_SHA256,
        "license": "Free use without restrictions provided the authors are cited in any research or commercial application. See NOTICE.md and the source page.",
        "sample_rate": 44100, "frames": 128, "channels": ["left", "right"],
        "azimuth_degrees": list(range(-90, 91, 5)),
        "azimuth_convention": "negative=left, zero=front, positive=right",
        "elevation_degrees": 0, "measurement_distance_m": 1.4,
        "equalization": "MIT diffuse-field equalized compact / small-pinna data",
        "derivation": "Unmodified horizontal WAV samples at 0..90 degrees; negative directions mirror the L/R channels. No per-direction normalization or delay removal.",
        "data_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }
    (DIRECTORY / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Prepared {len(filters)} directions: {path} ({path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
