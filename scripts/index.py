"""Publish and re-sign the m3shell widget index.

Usage:
  index.py publish --staged TARGETS [--metadata DIR] [--api URL] [--downloads URL]
  index.py resign [--metadata DIR]

publish takes targets metadata the release tool signed with the targets key,
publishes each new target's draft release, downloads the asset anonymously and
checks it against the signed entry, then writes the targets metadata with a new
snapshot and timestamp into the metadata folder. resign writes a new snapshot
and timestamp only. Nothing is written unless every check passes.

The snapshot and timestamp keys are PEM private keys in the SNAPSHOT_KEY and
TIMESTAMP_KEY environment variables. publish reads GITHUB_TOKEN to see and
publish draft releases.
"""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from cryptography.hazmat.primitives.serialization import load_pem_private_key
from securesystemslib.signer import CryptoSigner, SSlibKey
from tuf.api.metadata import MetaFile, Metadata, Root, Snapshot, Targets, Timestamp
from tuf.api.serialization.json import JSONSerializer

REPOSITORY = "kmas/m3Shell-extensions"
API = "https://api.github.com"
DOWNLOADS = f"https://github.com/{REPOSITORY}/releases/download"
EXPIRY = dict(snapshot=timedelta(days=7), timestamp=timedelta(days=2))
REDIRECTS = 5
NOTICE = timedelta(days=30)
SERIALIZER = JSONSerializer(compact=True)


class Refused(Exception):
    pass


def now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def describe(data):
    return dict(length=len(data), hashes=dict(sha256=sha256(data)))


def verified(root, role, data, kind):
    try:
        metadata = Metadata.from_bytes(data)
    except Exception as error:
        raise Refused(f"{role} metadata does not parse: {error}") from None
    if not isinstance(metadata.signed, kind):
        raise Refused(f"{role} metadata has type {metadata.signed.type}")
    try:
        root.verify_delegate(role, metadata.signed_bytes, metadata.signatures)
    except Exception as error:
        raise Refused(f"{role} metadata is not signed by the root's {role} keys: {error}") from None
    return metadata


def referenced(data, reference, name):
    if reference.length is not None and reference.length != len(data):
        raise Refused(f"{name} has the wrong length")
    if reference.hashes and reference.hashes.get("sha256") != sha256(data):
        raise Refused(f"{name} has the wrong SHA-256")


class Index:
    """The published metadata folder, verified from 1.root.json."""

    def __init__(self, folder):
        self.folder = Path(folder)
        version = 1
        data = self.read("1.root.json")
        root = Metadata.from_bytes(data)
        if not isinstance(root.signed, Root) or root.signed.version != 1:
            raise Refused("1.root.json is not root version 1")
        root.signed.verify_delegate("root", root.signed_bytes, root.signatures)
        while (self.folder / f"{version + 1}.root.json").exists():
            version += 1
            data = self.read(f"{version}.root.json")
            following = verified(root.signed, "root", data, Root)
            following.signed.verify_delegate("root", following.signed_bytes, following.signatures)
            if following.signed.version != version:
                raise Refused(f"{version}.root.json holds version {following.signed.version}")
            root = following
        self.root = root.signed
        self.timestamp = verified(self.root, "timestamp", self.read("timestamp.json"), Timestamp)
        reference = self.timestamp.signed.snapshot_meta
        name = f"{reference.version}.snapshot.json"
        data = self.read(name)
        referenced(data, reference, name)
        self.snapshot = verified(self.root, "snapshot", data, Snapshot)
        reference = self.snapshot.signed.meta["targets.json"]
        name = f"{reference.version}.targets.json"
        data = self.read(name)
        referenced(data, reference, name)
        self.targets = verified(self.root, "targets", data, Targets)
        for role, signed in (("root", self.root), ("targets", self.targets.signed)):
            if signed.expires <= now():
                raise Refused(f"{role} metadata expired on {signed.expires:%Y-%m-%d}; sign a new version")
            if signed.expires <= now() + NOTICE:
                print(f"::warning::{role} metadata expires on {signed.expires:%Y-%m-%d}; sign a new version")

    def read(self, name):
        path = self.folder / name
        if not path.is_file():
            raise Refused(f"the metadata folder has no {name}")
        return path.read_bytes()

    def signer(self, role, pem):
        if not pem:
            raise Refused(f"{role.upper()}_KEY is not set")
        private = load_pem_private_key(pem.encode(), None)
        public = SSlibKey.from_crypto(private.public_key())
        if public.keyid not in self.root.roles[role].keyids:
            raise Refused(f"{role.upper()}_KEY is not one of the root's {role} keys")
        return CryptoSigner(private, public)

    def write(self, signers, targets=None):
        """Write new snapshot and timestamp, and targets bytes if given."""
        moment = now()
        files = {}
        if targets is not None:
            version = Metadata.from_bytes(targets).signed.version
            files[f"{version}.targets.json"] = targets
            reference = MetaFile(version, **describe(targets))
        else:
            reference = self.snapshot.signed.meta["targets.json"]
        snapshot = Metadata(Snapshot(self.snapshot.signed.version + 1, expires=moment + EXPIRY["snapshot"],
                                     meta={"targets.json": reference}))
        snapshot.sign(signers["snapshot"])
        data = snapshot.to_bytes(SERIALIZER)
        files[f"{snapshot.signed.version}.snapshot.json"] = data
        timestamp = Metadata(Timestamp(self.timestamp.signed.version + 1, expires=moment + EXPIRY["timestamp"],
                                       snapshot_meta=MetaFile(snapshot.signed.version, **describe(data))))
        timestamp.sign(signers["timestamp"])
        files["timestamp.json"] = timestamp.to_bytes(SERIALIZER)
        for name, data in files.items():
            if name != "timestamp.json" and (self.folder / name).exists():
                raise Refused(f"{name} already exists")
        for name, data in files.items():
            temporary = self.folder / f".{name}.part"
            temporary.write_bytes(data)
            temporary.replace(self.folder / name)
        return files


