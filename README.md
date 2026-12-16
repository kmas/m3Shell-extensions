# m3Shell-extensions

The signed index of first-party widget packages for m3shell. The shell's installer,
`m3-widgets-store`, reads it with a TUF client: `refresh`, `search`, `info`, `install`,
`outdated` and `update`. Everything here is published by the workflows; nobody edits
`metadata/` by hand.

## Layout

| Where | What |
|---|---|
| `metadata/N.root.json` | Every root version, from 1. The client walks the chain to the newest. |
| `metadata/timestamp.json` | The only unversioned file. It names the current snapshot. |
| `metadata/N.snapshot.json`, `metadata/N.targets.json` | Every version is kept. A timestamp cached by Pages for a few minutes still resolves. |
| Release `<id>-v<version>` | One immutable asset, `<id>-<version>-any.tar.gz`. Its signed target path is `<id>-v<version>/<id>-<version>-any.tar.gz`. |
| `packages/<folder>/` | First-party package sources, each checked and packed with `m3-widgets-store`. |
| `scripts/index.py` | Publishing and re-signing, run by the workflows. |
| `.github/workflows/` | `publish`, `resign`, `pages` and `test`. |

Metadata is served from `https://kmas.github.io/m3Shell-extensions/metadata/` and packages
from `https://github.com/kmas/m3Shell-extensions/releases/download/`.

Each target's `custom` holds the package's `id`, `version`, `api`, `label` and
`inventory` digest, and `withdrawn` with a reason once a release is withdrawn. The
installer refuses a package that disagrees with any of them.

## Roles

| Role | Keys | Held | Expires after |
|---|---|---|---|
| root | 2 of 3 | offline, by the owner | 365 days |
| targets | 1 | the owner's hardware key | 365 days |
| snapshot | 1 | the `SNAPSHOT_KEY` repository secret | 7 days |
| timestamp | 1 | the `TIMESTAMP_KEY` repository secret | 2 days |

These keys are separate from Clause's extension index. Anyone with write access to this
repository can run the workflows, so write access is worth as much as the online keys.
The online keys cannot add or change a package; only the targets key can.

## Releasing

From a checkout of the shell, with a clean checkout of this repository on `main`:

```sh
pip install -r scripts/requirements.txt   # and securesystemslib[hsm] for the hardware key, with PYKCS11LIB set
export GITHUB_TOKEN=...                    # contents and actions: write, on this repository
tools/widget-release.py add org.example.marker-1.0.0-any.tar.gz --index ~/dev/m3Shell-extensions --key hsm:
```

The tool:

1. verifies the archive with `m3-widgets-store`;
2. uploads it to a draft release and downloads the draft back to compare;
3. signs new targets metadata with the targets key;
4. pushes it to a `publish/<tag>` branch as `staged/targets.json`;
5. starts the **Publish** workflow on that branch.

The workflow runs from `main`. It checks that the staged targets:

- are signed by the root's targets key;
- are exactly one version newer than the published targets;
- change no published target except to withdraw it.

It then publishes each new draft release and downloads the asset anonymously, comparing it
with the signed length and SHA-256. Next it signs a new snapshot and timestamp, commits
`metadata/` to `main`, deletes the branch and deploys Pages. If any step fails, nothing
reaches `main` or Pages, and the published index stays unchanged.

If a release was published but its metadata was not, the asset is never served by the
index. Since releases are immutable, release a new version.

To withdraw a release, which Settings then shows with its reason:

```sh
tools/widget-release.py withdraw org.example.marker@1.0.0 "Crashes on niri" --index ~/dev/m3Shell-extensions --key hsm:
```

## Re-signing

**Re-sign** runs daily at 04:17 UTC, and can also be started by hand. It signs a new
snapshot and timestamp, commits them and deploys Pages. It warns 30 days before root or
targets metadata expires, and fails once either has expired; renewing them needs the
offline keys. Its daily commit also keeps GitHub from disabling scheduled workflows in an
inactive public repository.

## One-time setup

- [ ] Settings → Pages → Source: GitHub Actions.
- [ ] Settings → General → Releases: enable release immutability.
- [ ] Settings → Actions → General → Workflow permissions: read and write.
- [ ] Repository secrets `SNAPSHOT_KEY` and `TIMESTAMP_KEY`, each a PEM private key that
  root lists for its role.
- [ ] No rule that stops `github-actions[bot]` pushing to `main`.
- [ ] Root version 1, with timestamp, snapshot and targets version 1, committed to `metadata/`.

## Tests

```sh
python -m unittest discover -s scripts
```

The tests run `index.py` against throwaway keys and `scripts/fakeGitHub.py`, a local
stand-in for the Releases API. The shell's `release-tool` CTest runs the release tool and
this script together, and installs the result with the shell's installer.
