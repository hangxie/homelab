"""Fetch the two sherpa-onnx speaker models on a Harbor cache miss."""

import os
import sys
import tarfile
from pathlib import Path
from shutil import copyfileobj, rmtree
from urllib.request import urlopen


def download(url, path):
    with urlopen(url, timeout=30) as response, path.open("wb") as output:
        copyfileobj(response, output)


dest = Path(sys.argv[1])
base = "https://github.com/k2-fsa/sherpa-onnx/releases/download"
seg = "sherpa-onnx-pyannote-segmentation-3-0"
voice = "wespeaker_en_voxceleb_resnet34_LM.onnx"

# The caller holds the model lock across retries.
stage = dest / ".speaker-download"
if stage.exists():
    rmtree(stage)
stage.mkdir()
try:
    archive = stage / "segmentation.tar.bz2"
    download(f"{base}/speaker-segmentation-models/{seg}.tar.bz2", archive)
    with tarfile.open(archive, "r:bz2") as tar:
        (stage / "segmentation.onnx").write_bytes(tar.extractfile(f"{seg}/model.onnx").read())
    download(f"{base}/speaker-recongition-models/{voice}", stage / voice)
    for name in ("segmentation.onnx", voice):
        os.replace(stage / name, dest / name)
finally:
    rmtree(stage)
