"""Prepare and allowlist the public files used by the on-device photo reader."""

import argparse
import base64
import hashlib
import io
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen

_CORE_FILES = tuple(f"tesseract-core{kind}-lstm.wasm.js" for kind in ("", "-simd", "-relaxedsimd"))
OCR_ASSETS = {
    name: "text/javascript" for name in ("worker.min.js", *_CORE_FILES)
}
OCR_ASSETS["chi_sim.traineddata.gz"] = "application/gzip"
OCR_DEFAULT = Path("tmp/continucare-browser-ocr")
_REGISTRY = "https://registry.npmjs.org"
_PACKAGES = (
    (
        "tesseract.js/-/tesseract.js-7.0.0.tgz",
        "exPBkd+z+wM1BuMkx/Bjv43OeLBxhL5kKWsz/9JY+DXcXdiBjiAch0V49QR3oAJqCaL5qURE0vx9Eo+G5YE7mA==",
        {
            "package/dist/worker.min.js": "worker.min.js",
            "package/LICENSE.md": "tesseract-js-LICENSE.md",
            "package/dist/worker.min.js.LICENSE.txt": "worker.min.js.LICENSE.txt",
        },
    ),
    (
        "tesseract.js-core/-/tesseract.js-core-7.0.0.tgz",
        "WnNH518NzmbSq9zgTPeoF8c+xmilS8rFIl1YKbk/ptuuc7p6cLNELNuPAzcmsYw450ca6bLa8j3t0VAtq435Vw==",
        {**{f"package/{name}": name for name in _CORE_FILES}, "package/LICENSE": "tesseract-core-LICENSE"},
    ),
    (
        "@tesseract.js-data/chi_sim/-/chi_sim-1.0.0.tgz",
        "iuErURkPbECDUazgsLn/r3c+tU2y5o5S/w14d0A/YiagfsjYyZKgTo75RUpsGJ311qtu0dIX4hqnXAAjmqf2CA==",
        {"package/4.0.0_best_int/chi_sim.traineddata.gz": "chi_sim.traineddata.gz",
         "package/package.json": "chi-sim-package.json"},
    ),
)
_MAX_PACKAGE = 32 * 1024 * 1024


def browser_ocr_available(path: Path) -> bool:
    return all((path / name).is_file() for name in OCR_ASSETS)


def prepare_browser_ocr(path: Path) -> None:
    if browser_ocr_available(path):
        return
    if path.exists():
        raise ValueError("请为浏览器识别资源指定一个新目录。")
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="continucare-browser-ocr-", dir=path.parent) as temporary:
        bundle = Path(temporary) / "assets"
        bundle.mkdir()
        for url, integrity, files in _PACKAGES:
            with urlopen(f"{_REGISTRY}/{url}", timeout=20) as response:
                compressed = response.read(_MAX_PACKAGE + 1)
            digest = base64.b64encode(hashlib.sha512(compressed).digest()).decode("ascii")
            if len(compressed) > _MAX_PACKAGE or digest != integrity:
                raise ValueError("浏览器识别资源的完整性核对未通过。")
            with tarfile.open(fileobj=io.BytesIO(compressed), mode="r:gz") as archive:
                for source, name in files.items():
                    member = archive.getmember(source)
                    if not member.isfile():
                        raise ValueError("浏览器识别资源格式有误。")
                    data = archive.extractfile(member)
                    if data is None:
                        raise ValueError("浏览器识别资源缺少文件。")
                    with data:
                        (bundle / name).write_bytes(data.read())
        bundle.rename(path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Prepare local browser OCR assets.")
    parser.add_argument("directory", type=Path, nargs="?", default=OCR_DEFAULT)
    arguments = parser.parse_args()
    try:
        prepare_browser_ocr(arguments.directory)
    except (OSError, ValueError, tarfile.TarError, KeyError) as problem:
        parser.error(str(problem))
    print(arguments.directory.resolve())
