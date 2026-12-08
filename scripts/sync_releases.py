import argparse
import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen

HUB = "Cap1talist/Flow-releases"
WINDOWS = "Cap1talist/Flow-windows-releases"
ANDROID = "Cap1talist/Flow-android-releases"
GITHUB = "https://github.com"
API = "https://api.github.com"
ROOT = Path(__file__).resolve().parents[1]
CHANNELS = {"windows": "channels/windows/stable.json", "android": "channels/android/apk.json"}
BASE_WINDOWS = (1, 1, 5)
BASE_ANDROID = 110
MAX_ASSET = 512 * 1024 * 1024
VERSION = r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
SHA = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Asset:
    name: str
    url: str
    digest: str
    size: int | None = None

    def __post_init__(self):
        if not SHA.fullmatch(self.digest) or (self.size is not None and not 0 < self.size <= MAX_ASSET):
            raise ValueError(f"Invalid digest or size for {self.name}")


@dataclass(frozen=True)
class Release:
    platform: str
    version: str
    published_at: str
    source: str
    assets: tuple[Asset, ...]
    notes: str = ""
    version_code: int | None = None

    @property
    def tag(self):
        return f"{self.platform}-v{self.version}"


def version_key(version):
    if not re.fullmatch(VERSION, version):
        raise ValueError(f"Invalid version {version!r}")
    return tuple(map(int, version.split(".")))


def read_json(url):
    headers = {"User-Agent": "FLOW-release-catalog", "Accept": "application/vnd.github+json"}
    if url.startswith(f"{API}/") and (token := os.environ.get("GH_TOKEN")):
        headers["Authorization"] = f"Bearer {token}"
    request = Request(url, headers=headers)
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def windows_releases(catalog):
    known = {item["version"] for item in catalog["releases"]}
    page = 1
    while True:
        entries = read_json(f"{API}/repos/{WINDOWS}/releases?per_page=100&page={page}")
        for item in entries:
            tag = item["tag_name"]
            if item["draft"] or item["prerelease"] or not re.fullmatch(f"v{VERSION}", tag):
                continue
            version = tag[1:]
            if version_key(version) <= BASE_WINDOWS or version in known:
                continue
            exe = f"Flow-{version}-windows-x64-setup.exe"
            names = (exe, f"Flow-{version}-windows-x64.zip")
            assets = []
            for name in names:
                asset = next((candidate for candidate in item["assets"] if candidate["name"] == name), None)
                if asset is None and name != exe:
                    continue
                url = f"{GITHUB}/{WINDOWS}/releases/download/{tag}/{name}"
                if not asset or asset["browser_download_url"] != url or asset["state"] != "uploaded":
                    raise ValueError(f"Missing or invalid Windows asset {name}")
                digest = asset.get("digest") or ""
                if not digest.startswith("sha256:"):
                    raise ValueError(f"Missing published SHA-256 for {name}")
                assets.append(Asset(name, url, digest[7:], asset["size"]))
            yield Release("windows", version, item["published_at"], item["html_url"], tuple(assets), item.get("body") or "")
        if len(entries) < 100:
            break
        page += 1


def android_releases(catalog):
    known = {item["versionCode"] for item in catalog["releases"]}
    entries = read_json(f"{API}/repos/{ANDROID}/git/matching-refs/tags/apk/")
    pending = {}
    for entry in entries:
        match = re.fullmatch(f"refs/tags/apk/([1-9]\\d*)/v({VERSION})", entry["ref"])
        if not match:
            continue
        code, version = int(match[1]), match[2]
        if code <= BASE_ANDROID or code in known:
            continue
        commit = entry["object"]["sha"]
        if entry["object"]["type"] != "commit" or not re.fullmatch("[0-9a-f]{40}", commit) or code in pending:
            raise ValueError(f"Invalid or duplicate Android source for {code}")
        raw = f"https://raw.githubusercontent.com/{ANDROID}/{commit}"
        metadata = read_json(f"{raw}/version.json")
        if metadata["versionCode"] != code or metadata["versionName"] != version:
            raise ValueError(f"APK manifest disagrees with source tag {entry['ref']}")
        source = read_json(f"{API}/repos/{ANDROID}/commits/{commit}")
        uploaded_at = source["commit"]["committer"]["date"]
        datetime.fromisoformat(uploaded_at)
        pending[code] = Release(
            "android", version, uploaded_at, f"{GITHUB}/{ANDROID}/blob/{commit}/version.json",
            (Asset(f"Flow-{version}.apk", f"{raw}/Flow-latest.apk", metadata["sha256"]),),
            metadata.get("notes") or "", code,
        )
    yield from pending.values()


def gh(*args):
    return subprocess.check_output(["gh", *args], encoding="utf-8")


