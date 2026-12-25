#!/usr/bin/env python3
"""Lightweight repository hygiene, privacy, shell-ending, and version guardrails."""

from __future__ import annotations

import argparse
import ast
import pathlib
import re
import subprocess
import sys

sys.dont_write_bytecode = True

PRIVACY_LITERALS: tuple[str, ...] = (
    "/" + "Users/",
    "/" + "Volumes/",
    "gdou" + "_sugon",
    "qy" + "su",
    "/data" + "4/",
)
PRIVACY_REGEXES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b" + "comp" + r"ute\d+\b"),
    re.compile(r"\b" + "suqia" + r"nye\b(?![0-9]*@)"),
)
SKIP_PREFIXES = ("vendor/", ".git/")
BINARY_SUFFIXES = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".nc", ".grb", ".grib", ".whl", ".gz", ".zip"}
)

TAG_RE = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:[a-zA-Z0-9.-]+)?$")
PEP440_RE = re.compile(r"^\d+\.\d+\.\d+(?:\.\d+)?(?:(?:a|b|rc)\d+|\.post\d+|\.dev\d+)?$")


def _iter_repo_files(root: pathlib.Path) -> list[pathlib.Path]:
    if (root / ".git").exists():
        out = subprocess.check_output(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=root,
        )
        items = [item.decode("utf-8", errors="ignore") for item in out.split(b"\x00") if item]
        return sorted(
            root / rel
            for rel in items
            if not rel.startswith(SKIP_PREFIXES) and (root / rel).is_file()
        )
    return sorted(
        p
        for p in root.rglob("*")
        if p.is_file() and not any(part in {"vendor", ".git"} for part in p.parts)
    )


def scan_privacy_and_line_endings(root: pathlib.Path) -> list[str]:
    errors: list[str] = []
    for path in _iter_repo_files(root):
        rel = path.relative_to(root).as_posix()
        if path.suffix.lower() in BINARY_SUFFIXES:
            continue
        raw = path.read_bytes()
        if b"\x00" in raw:
            continue
        if rel.startswith("scripts/") and rel.endswith(".sh") and b"\r\n" in raw:
            errors.append(f"{rel}: contains CRLF line endings (expected LF)")
        text = raw.decode("utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), 1):
            for pat in PRIVACY_LITERALS:
                if pat in line:
                    errors.append(f"{rel}:{lineno}: contains private literal {pat!r}")
            for regex in PRIVACY_REGEXES:
                m = regex.search(line)
                if m:
                    errors.append(f"{rel}:{lineno}: contains private pattern {m.group(0)!r}")
    return errors


def _extract_init_versions(init_path: pathlib.Path) -> tuple[str, str | None]:
    tree = ast.parse(init_path.read_text(encoding="utf-8"), filename=str(init_path))
    version: str | None = None
    cdo_version: str | None = None
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target = node.targets[0].id
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                if target == "__version__":
                    version = node.value.value
                elif target == "__cdo_version__":
                    cdo_version = node.value.value
    if not version:
        raise AssertionError(f"Missing __version__ string assignment in {init_path}")
    return version, cdo_version


def check_version_consistency(root: pathlib.Path, tag: str = "") -> str:
    pyproj_text = (root / "pyproject.toml").read_text(encoding="utf-8")
    try:
        import tomllib
    except ModuleNotFoundError:
        tomllib = None

    if tomllib is not None:
        data = tomllib.loads(pyproj_text)
        proj = data.get("project", {})
        dynamic = proj.get("dynamic", [])
        if "version" in proj:
            pkg_ver = proj["version"]
            init_ver, cdo_ver = _extract_init_versions(root / "src" / "skyborn_cdo" / "__init__.py")
            if pkg_ver != init_ver:
                raise AssertionError(
                    f"pyproject.toml version {pkg_ver!r} != __init__.__version__ {init_ver!r}"
                )
            version = pkg_ver
        else:
            if "version" not in dynamic:
                raise AssertionError("pyproject.toml must declare version or dynamic = ['version']")
            dyn_attr = data.get("tool", {}).get("setuptools", {}).get("dynamic", {}).get("version", {}).get("attr")
            if dyn_attr != "skyborn_cdo.__version__":
                raise AssertionError(
                    f"Expected dynamic version attr 'skyborn_cdo.__version__', got {dyn_attr!r}"
                )
            version, cdo_ver = _extract_init_versions(root / "src" / "skyborn_cdo" / "__init__.py")
    else:
        if 'attr = "skyborn_cdo.__version__"' not in pyproj_text:
            raise AssertionError("pyproject.toml must map dynamic version to skyborn_cdo.__version__")
        version, cdo_ver = _extract_init_versions(root / "src" / "skyborn_cdo" / "__init__.py")

    if not PEP440_RE.match(version):
        raise AssertionError(f"Invalid package __version__ format: {version!r}")
    if cdo_ver and not (version == cdo_ver or version.startswith(f"{cdo_ver}.")):
        raise AssertionError(
            f"__version__ {version!r} does not match __cdo_version__ prefix {cdo_ver!r}"
        )

    if tag:
        if not TAG_RE.match(tag):
            raise AssertionError(f"Invalid release tag {tag!r} (expected vX.Y.Z or vX.Y.Z.W)")
        expected = tag[1:]
        if version != expected:
            raise AssertionError(f"Package version {version!r} != release tag version {expected!r}")

    return version


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=pathlib.Path, default=pathlib.Path("."))
    parser.add_argument("--verify-tag", default="")
    parser.add_argument("--version-only", action="store_true")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    version = check_version_consistency(root, tag=args.verify_tag.strip())
    if args.version_only:
        print(version)
        return 0

    errors = scan_privacy_and_line_endings(root)
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    print(f"CI_GUARDRAILS_OK version={version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
