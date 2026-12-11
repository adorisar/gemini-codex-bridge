"""Build the macOS bridge app with a live native parent process."""

import argparse
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

NATIVE = Path(__file__).resolve().parent
BRIDGE = NATIVE.parent / ".venv/bin/gemini-codex-bridge"
DEFAULT_APP_NAME = "Gemini Codex Bridge"
DEFAULT_EXECUTABLE = "gemini-codex-bridge-app"
DEFAULT_BUNDLE_ID = "io.github.adorisar.gemini-codex-bridge"
DEFAULT_ICON = NATIVE / "icons/gemini-codex-bridge.icns"


@dataclass(frozen=True)
class App:
    name: str
    executable: str
    identifier: str
    command: tuple[str, ...]
    icon: Path

    @property
    def bundle_name(self):
        return self.name + ".app"


def command_path(path):
    # The venv entry point must retain its path, including interpreter symlinks.
    return str(path.expanduser().absolute())


def c_string(value):
    return '"' + "".join(f"\\{byte:03o}" for byte in os.fsencode(value)) + '"'


def build_bundle(app, stage, identity):
    bundle = stage / app.bundle_name
    contents = bundle / "Contents"
    binaries = contents / "MacOS"
    binaries.mkdir(parents=True)
    resources = contents / "Resources"
    resources.mkdir()
    shutil.copyfile(app.icon, resources / "AppIcon.icns")
    info = contents / "Info.plist"
    with info.open("wb") as file:
        plistlib.dump(
            {
                "CFBundleDisplayName": app.name,
                "CFBundleName": app.name,
                "CFBundleExecutable": app.executable,
                "CFBundleIconFile": "AppIcon",
                "CFBundleIdentifier": app.identifier,
                "CFBundleInfoDictionaryVersion": "6.0",
                "CFBundlePackageType": "APPL",
                "CFBundleShortVersionString": "1.0",
                "CFBundleVersion": "1",
                "LSUIElement": True,
                "NSFileProviderDomainUsageDescription": (
                    "Reads registered workspaces and publishes approved files "
                    "to the configured cloud drive."
                ),
            },
            file,
        )
    command_header = (
        "static char *const target_command[] = {\n"
        + "".join(f"    {c_string(arg)},\n" for arg in app.command)
        + "};\n"
    )
    python = c_string(command_path(Path(sys.executable)))
    command_header += f"#define GCB_CONFIG_PYTHON {python}\n"
    shutil.copyfile(NATIVE / "menubar_config.py", resources / "menubar_config.py")
    desktop_flags = [
        "-DGCB_DESKTOP",
        "-fobjc-arc",
        NATIVE / "notify.m",
        NATIVE / "menubar.m",
        NATIVE / "menubar_state.m",
        "-framework",
        "AppKit",
        "-framework",
        "Foundation",
        "-framework",
        "UserNotifications",
        "-lsqlite3",
    ]
    (stage / "command.h").write_text(command_header, encoding="ascii")
    subprocess.run(
        [
            "/usr/bin/xcrun",
            "clang",
            "-std=c11",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-I",
            stage,
            NATIVE / "launcher.c",
            *desktop_flags,
            "-Xlinker",
            "-sectcreate",
            "-Xlinker",
            "__TEXT",
            "-Xlinker",
            "__info_plist",
            "-Xlinker",
            info,
            "-o",
            binaries / app.executable,
        ],
        check=True,
    )
    subprocess.run(
        [
            "/usr/bin/codesign",
            "--force",
            "--sign",
            identity,
            "--timestamp=none",
            bundle,
        ],
        check=True,
    )
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", bundle], check=True)
    return bundle


def bundle_component(value):
    if (
        not value.strip()
        or value in (".", "..")
        or any(character in value for character in "/\\:\x00")
    ):
        raise argparse.ArgumentTypeError("use a single non-empty file name")
    return value


def bundle_identifier(value):
    if not re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", value):
        raise argparse.ArgumentTypeError("use a reverse-DNS bundle identifier")
    return value


def build_app(dest, app, identity):
    if sys.platform != "darwin":
        raise OSError("This build requires macOS and the Xcode Command Line Tools.")
    dest = dest.expanduser().absolute()
    target = dest / app.bundle_name
    if os.path.lexists(target):
        raise FileExistsError(f"{target} already exists. Choose another --dest.")
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".mcp-app-build-", dir=dest) as scratch:
        bundle = build_bundle(app, Path(scratch), identity)
        if os.path.lexists(target):
            raise FileExistsError(f"{target} already exists.")
        bundle.rename(target)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, default=Path.home() / "Applications")
    parser.add_argument(
        "--identity", default="-", help="codesign identity (default: ad hoc)"
    )
    parser.add_argument("--bridge-executable", type=Path, default=BRIDGE)
    parser.add_argument("--app-name", type=bundle_component, default=DEFAULT_APP_NAME)
    parser.add_argument(
        "--executable", type=bundle_component, default=DEFAULT_EXECUTABLE
    )
    parser.add_argument(
        "--bundle-id", type=bundle_identifier, default=DEFAULT_BUNDLE_ID
    )
    parser.add_argument("--icon", type=Path, default=DEFAULT_ICON)
    args = parser.parse_args()
    app = App(
        args.app_name,
        args.executable,
        args.bundle_id,
        (command_path(args.bridge_executable),),
        args.icon.expanduser(),
    )
    try:
        path = build_app(args.dest, app, args.identity)
    except (OSError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"App build failed: {exc}\n")
    print(path)


if __name__ == "__main__":
    main()
