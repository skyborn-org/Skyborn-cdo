#!/usr/bin/env python3
"""Validate built skyborn-cdo wheels for allowlist, size bounds, tag parity, and linkage."""

from __future__ import annotations

import argparse
import fnmatch
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

sys.dont_write_bytecode = True

WHEEL_ENTRY_ALLOWLIST = re.compile(
    r"^("
    r"skyborn_cdo/[^/]+\.py"
    r"|skyborn_cdo/_cdo_platform[^/]*\.(?:so|pyd)"
    r"|skyborn_cdo/bin/cdo(?:\.exe)?"
    r"|skyborn_cdo/bin/[^/]+\.dll"
    r"|skyborn_cdo/lib/[^/]+\.(?:so(?:\.[^/]+)*|dylib)"
    r"|skyborn_cdo/share/(?:proj/proj\.db|udunits/.+|eccodes/.+)"
    r"|skyborn_cdo\.libs/[^/]+"
    r"|skyborn_cdo/\.dylibs/[^/]+"
    r"|skyborn_cdo-[^/]+\.dist-info/.+"
    r"|skyborn_cdo-[^/]+\.data/scripts/[^/]+\.cmd"
    r")$"
)

FORBIDDEN_SUFFIXES = (".pyc", ".pyo", ".c", ".cc", ".cpp", ".h", ".hpp", ".a", ".la", ".o")

LINUX_BASELINE_RE = re.compile(
    r"^(/lib|/lib64|/usr/lib|/usr/lib64)/.*("
    r"ld-linux|ld[.-]|libc\.|libm\.|libpthread|libdl\.|librt\.|"
    r"libstdc\+\+|libgcc_s|libresolv|libz\.|libutil|libnsl|libcrypt|"
    r"libBrokenLocale|libSegFault|libthread_db|libanl|libmvec|libnss|libmcheck"
    r")"
)

LINUX_FORBIDDEN_PREFIXES = ("/opt/", "/usr/local/", "/home/", "/" + "Users/", "/" + "Volumes/")
MACOS_FORBIDDEN_PREFIXES = ("/opt/", "/usr/local/", "/" + "Users/", "/" + "Volumes/", "/private/")
MACOS_ALLOWED_PREFIXES = (
    "/usr/lib/",
    "/System/Library/",
    "@loader_path/",
    "@rpath/",
    "@executable_path/",
)

WINDOWS_SYSTEM_DLLS = frozenset(
    {
        "advapi32.dll",
        "bcrypt.dll",
        "comdlg32.dll",
        "crypt32.dll",
        "dbghelp.dll",
        "dnsapi.dll",
        "gdi32.dll",
        "imm32.dll",
        "iphlpapi.dll",
        "kernel32.dll",
        "msvcrt.dll",
        "netapi32.dll",
        "normaliz.dll",
        "ole32.dll",
        "oleaut32.dll",
        "psapi.dll",
        "rpcrt4.dll",
        "secur32.dll",
        "setupapi.dll",
        "shell32.dll",
        "shlwapi.dll",
        "ucrtbase.dll",
        "user32.dll",
        "userenv.dll",
        "version.dll",
        "winmm.dll",
        "wldap32.dll",
        "ws2_32.dll",
    }
)

PLATFORM_GLOBS = {
    "linux_x86_64": "*manylinux*x86_64*.whl",
    "macosx_arm64": "*macosx_*_arm64*.whl",
    "win_amd64": "*win_amd64.whl",
}


def _default_platform() -> str:
    if sys.platform.startswith("linux"):
        return "linux_x86_64"
    if sys.platform == "darwin":
        return "macosx_arm64"
    if sys.platform == "win32":
        return "win_amd64"
    raise RuntimeError(f"Unsupported platform: {sys.platform}")


