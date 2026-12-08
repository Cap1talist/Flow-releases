import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sync_releases as sync


class ReleaseSyncTests(unittest.TestCase):
    def test_windows_ignores_baseline_and_only_uses_exact_published_assets(self):
        def release(version, *, draft=False):
            name = f"Flow-{version}-windows-x64-setup.exe"
            return {
                "draft": draft, "prerelease": False, "tag_name": f"v{version}", "published_at": "2026-12-09",
                "html_url": f"{sync.GITHUB}/{sync.WINDOWS}/releases/tag/v{version}",
                "assets": [{
                    "name": name, "browser_download_url": f"{sync.GITHUB}/{sync.WINDOWS}/releases/download/v{version}/{name}",
                    "state": "uploaded", "digest": "sha256:" + "ab" * 32, "size": 20,
                }],
            }
        older, new, draft = release("1.1.5"), release("1.1.10"), release("1.1.11", draft=True)
        with patch.object(sync, "read_json", return_value=[older, new, draft]):
            records = list(sync.windows_releases({"releases": []}))
        self.assertEqual(["windows-v1.1.10"], [record.tag for record in records])
        self.assertEqual("Flow-1.1.10-windows-x64-setup.exe", records[0].assets[0].name)
        new["assets"][0]["browser_download_url"] = "https://example.test/installer"
        with patch.object(sync, "read_json", return_value=[new]):
            with self.assertRaises(ValueError):
                list(sync.windows_releases({"releases": []}))

    def test_android_preserves_both_immutable_versions_and_uses_pinned_files(self):
        def response(url):
            if "matching-refs" in url:
                return [
                    {"ref": f"refs/tags/apk/{code}/v0.2.{code}", "object": {"type": "commit", "sha": digest * 40}}
                    for code, digest in [(110, "a"), (112, "c"), (111, "b")]
                ]
            if url.endswith("/version.json"):
                code = 112 if "/cccc" in url else 111
                return {"versionCode": code, "versionName": f"0.2.{code}", "sha256": "ab" * 32}
            return {"commit": {"committer": {"date": "2026-12-09T12:00:00Z"}}}
        with patch.object(sync, "read_json", side_effect=response):
            releases = {release.version_code: release for release in sync.android_releases({"releases": []})}
        self.assertEqual({111, 112}, set(releases))
        self.assertIn("b" * 40, releases[111].assets[0].url)
        self.assertEqual("Flow-0.2.112.apk", releases[112].assets[0].name)

    def test_download_rejects_bad_bytes_and_wrong_length(self):
        digest = hashlib.sha256(b"approved").hexdigest()
        asset = sync.Asset("test.apk", "https://example.test/test.apk", digest, len(b"approved"))
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "test.apk"
            for data in [b"too long indeed", b"no", b"replaced"]:
                with patch.object(sync, "urlopen", return_value=io.BytesIO(data)):
                    with self.assertRaises(ValueError):
                        sync.download(asset, target)
            with patch.object(sync, "urlopen", return_value=io.BytesIO(b"approved")):
                self.assertEqual(len(b"approved"), sync.download(asset, target))

    def test_retry_uses_the_verified_published_asset_and_refuses_a_mismatch(self):
        asset = sync.Asset("Flow-0.2.111.apk", "https://example.test/old.apk", "ab" * 32)
        record = sync.Release("android", "0.2.111", "2026-12-09", "https://example.test", (asset,), "", 111)
        remote_asset = {"name": asset.name, "state": "uploaded", "digest": f"sha256:{asset.digest}", "size": 20}
        remote = {"id": 42, "draft": False, "prerelease": False, "assets": [remote_asset]}
        with patch.object(sync, "gh") as gh, patch.object(sync, "download") as download:
            result = sync.publish(record, {record.tag: remote})
            self.assertEqual(111, result["versionCode"])
            self.assertIn("/android-v0.2.111/Flow-0.2.111.apk", result["assets"][0]["url"])
            gh.assert_not_called()
            download.assert_not_called()
        remote_asset["digest"] = "sha256:" + "cd" * 32
        with self.assertRaises(ValueError):
            sync.publish(record, {record.tag: remote})

    def test_catalog_keeps_history_and_orders_windows_numerically(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "channels/windows").mkdir(parents=True)
            (root / "README.md").write_text(
                "<!-- windows-current -->\nprevious\n<!-- /windows-current -->\n", encoding="utf-8"
            )
            first = {"version": "1.1.9", "releaseUrl": "https://example.test/9", "assets": [{"url": "https://example.test/9.exe"}]}
            second = {"version": "1.1.10", "releaseUrl": "https://example.test/10", "assets": [{"url": "https://example.test/10.exe"}]}
            sync.write_catalog(root, "windows", {"releases": [first, second]})
            saved = json.loads((root / sync.CHANNELS["windows"]).read_text(encoding="utf-8"))
            self.assertEqual(["1.1.10", "1.1.9"], [item["version"] for item in saved["releases"]])
            self.assertIn("https://example.test/10.exe", (root / "README.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