def changes(current, staged):
    """The targets staged adds, after checking it changes nothing else but withdrawals."""
    before, after = current.signed.targets, staged.signed.targets
    removed = sorted(set(before) - set(after))
    if removed:
        raise Refused(f"the staged targets remove {removed[0]}")
    for path in before:
        old, new = before[path], after[path]
        if (old.length, old.hashes) != (new.length, new.hashes):
            raise Refused(f"the staged targets change {path}'s length or hash")
        other = {**new.custom}
        other.pop("withdrawn", None)
        kept = {**old.custom}
        kept.pop("withdrawn", None)
        if other != kept:
            raise Refused(f"the staged targets change {path} beyond its withdrawal")
        if "withdrawn" in old.custom and new.custom.get("withdrawn") != old.custom["withdrawn"]:
            raise Refused(f"the staged targets reverse {path}'s withdrawal")
    added = []
    for path in sorted(set(after) - set(before)):
        target = after[path]
        custom = target.custom
        identity, version = custom.get("id"), custom.get("version")
        if not isinstance(identity, str) or not isinstance(version, str) or \
                path != f"{identity}-v{version}/{identity}-{version}-any.tar.gz" or \
                not re.fullmatch(r"[A-Za-z0-9._+-]+/[A-Za-z0-9._+-]+", path):
            raise Refused(f"{path} is not <id>-v<version>/<id>-<version>-any.tar.gz for its entry")
        if "withdrawn" in custom:
            raise Refused(f"{path} is new and already withdrawn")
        if set(target.hashes) != {"sha256"}:
            raise Refused(f"{path} must carry exactly a sha256 hash")
        added.append((path, target))
    return added


class GitHub:
    def __init__(self, api, token, repository=REPOSITORY):
        self.base = f"{api.rstrip('/')}/repos/{repository}"
        self.token = token

    def headers(self):
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def request(self, method, path, body=None, data=None, content_type="application/json"):
        url = path if "://" in path else self.base + path
        if body is not None:
            data = json.dumps(body).encode()
        request = urllib.request.Request(url, data=data, method=method, headers=self.headers())
        if data is not None:
            request.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                reply = response.read()
                return json.loads(reply) if reply else None
        except urllib.error.HTTPError as error:
            error.close()
            raise Refused(f"GitHub {method} {url} failed: {error.code} {error.reason}") from None

    def release(self, tag):
        page = 1
        while True:
            releases = self.request("GET", f"/releases?per_page=100&page={page}")
            for release in releases:
                if release.get("tag_name") == tag:
                    return release
            if len(releases) < 100:
                return None
            page += 1

    def publish(self, release):
        return self.request("PATCH", f"/releases/{release['id']}", dict(draft=False))

    def draft(self, tag, name):
        return self.request("POST", "/releases", dict(tag_name=tag, target_commitish="main", name=name, draft=True))

    def upload(self, release, name, data):
        url = release["upload_url"].split("{")[0] + "?" + urllib.parse.urlencode(dict(name=name))
        return self.request("POST", url, data=data, content_type="application/gzip")

    def asset(self, asset, limit, loopback=False):
        headers = {**self.headers(), "Accept": "application/octet-stream"}
        return fetch(f"{self.base}/releases/assets/{asset['id']}", limit, headers, loopback)

    def dispatch(self, workflow, inputs):
        self.request("POST", f"/actions/workflows/{workflow}/dispatches", dict(ref="main", inputs=inputs))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch(url, limit, headers=None, loopback=False, attempts=1, pause=5):
    """fetch_once, repeating a 404 up to attempts times, for a release just published."""
    for attempt in range(attempts):
        try:
            return fetch_once(url, limit, headers, loopback)
        except Missing:
            if attempt + 1 == attempts:
                raise
            time.sleep(pause)