def _validate_wheel_archive(
    whl: pathlib.Path,
    plat_key: str,
    min_bytes: int,
    max_bytes: int,
) -> str:
    """Validate filename, size bounds, allowlist, and required files for one wheel."""
    plat_glob = PLATFORM_GLOBS[plat_key]
    if not fnmatch.fnmatch(whl.name, plat_glob):
        raise AssertionError(f"Unexpected wheel platform tag for {plat_key}: {whl.name}")

    size = whl.stat().st_size
    if size < min_bytes:
        raise AssertionError(
            f"Wheel suspiciously small ({size} bytes < {min_bytes}): {whl.name} "
            "(CDO binary or bundled libraries may be missing)"
        )
    if size > max_bytes:
        raise AssertionError(f"Wheel exceeds max size ({size} bytes > {max_bytes}): {whl.name}")

    parts = whl.name.split("-")
    if len(parts) < 5:
        raise AssertionError(f"Malformed wheel filename: {whl.name}")
    py_tag = parts[2]

    is_windows = plat_key == "win_amd64"
    expected_bin = "skyborn_cdo/bin/cdo.exe" if is_windows else "skyborn_cdo/bin/cdo"
    required = {
        "skyborn_cdo/__init__.py",
        expected_bin,
        "skyborn_cdo/share/proj/proj.db",
        "skyborn_cdo/share/udunits/udunits2.xml",
    }

    with zipfile.ZipFile(whl) as zf:
        infos = zf.infolist()
        names = {info.filename for info in infos if not info.is_dir()}
        missing = sorted(required - names)
        if missing:
            raise AssertionError(f"Wheel {whl.name} missing required entries: {missing}")

        for info in infos:
            name = info.filename
            if info.is_dir() or name.endswith("/"):
                continue
            if "__pycache__/" in name or name.endswith(FORBIDDEN_SUFFIXES) or name.endswith(".DS_Store"):
                raise AssertionError(f"Forbidden artifact in {whl.name}: {name}")
            if not WHEEL_ENTRY_ALLOWLIST.match(name):
                raise AssertionError(f"Disallowed wheel entry in {whl.name}: {name}")
            if not is_windows and name == expected_bin:
                mode = info.external_attr >> 16
                if (mode & 0o111) == 0:
                    raise AssertionError(
                        f"Bundled binary {name} in {whl.name} lacks executable bit (mode={oct(mode)})"
                    )

        if is_windows:
            dlls = [n for n in names if n.startswith("skyborn_cdo/bin/") and n.lower().endswith(".dll")]
            if not dlls:
                raise AssertionError(f"Windows wheel {whl.name} has no bundled DLLs in skyborn_cdo/bin/")

    return py_tag


def _chmod_tree_executables(root: pathlib.Path) -> None:
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if path.name == "cdo" or ".so" in path.name or path.suffix == ".dylib":
            path.chmod(0o755)


