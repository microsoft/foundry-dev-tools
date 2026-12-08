"""Build hosted-agent ZIP assets and verify them before catalog publication."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile


SOURCE_REPO = "https://github.com/microsoft-foundry/foundry-samples"
RELEASE_URL = "https://github.com/microsoft/foundry-dev-tools/releases/download"
CATALOG_NAME = "sample-catalog.json"
MAX_ZIP_BYTES = 64 * 1024**2
MAX_EXTRACTED_BYTES = 256 * 1024**2
FILE_MODES = {b"100644": 0o100644, b"100755": 0o100755}


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args])


def template_files(repo, commit, path):
    entries = git(repo, "ls-tree", "-rlz", f"{commit}:{path}").split(b"\0")[:-1]
    if not entries:
        raise ValueError(f"Template directory is empty: {path}")

    total = 0
    files = []
    paths = {}
    for entry in entries:
        metadata, filename = entry.split(b"\t", 1)
        mode, kind, oid, size = metadata.split()
        name = filename.decode("utf-8")
        if kind != b"blob" or mode not in FILE_MODES:
            raise ValueError(f"Unsupported Git mode {mode.decode()} in {path}/{name}")
        parts = name.split("/")
        for index, part in enumerate(parts, 1):
            if (not part or part in (".", "..") or part.casefold() == ".git"
                    or part.endswith((".", " ")) or re.search(r'[\x00-\x1f<>:"\\|?*]', part)
                    or re.fullmatch(r"(?i:CON|PRN|AUX|NUL|(?:COM|LPT)[1-9\u00b9\u00b2\u00b3])", part.split(".")[0])):
                raise ValueError(f"Unsafe ZIP entry in {path}: {name!r}")
            prefix = "/".join(parts[:index])
            item = (prefix, index == len(parts))
            if paths.setdefault(prefix.casefold(), item) != item:
                raise ValueError(f"Conflicting ZIP entry in {path}: {prefix!r}")
        total += int(size)
        if total > MAX_EXTRACTED_BYTES:
            raise ValueError(f"Template exceeds {MAX_EXTRACTED_BYTES} expanded bytes: {path}")
        files.append((name, FILE_MODES[mode], oid, int(size)))
    return files, total


def write_template_zip(repo, commit, path, target, license_notice):
    files, expanded_bytes = template_files(repo, commit, path)
    with (
        subprocess.Popen(["git", "-C", str(repo), "cat-file", "--batch"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE) as objects,
        zipfile.ZipFile(target, "x") as archive,
    ):
        archive.comment = license_notice
        try:
            for name, mode, oid, size in files:
                objects.stdin.write(oid + b"\n")
                objects.stdin.flush()
                if objects.stdout.readline() != b"%s blob %d\n" % (oid, size):
                    raise ValueError(f"Missing Git blob for {path}/{name}")
                data = objects.stdout.read(size)
                if len(data) != size or objects.stdout.read(1) != b"\n":
                    raise ValueError(f"Incomplete Git blob for {path}/{name}")
                info = zipfile.ZipInfo(name)
                info.create_system = 3  # ZIP Unix attributes carry the Git executable bit on all runners.
                info.external_attr = mode << 16
                archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
        finally:
            objects.stdin.close()
    if objects.returncode != 0:
        raise ValueError(f"Git failed reading blobs for {path}")
    size_bytes = target.stat().st_size
    if size_bytes > MAX_ZIP_BYTES:
        raise ValueError(f"Template ZIP exceeds {MAX_ZIP_BYTES} compressed bytes: {path}")
    with target.open("rb") as asset:
        digest = hashlib.file_digest(asset, "sha256").hexdigest()
    print(f"{target.name}: {size_bytes} ZIP bytes, {expanded_bytes} expanded bytes", file=sys.stderr)
    return {"sha256": digest, "sizeBytes": size_bytes}


def read_catalog(catalog_path):
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    if catalog["repo"].rstrip("/") != SOURCE_REPO:
        raise ValueError(f"Unexpected public sample source: {catalog['repo']}")
    if not re.fullmatch(r"[0-9a-f]{40}", catalog["commitSha"]):
        raise ValueError("The sample catalog must pin a full commit SHA")
    if not catalog["templates"]:
        raise ValueError("The sample catalog has no templates to package")
    return catalog


def package_catalog(catalog, output, repo):
    commit = catalog["commitSha"]
    if git(repo, "rev-parse", "--verify", f"{commit}^{{commit}}").strip().decode() != commit:
        raise ValueError(f"Not a pinned commit: {commit}")
    license_notice = git(repo, "cat-file", "blob", f"{commit}:LICENSE")
    if not 0 < len(license_notice) <= zipfile.ZIP_MAX_COMMENT:
        raise ValueError("Source license does not fit in the ZIP comment")

    assets = output / "assets"
    assets.mkdir(parents=True)
    metadata = {}
    for path in sorted({template["path"] for template in catalog["templates"]}):
        if not path.startswith("samples/") or not all(
            part not in (".", "..") and re.fullmatch(r"[a-zA-Z0-9._-]+", part) for part in path.split("/")
        ):
            raise ValueError(f"Invalid template path: {path!r}")
        path_hash = hashlib.sha256(path.encode()).hexdigest()[:16]
        name = f"{path.rsplit('/', 1)[-1].lower()[:90]}-{path_hash}.zip"
        metadata[path] = {"name": name, **write_template_zip(repo, commit, path, assets / name, license_notice)}

    version = hashlib.sha256(json.dumps(metadata, sort_keys=True).encode()).hexdigest()[:16]
    tag = f"hosted-agent-templates-{commit[:12]}-{version}"
    for template in catalog["templates"]:
        asset = metadata[template["path"]]
        template.update(
            downloadUrl=f"{RELEASE_URL}/{tag}/{asset['name']}", sha256=asset["sha256"], sizeBytes=asset["sizeBytes"]
        )
    (output / CATALOG_NAME).write_text(
        json.dumps(catalog, ensure_ascii=False, indent=4) + "\n", encoding="utf-8", newline="\n"
    )
    return tag


def verify_assets(catalog, pages, *, draft=False):
    expected = {}
    for template in catalog["templates"]:
        url = template["downloadUrl"]
        name = url.rsplit("/", 1)[-1]
        expected[name] = (None if draft else url, f"sha256:{template['sha256']}", template["sizeBytes"], "uploaded")
    actual = {
        asset["name"]: (None if draft else asset["browser_download_url"], asset["digest"], asset["size"], asset["state"])
        for page in pages for asset in page
    }
    missing = sorted(expected.keys() - actual.keys())
    extra = sorted(actual.keys() - expected.keys())
    mismatched = sorted(name for name in expected.keys() & actual.keys() if expected[name] != actual[name])
    if missing or extra or mismatched:
        raise ValueError(f"Release assets do not match catalog: missing={missing}, extra={extra}, mismatched={mismatched}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build", help="Build a bundle from a pinned catalog in a new output directory.")
    build.add_argument("catalog", type=Path)
    build.add_argument("output", type=Path)
    verify = commands.add_parser("verify-assets", help="Compare a catalog to paginated GitHub release asset JSON on stdin.")
    verify.add_argument("catalog", type=Path)
    verify.add_argument("--draft", action="store_true", help="GitHub may return temporary URLs for draft assets.")
    args = parser.parse_args()

    catalog = read_catalog(args.catalog)
    if args.command == "verify-assets":
        verify_assets(catalog, json.load(sys.stdin), draft=args.draft)
        return

    with tempfile.TemporaryDirectory(prefix="sample-template-source-") as repo:
        git(repo, "init", "--quiet")
        subprocess.run(
            ["git", "-C", repo, "-c", "credential.helper=", "fetch", "--quiet", "--no-tags", "--depth=1",
             SOURCE_REPO + ".git", catalog["commitSha"]],
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            check=True,
        )
        print(package_catalog(catalog, args.output, repo))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f"Sample template packaging failed: {error}")