class Missing(Refused):
    pass


def fetch_once(url, limit, headers=None, loopback=False):
    """GET url following at most REDIRECTS redirects, sending headers to the first host only."""
    opener = urllib.request.build_opener(NoRedirect)
    first = urllib.parse.urlsplit(url).netloc
    for _ in range(REDIRECTS + 1):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https" and not (loopback and parts.hostname in ("127.0.0.1", "localhost")):
            raise Refused(f"refusing to fetch {url}: not HTTPS")
        request = urllib.request.Request(url)
        if parts.netloc == first:
            for name, value in (headers or {}).items():
                request.add_header(name, value)
        try:
            with opener.open(request, timeout=60) as response:
                data = response.read(limit + 1)
                if len(data) > limit:
                    raise Refused(f"{url} is longer than {limit} bytes")
                return data
        except urllib.error.HTTPError as error:
            error.close()
            if error.code in (301, 302, 303, 307, 308) and error.headers.get("Location"):
                url = urllib.parse.urljoin(url, error.headers["Location"])
                continue
            if error.code == 404:
                raise Missing(f"fetching {url} failed: 404") from None
            raise Refused(f"fetching {url} failed: {error.code} {error.reason}") from None
    raise Refused(f"{url} redirects more than {REDIRECTS} times")


def publish(folder, staged_path, github, downloads, environment, loopback=False, pause=5):
    index = Index(folder)
    signers = dict(snapshot=index.signer("snapshot", environment.get("SNAPSHOT_KEY")),
                   timestamp=index.signer("timestamp", environment.get("TIMESTAMP_KEY")))
    data = Path(staged_path).read_bytes()
    staged = verified(index.root, "targets", data, Targets)
    expected = index.targets.signed.version + 1
    if staged.signed.version != expected:
        raise Refused(f"the staged targets are version {staged.signed.version}, not {expected}")
    if staged.signed.expires <= now():
        raise Refused("the staged targets have expired")
    if staged.signed.delegations is not None:
        raise Refused("the staged targets delegate, which the client does not support")
    added = changes(index.targets, staged)
    for path, target in added:
        tag, name = path.split("/")
        release = github.release(tag)
        if release is None:
            raise Refused(f"no release is tagged {tag}")
        if not any(asset.get("name") == name for asset in release.get("assets", [])):
            raise Refused(f"release {tag} has no asset {name}")
        if release.get("draft"):
            github.publish(release)
            print(f"published release {tag}")
        payload = fetch(f"{downloads.rstrip('/')}/{path}", target.length, loopback=loopback, attempts=6, pause=pause)
        if len(payload) != target.length or sha256(payload) != target.hashes["sha256"]:
            raise Refused(f"{path} as served disagrees with its signed entry")
        print(f"checked {path}")
    written = index.write(signers, targets=data)
    return sorted(written)


def resign(folder, environment):
    index = Index(folder)
    signers = dict(snapshot=index.signer("snapshot", environment.get("SNAPSHOT_KEY")),
                   timestamp=index.signer("timestamp", environment.get("TIMESTAMP_KEY")))
    return sorted(index.write(signers))


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    publishing = commands.add_parser("publish")
    publishing.add_argument("--staged", required=True)
    publishing.add_argument("--api", default=API)
    publishing.add_argument("--downloads", default=DOWNLOADS)
    resigning = commands.add_parser("resign")
    for command in (publishing, resigning):
        command.add_argument("--metadata", default=Path(__file__).resolve().parent.parent / "metadata")
    options = parser.parse_args(argv)
    try:
        if options.command == "publish":
            github = GitHub(options.api, os.environ.get("GITHUB_TOKEN"))
            written = publish(options.metadata, options.staged, github, options.downloads, os.environ)
        else:
            written = resign(options.metadata, os.environ)
    except Refused as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1
    for name in written:
        print(f"wrote {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
