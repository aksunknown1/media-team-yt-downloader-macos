"""Build a Finder application and portable ZIP using only the standard library."""

from pathlib import Path
import plistlib
import shutil
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
NAME = "Media Team YT Downloader"


def build():
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    # Stage exactly the application files, excluding caches and user data.
    with TemporaryDirectory(dir=dist) as temp:
        app = Path(temp) / f"{NAME}.app"
        contents = app / "Contents"
        resources = contents / "Resources"
        executable = contents / "MacOS" / "Downloader"
        executable.parent.mkdir(parents=True)
        resources.mkdir()
        shutil.copy2(ROOT / "macos" / "launcher", executable)
        executable.chmod(0o755)
        for name in ("main.py", "requirements.txt", "Start.command"):
            shutil.copy2(ROOT / name, resources / name)
        (resources / "Start.command").chmod(0o755)
        for source in (ROOT / "src").rglob("*.py"):
            target = resources / source.relative_to(ROOT)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        shutil.copy2(ROOT / "macos" / "Downloader.icns", resources)
        with (contents / "Info.plist").open("wb") as f:
            plistlib.dump({
                "CFBundleIdentifier": "com.aksunknown1.mediateamytdownloader",
                "CFBundleDisplayName": NAME,
                "CFBundleName": NAME,
                "CFBundleExecutable": executable.name,
                "CFBundleIconFile": "Downloader.icns",
                "CFBundleInfoDictionaryVersion": "6.0",
                "CFBundlePackageType": "APPL",
                "CFBundleShortVersionString": "3.0.0",
                "CFBundleVersion": "1",
                "NSHighResolutionCapable": True,
            }, f)
        archive = Path(temp) / "Media-Team-YT-Downloader-macOS.zip"
        with ZipFile(archive, "w", ZIP_DEFLATED) as package:
            for path in sorted(app.rglob("*")):
                if path.is_file():
                    entry = ZipInfo.from_file(path, path.relative_to(app.parent))
                    mode = 0o755 if path in (executable, resources / "Start.command") else 0o644
                    entry.external_attr = (0o100000 | mode) << 16
                    package.writestr(entry, path.read_bytes(), compress_type=ZIP_DEFLATED)
        result = archive.replace(dist / archive.name)
        print(result)


if __name__ == "__main__":
    build()