def download(asset, path):
    request = Request(asset.url, headers={"User-Agent": "FLOW-release-catalog"})
    digest = hashlib.sha256()
    size = 0
    with urlopen(request, timeout=60) as source, path.open("wb") as target:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            size += len(chunk)
            if size > (asset.size or MAX_ASSET):
                raise ValueError(f"Asset exceeds expected size: {asset.name}")
            digest.update(chunk)
            target.write(chunk)
    if size == 0 or (asset.size is not None and size != asset.size) or digest.hexdigest() != asset.digest:
        raise ValueError(f"Asset does not match the published checksum or size: {asset.name}")
    return size


def publish(release, existing):
    endpoint = f"repos/{HUB}/releases"
    remote = existing.get(release.tag)
    if remote is None:
        notes = f"{release.notes}\n\n[Исходный выпуск или манифест]({release.source})"
        remote = json.loads(gh(
            "api", "--method", "POST", endpoint, "-f", f"tag_name={release.tag}", "-f", "target_commitish=main",
            "-f", f"name=FLOW {release.version} для {release.platform.title()}", "-f", f"body={notes}",
            "-F", "draft=true", "-f", "make_latest=false",
        ))
    endpoint = f"{endpoint}/{remote['id']}"
    if remote["prerelease"]:
        raise ValueError(f"Unexpected prerelease with tag {release.tag}")
    remote_assets = {item["name"]: item for item in remote["assets"]}
    official = []
    with TemporaryDirectory() as directory:
        for asset in release.assets:
            uploaded = remote_assets.get(asset.name)
            size = asset.size
            if uploaded is None:
                if not remote["draft"]:
                    raise ValueError(f"Published release is missing {asset.name}")
                path = Path(directory) / asset.name
                size = download(asset, path)
                gh("release", "upload", release.tag, str(path), "--repo", HUB)
                remote = json.loads(gh("api", endpoint))
                uploaded = next((item for item in remote["assets"] if item["name"] == asset.name), None)
            if (not uploaded or uploaded["state"] != "uploaded" or uploaded.get("digest") != f"sha256:{asset.digest}"
                    or not 0 < uploaded["size"] <= MAX_ASSET or (size is not None and uploaded["size"] != size)):
                raise ValueError(f"Hub asset differs from the verified source: {asset.name}")
            official.append({
                "file": asset.name, "url": f"{GITHUB}/{HUB}/releases/download/{release.tag}/{asset.name}",
                "size": uploaded["size"], "sha256": asset.digest,
            })
    if remote["draft"]:
        gh("api", "--method", "PATCH", endpoint, "-F", "draft=false", "-f", "make_latest=false")
    item = {
        "version": release.version, "publishedAt": release.published_at,
        "releaseUrl": f"{GITHUB}/{HUB}/releases/tag/{release.tag}", "assets": official,
    }
    if release.version_code is not None:
        item.update(versionCode=release.version_code, notes=release.notes)
    return item


def write_catalog(root, platform, catalog):
    if platform == "windows":
        catalog["releases"].sort(key=lambda entry: version_key(entry["version"]), reverse=True)
    else:
        catalog["releases"].sort(key=lambda entry: entry["versionCode"], reverse=True)
    newest = catalog["releases"][0]
    asset = newest["assets"][0]
    if platform == "windows":
        links = [f"[Установщик FLOW {newest['version']} для Windows x64]({asset['url']})"]
        if len(newest["assets"]) > 1:
            links.append(f"[ZIP]({newest['assets'][1]['url']})")
    else:
        links = [f"[Скачать FLOW {newest['version']} ({newest['versionCode']}), APK]({asset['url']})"]
    links.append(f"[Что изменилось и SHA-256]({newest['releaseUrl']})")
    readme = root / "README.md"
    current = readme.read_text(encoding="utf-8")
    opening, closing = f"<!-- {platform}-current -->", f"<!-- /{platform}-current -->"
    before, remainder = current.split(opening)
    _, after = remainder.split(closing)
    readme.write_text(f"{before}{opening}\n{' · '.join(links)}\n{closing}{after}", encoding="utf-8")
    (root / CHANNELS[platform]).write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run(root, apply):
    sources = {"windows": windows_releases, "android": android_releases}
    existing = {}
    if apply:
        pages = json.loads(gh("api", f"repos/{HUB}/releases?per_page=100", "--paginate", "--slurp"))
        existing = {item["tag_name"]: item for page in pages for item in page}
    for platform, source in sources.items():
        catalog = json.loads((root / CHANNELS[platform]).read_text(encoding="utf-8"))
        pending = sorted(source(catalog), key=lambda release: release.version_code
                         if platform == "android" else version_key(release.version))
        print(f"{platform}: {len(pending)} new release(s)", flush=True)
        for release in pending:
            print(f"  {release.tag}: {', '.join(asset.name for asset in release.assets)}", flush=True)
            if apply:
                catalog["releases"].append(publish(release, existing))
        if pending and apply:
            write_catalog(root, platform, catalog)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Publish verified FLOW builds from the compatibility channels.")
    parser.add_argument("--publish", action="store_true", help="Publish new versions and update the catalog.")
    args = parser.parse_args()
    run(ROOT, args.publish)
