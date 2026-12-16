"""Tests for index.py against throwaway keys and fakeGitHub.

Run: python -m unittest discover -s scripts
"""
from datetime import datetime, timedelta, timezone
import hashlib
import io
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
import unittest

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from securesystemslib.signer import CryptoSigner, SSlibKey
from tuf.api.metadata import MetaFile, Metadata, Root, Snapshot, TargetFile, Targets, Timestamp

sys.path.insert(0, str(Path(__file__).parent))
import index  # noqa: E402
from fakeGitHub import TOKEN, FakeGitHub  # noqa: E402

REPOSITORY = "example/widgets"
ARCHIVE = b"\x1f\x8b widget archive bytes"


class Key:
    """Ed25519, or ECDSA P-256 as the targets key on the hardware key is."""

    def __init__(self, p256=False):
        self.private = ec.generate_private_key(ec.SECP256R1()) if p256 else Ed25519PrivateKey.generate()
        self.public = SSlibKey.from_crypto(self.private.public_key())
        self.signer = CryptoSigner(self.private, self.public)
        self.pem = self.private.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()


def later(days):
    return datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=days)


def entry(path, data, **custom):
    identity, version = path.split("/")[0].rsplit("-v", 1)
    fields = dict(id=identity, version=version, api=1, label="Marker", icon="star", description="Marks a place.",
                  inventory="0" * 64)
    fields.update(custom)
    target = TargetFile.from_data(path, data, ["sha256"])
    target.unrecognized_fields["custom"] = fields
    return target


class Repository:
    def __init__(self, folder, root_expires=365, targets_expires=365):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.roots = [Key(), Key(), Key()]
        self.keys = dict(targets=Key(p256=True), snapshot=Key(), timestamp=Key())
        root = Root(expires=later(root_expires), consistent_snapshot=True)
        for key in self.roots:
            root.add_key(key.public, "root")
        root.roles["root"].threshold = 2
        for role, key in self.keys.items():
            root.add_key(key.public, role)
        self.write("1.root.json", root, self.roots[:2])
        self.root = root
        targets = Targets(1, expires=later(targets_expires))
        data = self.write("1.targets.json", targets, [self.keys["targets"]])
        snapshot = Snapshot(1, expires=later(7), meta={"targets.json": MetaFile(1, len(data))})
        data = self.write("1.snapshot.json", snapshot, [self.keys["snapshot"]])
        timestamp = Timestamp(1, expires=later(2), snapshot_meta=MetaFile(1, len(data)))
        self.write("timestamp.json", timestamp, [self.keys["timestamp"]])
        self.environment = dict(SNAPSHOT_KEY=self.keys["snapshot"].pem, TIMESTAMP_KEY=self.keys["timestamp"].pem)

    def write(self, name, signed, keys):
        metadata = Metadata(signed)
        for key in keys:
            metadata.sign(key.signer, append=True)
        data = metadata.to_bytes(index.SERIALIZER)
        (self.folder / name).write_bytes(data)
        return data

    def stage(self, path, *, add=(), withdraw=(), remove=(), edit=None, version=None, expires=365, signer=None):
        current = index.Index(self.folder).targets.signed
        targets = Targets(version or current.version + 1, expires=later(expires), targets=dict(current.targets))
        for target in add:
            targets.targets[target.path] = target
        for name, reason in withdraw:
            old = targets.targets[name]
            fields = {**old.custom, "withdrawn": reason}
            targets.targets[name] = TargetFile(old.length, old.hashes, name, {"custom": fields})
        for name in remove:
            del targets.targets[name]
        if edit:
            edit(targets)
        metadata = Metadata(targets)
        metadata.sign((signer or self.keys["targets"]).signer)
        Path(path).write_bytes(metadata.to_bytes(index.SERIALIZER))
        return path

    def files(self):
        return {p.name: p.read_bytes() for p in sorted(self.folder.iterdir())}


