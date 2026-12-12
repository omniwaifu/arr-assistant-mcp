"""Check the local release set against source and write portable SHA-256 checksums."""

import argparse
import hashlib
import json
import tarfile
import tomllib
from collections.abc import Iterable
from email.parser import BytesParser
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "arr_assistant_mcp"


def check_files(archive: Path, names: Iterable[str], expected: set[str]) -> None:
    names = list(names)
    if len(set(names)) != len(names):
        raise ValueError(f"{archive.name} contains duplicate entries.")
    if set(names) != expected:
        raise ValueError(
            f"{archive.name} contains unexpected or missing files {sorted(set(names) ^ expected)}"
        )


def check_source(payload: bytes, name: str) -> None:
    if payload != (ROOT / name).read_bytes():
        raise ValueError(f"Packaged file differs from the source tree at {name}.")


def check_metadata(payload: bytes, version: str) -> None:
    metadata = BytesParser().parsebytes(payload, headersonly=True)
    if metadata["Name"] != "arr-assistant-mcp" or metadata["Version"] != version:
        raise ValueError("Incorrect Python distribution metadata.")


def verify(directory: Path) -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    manifest = json.loads((ROOT / "manifest.json").read_text())
    version = project["project"]["version"]
    if manifest["version"] != version:
        raise ValueError("Manifest version does not match the project.")
    stem = f"{PACKAGE}-{version}"
    wheel = directory / f"{stem}-py3-none-any.whl"
    source = directory / f"{stem}.tar.gz"
    bundle = directory / f"arr-assistant-mcp-v{version}.mcpb"
    runtime = {p.relative_to(ROOT).as_posix() for p in (ROOT / "src" / PACKAGE).glob("*.py")}
    dist_info = f"{stem}.dist-info"
    with ZipFile(wheel) as archive:
        meta = {"METADATA", "WHEEL", "RECORD", "entry_points.txt", "licenses/LICENSE"}
        check_files(
            wheel,
            archive.namelist(),
            {name.removeprefix("src/") for name in runtime} | {f"{dist_info}/{f}" for f in meta},
        )
        for name in runtime:
            check_source(archive.read(name.removeprefix("src/")), name)
        check_source(archive.read(f"{dist_info}/licenses/LICENSE"), "LICENSE")
        check_metadata(archive.read(f"{dist_info}/METADATA"), version)
        if b"arr-assistant-mcp = arr_assistant_mcp.__main__:cli" not in archive.read(
            f"{dist_info}/entry_points.txt"
        ):
            raise ValueError("Missing wheel command entry point.")
    patterns = project["tool"]["hatch"]["build"]["targets"]["sdist"]["include"]
    source_files = {
        p.relative_to(ROOT).as_posix()
        for pattern in patterns
        for p in ROOT.glob(pattern.lstrip("/"))
        if p.is_file()
    } | {".env.example"}
    with tarfile.open(source, "r:gz") as tar:
        check_files(
            source, tar.getnames(), {f"{stem}/{name}" for name in source_files | {"PKG-INFO"}}
        )
        for member in tar:
            if not member.isfile():
                raise ValueError("Source distribution must only contain regular files.")
            name = member.name.removeprefix(f"{stem}/")
            stream = tar.extractfile(member)
            if stream is None:
                raise ValueError(f"Missing file at {name}.")
            with stream:
                if name == "PKG-INFO":
                    check_metadata(stream.read(), version)
                else:
                    check_source(stream.read(), name)
    with ZipFile(bundle) as desktop:
        expected = runtime | {"LICENSE", "manifest.json", "README.md", "uv.lock", "pyproject.toml"}
        check_files(bundle, desktop.namelist(), expected)
        for name in expected:
            check_source(desktop.read(name), name)

    lines = []
    for file in (bundle, wheel, source):
        with file.open("rb") as fp:
            digest = hashlib.file_digest(fp, "sha256").hexdigest()
        lines.append(f"{digest}  {file.name}\n")
    output = bundle.with_suffix(".sha256")
    output.write_text("".join(lines), encoding="ascii", newline="\n")
    print(f"Verified {len(runtime)} runtime modules in all three packages. Wrote {output.name}.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", nargs="?", type=Path, default=ROOT / "dist")
    verify(parser.parse_args().directory)