def _check_linux_linkage(root: pathlib.Path) -> None:
    cdo_bin = root / "skyborn_cdo" / "bin" / "cdo"
    lib_dirs = [
        d for d in (root / "skyborn_cdo" / "lib", root / "skyborn_cdo.libs") if d.is_dir()
    ]
    bundled_sos = [p for d in lib_dirs for p in d.glob("*.so*") if p.is_file()]
    if not bundled_sos:
        raise AssertionError("No bundled shared libraries (.so*) found inside Linux wheel")

    env = os.environ.copy()
    env["LD_LIBRARY_PATH"] = ":".join(str(d) for d in lib_dirs)
    env["PROJ_DATA"] = str(root / "skyborn_cdo" / "share" / "proj")
    env["UDUNITS2_XML_PATH"] = str(root / "skyborn_cdo" / "share" / "udunits" / "udunits2.xml")
    env["HDF5_USE_FILE_LOCKING"] = "FALSE"

    root_resolved = root.resolve()
    targets = [cdo_bin, *bundled_sos]
    for target in targets:
        proc = subprocess.run(
            ["ldd", str(target)],
            check=False,
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
        )
        if proc.returncode != 0:
            raise AssertionError(f"ldd failed for {target}: {proc.stderr.strip()}")
        for line in proc.stdout.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if "not found" in stripped:
                raise AssertionError(f"Unresolved library in {target.name}: {stripped}")
            if "=>" not in stripped:
                continue
            rhs = stripped.split("=>", 1)[1].strip()
            dep_path_str = rhs.split(" (", 1)[0].strip()
            if not dep_path_str.startswith("/"):
                continue
            if dep_path_str.startswith(LINUX_FORBIDDEN_PREFIXES):
                raise AssertionError(
                    f"Non-self-contained dependency in {target.name}: {stripped}"
                )
            dep_resolved = pathlib.Path(dep_path_str).resolve()
            if root_resolved in dep_resolved.parents:
                continue
            if LINUX_BASELINE_RE.match(dep_path_str):
                continue
            raise AssertionError(
                f"Non-baseline system dependency outside wheel in {target.name}: {stripped}"
            )

    ver = subprocess.run(
        [str(cdo_bin), "--version"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    if ver.returncode != 0:
        raise AssertionError(
            f"Bundled cdo --version failed (rc={ver.returncode}): {ver.stderr.strip() or ver.stdout.strip()}"
        )
    print(f"Linux linkage & smoke --version OK ({len(bundled_sos)} bundled .so files checked)")


def _check_macos_linkage(root: pathlib.Path) -> None:
    cdo_bin = root / "skyborn_cdo" / "bin" / "cdo"
    arch_proc = subprocess.run(
        ["lipo", "-archs", str(cdo_bin)],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if arch_proc.returncode != 0 or "arm64" not in arch_proc.stdout.split():
        raise AssertionError(
            f"Expected arm64 architecture for {cdo_bin}, got: {arch_proc.stdout.strip()} {arch_proc.stderr.strip()}"
        )

    lib_dirs = [
        d for d in (root / "skyborn_cdo" / "lib", root / "skyborn_cdo" / ".dylibs") if d.is_dir()
    ]
    bundled_dylibs = [p for d in lib_dirs for p in d.glob("*.dylib") if p.is_file()]
    if not bundled_dylibs:
        raise AssertionError("No bundled .dylib files found inside macOS wheel")

    targets = [cdo_bin, *bundled_dylibs]
    for target in targets:
        proc = subprocess.run(
            ["otool", "-L", str(target)],
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
        if proc.returncode != 0:
            raise AssertionError(f"otool -L failed for {target}: {proc.stderr.strip()}")
        lines = proc.stdout.splitlines()[1:]
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            dep = stripped.split(" (", 1)[0].strip()
            if target.suffix == ".dylib" and pathlib.Path(dep).name == target.name:
                continue
            if dep.startswith(MACOS_FORBIDDEN_PREFIXES):
                raise AssertionError(f"Non-self-contained macOS linkage in {target.name}: {dep}")
            if not dep.startswith(MACOS_ALLOWED_PREFIXES):
                raise AssertionError(f"Unexpected macOS dependency path in {target.name}: {dep}")
            if dep.startswith("@loader_path/"):
                rel = dep.removeprefix("@loader_path/")
                resolved = (target.parent / rel).resolve()
                if not resolved.exists():
                    raise AssertionError(
                        f"Missing @loader_path target {dep} referenced by {target.name}"
                    )

    env = os.environ.copy()
    env["DYLD_LIBRARY_PATH"] = ":".join(str(d) for d in lib_dirs)
    env["PROJ_DATA"] = str(root / "skyborn_cdo" / "share" / "proj")
    env["UDUNITS2_XML_PATH"] = str(root / "skyborn_cdo" / "share" / "udunits" / "udunits2.xml")
    env["HDF5_USE_FILE_LOCKING"] = "FALSE"
    ver = subprocess.run(
        [str(cdo_bin), "--version"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    if ver.returncode != 0:
        raise AssertionError(
            f"Bundled macOS cdo --version failed (rc={ver.returncode}): {ver.stderr.strip() or ver.stdout.strip()}"
        )
    print(f"macOS linkage & smoke --version OK ({len(bundled_dylibs)} bundled .dylib files checked)")


def _check_windows_linkage(root: pathlib.Path) -> None:
    bin_dir = root / "skyborn_cdo" / "bin"
    cdo_exe = bin_dir / "cdo.exe"
    bundled_dlls = {p.name.lower() for p in bin_dir.glob("*.dll")}
    libs_dir = root / "skyborn_cdo.libs"
    if libs_dir.is_dir():
        bundled_dlls.update(p.name.lower() for p in libs_dir.glob("*.dll"))
    if not bundled_dlls:
        raise AssertionError("No bundled DLLs found inside Windows wheel")

    objdump = shutil.which("objdump") or (
        r"C:\msys64\ucrt64\bin\objdump.exe"
        if pathlib.Path(r"C:\msys64\ucrt64\bin\objdump.exe").is_file()
        else None
    )
    if objdump:
        proc = subprocess.run(
            [objdump, "-p", str(cdo_exe)],
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                m = re.search(r"DLL Name:\s+(\S+)", line)
                if not m:
                    continue
                dll = m.group(1).lower()
                if dll in WINDOWS_SYSTEM_DLLS or dll.startswith("api-ms-win-"):
                    continue
                if dll not in bundled_dlls:
                    raise AssertionError(f"cdo.exe imports non-system DLL not bundled in wheel: {dll}")

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir};C:\\Windows\\System32;C:\\Windows"
    env["ECCODES_DEFINITION_PATH"] = str(root / "skyborn_cdo" / "share" / "eccodes" / "definitions")
    env["ECCODES_SAMPLES_PATH"] = str(root / "skyborn_cdo" / "share" / "eccodes" / "samples")
    env["PROJ_DATA"] = str(root / "skyborn_cdo" / "share" / "proj")
    env["UDUNITS2_XML_PATH"] = str(root / "skyborn_cdo" / "share" / "udunits" / "udunits2.xml")
    env["HDF5_USE_FILE_LOCKING"] = "FALSE"
    ver = subprocess.run(
        [str(cdo_exe), "--version"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    if ver.returncode != 0:
        raise AssertionError(
            f"Bundled Windows cdo.exe --version failed with isolated PATH (rc={ver.returncode}): "
            f"{ver.stderr.strip() or ver.stdout.strip()}"
        )
    print(f"Windows isolated PATH & smoke --version OK ({len(bundled_dlls)} bundled DLLs checked)")


def _check_wheel_linkage(whl: pathlib.Path, plat_key: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        with zipfile.ZipFile(whl) as zf:
            zf.extractall(root)
        if plat_key != "win_amd64":
            _chmod_tree_executables(root)
        if plat_key == "linux_x86_64":
            _check_linux_linkage(root)
        elif plat_key == "macosx_arm64":
            _check_macos_linkage(root)
        elif plat_key == "win_amd64":
            _check_windows_linkage(root)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel-dir", type=pathlib.Path, default=pathlib.Path("wheelhouse"))
    parser.add_argument("--platform", choices=sorted(PLATFORM_GLOBS), default=None)
    parser.add_argument("--expected-tags", default="cp312")
    parser.add_argument("--min-size-mb", type=float, default=1.0)
    parser.add_argument("--max-size-mb", type=float, default=150.0)
    parser.add_argument("--check-linkage", action="store_true")
    args = parser.parse_args(argv)

    plat_key = args.platform or _default_platform()
    expected_tags = {t.strip() for t in args.expected_tags.split(",") if t.strip()}
    if not expected_tags:
        raise AssertionError("--expected-tags must specify at least one Python tag")

    whls = sorted(args.wheel_dir.glob("*.whl"))
    if not whls:
        raise AssertionError(f"No wheels found in {args.wheel_dir}")

    min_bytes = int(args.min_size_mb * 1024 * 1024)
    max_bytes = int(args.max_size_mb * 1024 * 1024)

    built_tags: set[str] = set()
    for whl in whls:
        built_tags.add(_validate_wheel_archive(whl, plat_key, min_bytes, max_bytes))

    if built_tags != expected_tags or len(whls) != len(expected_tags):
        raise AssertionError(
            f"{plat_key} wheel matrix parity mismatch: expected {sorted(expected_tags)}, "
            f"got {sorted(built_tags)} ({len(whls)} files)"
        )
    print(f"Wheel allowlist, size, and parity verified ({len(whls)} wheels: {sorted(built_tags)})")

    if args.check_linkage:
        rep = next((w for w in whls if "-cp312-" in w.name), whls[0])
        _check_wheel_linkage(rep, plat_key)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