class Base(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.repo = Repository(self.scratch / "metadata")
        self.github = FakeGitHub(REPOSITORY).__enter__()
        self.addCleanup(self.github.__exit__)
        self.client = index.GitHub(self.github.api, TOKEN, REPOSITORY)
        self.staged = self.scratch / "staged.json"

    def publish(self, environment=None):
        with redirect_stdout(io.StringIO()) as output:
            written = index.publish(self.repo.folder, self.staged, self.client, self.github.downloads,
                                    environment or self.repo.environment, loopback=True, pause=0)
        self.output = output.getvalue()
        return written

    def refused(self, message, environment=None):
        before = self.repo.files()
        with self.assertRaises(index.Refused) as caught:
            self.publish(environment)
        self.assertIn(message, str(caught.exception))
        self.assertEqual(self.repo.files(), before)


class Publish(Base):
    PATH = "org.example.marker-v1.0.0/org.example.marker-1.0.0-any.tar.gz"

    def release(self, data=ARCHIVE, draft=True, path=PATH):
        tag, name = path.split("/")
        return self.github.add(tag, {name: data}, draft=draft)

    def test_publishes_release_and_metadata(self):
        release = self.release()
        self.repo.stage(self.staged, add=[entry(self.PATH, ARCHIVE)])
        written = self.publish()
        self.assertEqual(written, ["2.snapshot.json", "2.targets.json", "timestamp.json"])
        self.assertFalse(release["draft"])
        self.assertEqual(self.github.leaked, [])
        self.assertEqual((self.repo.folder / "2.targets.json").read_bytes(), self.staged.read_bytes())
        published = index.Index(self.repo.folder)
        self.assertEqual(published.timestamp.signed.version, 2)
        self.assertEqual(published.snapshot.signed.version, 2)
        self.assertEqual(published.targets.signed.targets[self.PATH].hashes["sha256"],
                         hashlib.sha256(ARCHIVE).hexdigest())
        self.assertLessEqual(published.timestamp.signed.expires, later(2))
        self.assertGreater(published.timestamp.signed.expires, later(2) - timedelta(minutes=5))
        self.assertLessEqual(published.snapshot.signed.expires, later(7))
        self.assertGreater(published.snapshot.signed.expires, later(7) - timedelta(minutes=5))
        reference = published.timestamp.signed.snapshot_meta
        data = (self.repo.folder / "2.snapshot.json").read_bytes()
        self.assertEqual((reference.length, reference.hashes["sha256"]), (len(data), hashlib.sha256(data).hexdigest()))

    def test_retry_after_the_release_was_published(self):
        self.release(draft=False)
        self.github.missing_downloads = 2
        self.repo.stage(self.staged, add=[entry(self.PATH, ARCHIVE)])
        self.assertIn("2.targets.json", self.publish())
        self.assertNotIn("published release", self.output)

    def test_withdrawal(self):
        self.release()
        self.repo.stage(self.staged, add=[entry(self.PATH, ARCHIVE)])
        self.publish()
        self.repo.stage(self.staged, withdraw=[(self.PATH, "crashes on niri")])
        self.assertIn("3.targets.json", self.publish())
        self.assertEqual(index.Index(self.repo.folder).targets.signed.targets[self.PATH].custom["withdrawn"],
                         "crashes on niri")
        def reverse(targets):
            old = targets.targets[self.PATH]
            fields = {k: v for k, v in old.custom.items() if k != "withdrawn"}
            targets.targets[self.PATH] = TargetFile(old.length, old.hashes, self.PATH, {"custom": fields})
        self.repo.stage(self.staged, edit=reverse)
        self.refused("reverse")

    def test_refusals_leave_the_index_unchanged(self):
        self.release()
        other = "org.example.other-v1.0.0/org.example.other-1.0.0-any.tar.gz"
        cases = [
            (dict(add=[entry(self.PATH, ARCHIVE)], signer=self.repo.keys["snapshot"]), "not signed"),
            (dict(add=[entry(self.PATH, ARCHIVE)], version=3), "not 2"),
            (dict(add=[entry(self.PATH, ARCHIVE)], expires=-1), "expired"),
            (dict(add=[entry(self.PATH, ARCHIVE, withdrawn="bad")]), "already withdrawn"),
            (dict(add=[entry(self.PATH, ARCHIVE, version="1.0.1")]), "is not <id>"),
            (dict(add=[entry(other, ARCHIVE)]), "no release is tagged"),
            (dict(add=[entry(self.PATH, ARCHIVE + b"x")]), "disagrees"),
        ]
        for arguments, message in cases:
            with self.subTest(message):
                self.repo.stage(self.staged, **arguments)
                self.refused(message)
        self.github.add("org.example.other-v1.0.0", {"wrong-name.tar.gz": ARCHIVE})
        self.repo.stage(self.staged, add=[entry(other, ARCHIVE)])
        self.refused("has no asset")
        self.github.corrupt_downloads = True
        self.repo.stage(self.staged, add=[entry(self.PATH, ARCHIVE)])
        self.refused("disagrees")
        self.github.corrupt_downloads = False
        self.github.missing_downloads = 10
        self.refused("404")

    def test_changes_to_published_targets(self):
        self.release()
        self.repo.stage(self.staged, add=[entry(self.PATH, ARCHIVE)])
        self.publish()
        self.repo.stage(self.staged, remove=[self.PATH])
        self.refused("remove")
        def rehash(targets):
            targets.targets[self.PATH] = entry(self.PATH, b"other")
        self.repo.stage(self.staged, edit=rehash)
        self.refused("length or hash")
        for field, value in dict(label="Other", icon="heart", description="Marks another place.").items():
            def change(targets):
                targets.targets[self.PATH] = entry(self.PATH, ARCHIVE, **{field: value})
            self.repo.stage(self.staged, edit=change)
            self.refused("beyond its withdrawal")

    def test_online_keys(self):
        self.release()
        self.repo.stage(self.staged, add=[entry(self.PATH, ARCHIVE)])
        self.refused("SNAPSHOT_KEY is not set", dict(TIMESTAMP_KEY=self.repo.environment["TIMESTAMP_KEY"]))
        swapped = dict(SNAPSHOT_KEY=self.repo.environment["TIMESTAMP_KEY"],
                       TIMESTAMP_KEY=self.repo.environment["TIMESTAMP_KEY"])
        self.refused("not one of the root's snapshot keys", swapped)

    def test_refuses_a_tampered_index(self):
        self.release()
        self.repo.stage(self.staged, add=[entry(self.PATH, ARCHIVE)])
        name = self.repo.folder / "1.snapshot.json"
        name.write_bytes(name.read_bytes().replace(b'"version":1', b'"version":1 '))
        self.refused("wrong length")


class Resign(Base):
    def test_resign(self):
        before = (self.repo.folder / "1.targets.json").read_bytes()
        with redirect_stdout(io.StringIO()):
            written = index.resign(self.repo.folder, self.repo.environment)
            self.assertEqual(written, ["2.snapshot.json", "timestamp.json"])
            written = index.resign(self.repo.folder, self.repo.environment)
        self.assertEqual(written, ["3.snapshot.json", "timestamp.json"])
        published = index.Index(self.repo.folder)
        self.assertEqual(published.timestamp.signed.version, 3)
        self.assertEqual(published.snapshot.signed.meta["targets.json"].version, 1)
        self.assertEqual((self.repo.folder / "1.targets.json").read_bytes(), before)

    def test_expiry(self):
        soon = Repository(self.scratch / "soon", targets_expires=10)
        with redirect_stdout(io.StringIO()) as output:
            index.resign(soon.folder, soon.environment)
        self.assertIn("::warning::targets metadata expires", output.getvalue())
        expired = Repository(self.scratch / "expired", root_expires=-1)
        with self.assertRaisesRegex(index.Refused, "root metadata expired"):
            index.resign(expired.folder, expired.environment)


class Fetch(Base):
    def test_redirects_drop_credentials(self):
        release = self.github.add("t-v1", {"a": ARCHIVE})
        url = f"{self.github.api}/repos/{REPOSITORY}/releases/assets/{release['assets'][0]['id']}"
        headers = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/octet-stream"}
        self.assertEqual(index.fetch(url, len(ARCHIVE), headers, loopback=True), ARCHIVE)
        self.assertEqual(self.github.leaked, [])
        with self.assertRaisesRegex(index.Refused, "longer than"):
            index.fetch(url, len(ARCHIVE) - 1, headers, loopback=True)
        with self.assertRaisesRegex(index.Refused, "not HTTPS"):
            index.fetch(url, len(ARCHIVE), headers)


if __name__ == "__main__":
    unittest.main()
