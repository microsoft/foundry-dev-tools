import hashlib
import json
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import package_sample_templates as pack


class TemplateBundleTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "--quiet")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Template ZIP test")
        self.path = "samples/python/hello"
        self.other_path = "samples/csharp/hello"
        self.write(f"{self.path}/README.md", b"[Link](../../README.md)\n")
        self.write(f"{self.path}/nested/run.sh", b"#!/bin/sh\n")
        self.write(f"{self.path}/.gitattributes", b"README.md export-ignore\n")
        self.write(f"{self.other_path}/README.md", b"Other template\n")
        self.write("README.md", b"Repository README\n")
        self.write("LICENSE", b"Source license notice\n")
        self.git("add", ".")
        self.git("update-index", "--chmod=+x", f"{self.path}/nested/run.sh")
        self.commit = self.commit_tree()

    def git(self, *args, **kwargs):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], **kwargs)

    def write(self, name, contents):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)

    def commit_tree(self):
        self.git("-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Test data")
        return self.git("rev-parse", "HEAD").decode().strip()

    def catalog(self):
        return {
            "repo": pack.SOURCE_REPO + "/",
            "commitSha": self.commit,
            "templates": [
                {"path": self.path, "displayName": "Sample"},
                {"path": self.other_path},
                {"path": self.path, "description": "Another entry for the same directory"},
            ],
            "cards": [{"templatePaths": [self.path, self.other_path]}],
        }

    def test_flat_pinned_archives_and_catalog_metadata(self):
        self.write(f"{self.path}/README.md", b"Unpinned text\n")
        self.git("add", ".")
        self.commit_tree()
        original = self.catalog()
        output = self.root / "bundle"
        tag = pack.package_catalog(self.catalog(), output, self.repo)
        self.assertEqual(tag, pack.package_catalog(self.catalog(), self.root / "second", self.repo))
        catalog = json.loads((output / pack.CATALOG_NAME).read_text(encoding="utf-8"))
        self.assertEqual(catalog["cards"], original["cards"])
        self.assertEqual(catalog["repo"], original["repo"])
        self.assertEqual(catalog["commitSha"], self.commit)
        self.assertEqual(len(list((output / "assets").glob("*.zip"))), 2)
        for entry, prior in zip(catalog["templates"], original["templates"], strict=True):
            filename = entry["downloadUrl"].rsplit("/", 1)[-1]
            self.assertEqual(entry["downloadUrl"], f"{pack.RELEASE_URL}/{tag}/{filename}")
            data = (output / "assets" / filename).read_bytes()
            self.assertEqual(entry["sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual(entry["sizeBytes"], len(data))
            self.assertEqual({key: entry[key] for key in prior}, prior)
        first, other, duplicate = catalog["templates"]
        self.assertEqual(first["downloadUrl"], duplicate["downloadUrl"])
        self.assertNotEqual(first["downloadUrl"], other["downloadUrl"])
        with zipfile.ZipFile(output / "assets" / first["downloadUrl"].rsplit("/", 1)[-1]) as archive:
            self.assertEqual(set(archive.namelist()), {".gitattributes", "README.md", "nested/run.sh"})
            self.assertEqual(archive.comment, b"Source license notice\n")
            self.assertEqual(archive.read("README.md"), b"[Link](../../README.md)\n")
            self.assertEqual(stat.S_IMODE(archive.getinfo("nested/run.sh").external_attr >> 16), 0o755)
            self.assertEqual(stat.S_IMODE(archive.getinfo("README.md").external_attr >> 16), 0o644)

    def test_rejects_symlinks_and_size_limit_violations(self):
        with patch.object(pack, "MAX_EXTRACTED_BYTES", 1):
            with self.assertRaisesRegex(ValueError, "expanded bytes"):
                pack.package_catalog(self.catalog(), self.root / "too-big", self.repo)
        with patch.object(pack, "MAX_ZIP_BYTES", 1):
            with self.assertRaisesRegex(ValueError, "compressed bytes"):
                pack.package_catalog(self.catalog(), self.root / "too-big-compressed", self.repo)

        oid = self.git("hash-object", "-w", "--stdin", input=b"../../README.md").decode().strip()
        self.git("update-index", "--add", "--cacheinfo", f"120000,{oid},{self.path}/link")
        self.commit = self.commit_tree()
        with self.assertRaisesRegex(ValueError, "Unsupported Git mode 120000"):
            pack.package_catalog(self.catalog(), self.root / "symlink", self.repo)
        self.assertFalse((self.root / "symlink" / pack.CATALOG_NAME).exists())

    def test_release_requires_complete_uploaded_assets_matching_catalog(self):
        catalog = self.catalog()
        pack.package_catalog(catalog, self.root / "release", self.repo)
        assets = []
        for entry in catalog["templates"][:2]:
            assets.append({
                "name": entry["downloadUrl"].rsplit("/", 1)[-1],
                "browser_download_url": entry["downloadUrl"],
                "digest": f"sha256:{entry['sha256']}",
                "size": entry["sizeBytes"],
                "state": "uploaded",
            })
        pack.verify_assets(catalog, [[assets[0]], [assets[1]]])
        draft_assets = [[assets[0], {**assets[1], "browser_download_url": "https://github.com/untagged"}]]
        pack.verify_assets(catalog, draft_assets, draft=True)
        with self.assertRaisesRegex(ValueError, r"mismatched=\['hello"):
            pack.verify_assets(catalog, draft_assets)
        with self.assertRaisesRegex(ValueError, r"missing=\['hello"):
            pack.verify_assets(catalog, [[assets[0]]])
        for field, wrong in (("digest", "sha256:bad"), ("size", 1), ("state", "starter")):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, r"mismatched=\['hello"):
                pack.verify_assets(catalog, [[assets[0], {**assets[1], field: wrong}]])


if __name__ == "__main__":
    unittest.main()
