import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import package_sample_templates as pack


GENERATOR = Path(__file__).resolve().with_name("generate_sample_catalog.mjs")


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

    def tree(self, commit):
        entries = []
        for row in self.git("ls-tree", "-rtz", commit).decode().split("\0")[:-1]:
            metadata, path = row.split("\t", 1)
            mode, kind, sha = metadata.split()
            entries.append({"path": path, "type": kind, "sha": sha, "mode": mode})
        return {"tree": entries, "truncated": False}

    def run_sync(self, stage, commit, *refs):
        # Supply real Git objects at the API boundary; reject file fetches and model calls.
        driver = r"""
            const { generator, args, trees } = JSON.parse(process.argv[1]);
            const { fileURLToPath } = await import('node:url');
            process.argv = [process.execPath, fileURLToPath(generator), ...args];
            globalThis.fetch = async url => {
                const match = /^https:\/\/api\.github\.com\/repos\/microsoft-foundry\/foundry-samples\/git\/trees\/([a-f0-9]{40})\?recursive=1$/.exec(url);
                if (!match || !trees[match[1]]) throw new Error(`Unexpected request: ${url}`);
                return Response.json(trees[match[1]]);
            };
            await import(generator);
        """
        payload = {
            "generator": GENERATOR.as_uri(),
            "args": ["--sync", commit] if stage is None else ["--sync-stage", stage, commit],
            "trees": {ref: self.tree(ref) for ref in refs},
        }
        env = {
            **os.environ,
            "REPO_ROOT": str(self.root),
            "CATALOG_SYNC_STATE": str(self.root / "state.json"),
            "GITHUB_OUTPUT": str(self.root / "outputs.txt"),
            "GITHUB_TOKEN": "",
            "SAMPLES_REPO_URL": pack.SOURCE_REPO + "/",
            "AI_REFINE": "false",
            "IGNORE_EXISTING": "false",
        }
        env.pop("GITHUB_STEP_SUMMARY", None)
        result = subprocess.run(
            ["node", "--input-type=module", "--eval", driver, json.dumps(payload)],
            env=env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_content_only_sync_repackages_same_template_and_ignores_unrelated_changes(self):
        path = "samples/python/hosted-agents/agent-framework/content-refresh"
        readme = f"{path}/README.md"
        self.write(f"{path}/azure.yaml", b"services:\n")
        self.write(readme, b"Original pinned README\n")
        self.git("add", ".")
        baseline = self.commit_tree()
        catalog = json.loads((GENERATOR.parents[2] / "samples" / "hosted-agent" / pack.CATALOG_NAME).read_bytes())
        card = catalog["cards"][0]
        template = next(entry for entry in catalog["templates"] if entry["path"] == card["templatePaths"][0])
        template["path"] = path
        card["templatePaths"] = [path]
        catalog.update(commitSha=baseline, templates=[template], cards=[card])

        output = self.root / "samples" / "hosted-agent" / pack.CATALOG_NAME
        output.parent.mkdir(parents=True)
        pack.package_catalog(catalog, self.root / "original", self.repo)
        original_bytes = (self.root / "original" / pack.CATALOG_NAME).read_bytes()
        output.write_bytes(original_bytes)
        original_template = catalog["templates"][0].copy()

        self.write("README.md", b"Changed repository README outside the template\n")
        self.git("add", ".")
        unrelated = self.commit_tree()
        self.run_sync(None, unrelated, baseline, unrelated)
        self.assertEqual(output.read_bytes(), original_bytes)

        self.write(readme, b"Changed template README\n")
        self.git("add", ".")
        updated = self.commit_tree()
        self.run_sync("scan", updated, baseline, updated)
        self.assertEqual((self.root / "outputs.txt").read_text().splitlines(),
                         ["has_changes=true", "has_membership_changes=false"])
        self.run_sync("write", updated)
        refreshed = pack.read_catalog(output)
        self.assertEqual(refreshed["commitSha"], updated)
        self.assertEqual(refreshed["cards"], catalog["cards"])
        self.assertEqual(refreshed["dimensions"], catalog["dimensions"])
        self.assertEqual(refreshed["templates"][0],
                         {key: value for key, value in original_template.items()
                          if key not in ("downloadUrl", "sha256", "sizeBytes")})
        pack.package_catalog(refreshed, self.root / "refreshed", self.repo)
        new_template = refreshed["templates"][0]
        self.assertNotEqual(new_template["downloadUrl"], original_template["downloadUrl"])
        self.assertNotEqual(new_template["sha256"], original_template["sha256"])
        asset = self.root / "refreshed" / "assets" / new_template["downloadUrl"].rsplit("/", 1)[-1]
        with zipfile.ZipFile(asset) as archive:
            self.assertEqual(archive.read("README.md"), b"Changed template README\n")

        prior = updated
        changes = (
            lambda: self.git("update-index", "--chmod=+x", readme),
            lambda: (self.write("LICENSE", b"Updated root license\n"), self.git("add", "LICENSE")),
            lambda: (self.write(f"{path}/extra.txt", b"New file\n"), self.git("add", f"{path}/extra.txt")),
            lambda: self.git("rm", f"{path}/extra.txt"),
        )
        for change in changes:
            change()
            updated = self.commit_tree()
            self.run_sync(None, updated, prior, updated)
            self.assertEqual(pack.read_catalog(output)["commitSha"], updated)
            prior = updated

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
