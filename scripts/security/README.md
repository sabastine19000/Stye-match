# Local credential guard

This offline preventive check uses the free Gitleaks CLI pinned to **8.30.1**.
It does not upload files, contact credential providers, revoke keys, rewrite Git
history, run hosted CI or deploy applications. Install the checksum-verified CLI
separately; these scripts never download or install a scanner automatically.

## Run a Git scan

From the project root:

```sh
python3 scripts/security/credential_guard.py --mode staged --gitleaks /absolute/path/to/gitleaks
python3 scripts/security/credential_guard.py --mode worktree --gitleaks /absolute/path/to/gitleaks
python3 scripts/security/credential_guard.py --mode history --gitleaks /absolute/path/to/gitleaks
CREDENTIAL_GUARD_TEST_GITLEAKS=/absolute/path/to/gitleaks python3 scripts/security/test_credential_guard.py
```

`staged` scans the entire actual index, including force-added ignored files and
Git's temporary alternate index for partial commits. `worktree` scans current
bytes of tracked paths; ignored/untracked local files are outside this mode.
`history` scans every locally available ref in a temporary local mirror, without
fetching any network remote. Shallow history is an incomplete/error result.

The JSON result retains **all** sanitized finding metadata: rule, path, line and
commit. It never prints scanner matches, snippets, raw stdout/stderr or credential
values. `counts.findings` is the total; `counts.reviewed` is the exact trusted
review subset; `counts.unresolved` is the remainder. `reviewed_findings` preserves
the same metadata with the fixed classification and complete-file SHA256.

Exit codes are **0** for a completed selected scope with no unresolved findings,
**1** for unresolved findings, and **2** for incomplete/error. A zero exit can
contain reviewed findings. It does not establish that credentials never existed
or that any credential is inactive.

The guard uses Gitleaks built-in rules and an empty ignore file. Repository
`.gitleaks.toml`, `.gitleaksignore`, inline suppression comments and environment
config cannot silently disable detection. The repository ignore file is scanned
under a neutral temporary name. Only explicit `--trusted-config` selects an
alternative reviewed scanner configuration; the installed hook does not use it.

Sensitive tracked-file policy blocks local `.eval-token`, `.credentials`,
`.api-key` and `.token` files, environment files, secret Xcode configuration,
private signing packages and common service-account JSON names. Template suffixes
permit env/config **filenames**; their contents are still scanned. A PEM file is
permitted only when its complete bytes are locally parseable public certificates
or public keys, and it still passes content scanning. Historical PEM filenames
remain conservative findings.

## Content-bound reviews

Reviews support confirmed public client identifiers, browser-storage namespaces,
source hashes, synthetic noncredential fixtures and noncredential code
expressions. They never suppress the original finding metadata. Private-key
findings and sensitive-filename findings **cannot** be review-exempted, including
real private keys kept as test fixtures.

A review manifest contains only exact metadata and full-file hashes:

```json
{
  "schema": 1,
  "entries": [
    {
      "rule": "generic-api-key",
      "path": "dist/app.js",
      "line": 4,
      "content_sha256": "<SHA256 of the complete reviewed file bytes>",
      "classification": "browser-storage-namespace"
    }
  ]
}
```

Allowed classifications are `public-client-identifier`,
`browser-storage-namespace`, `source-content-hash`,
`synthetic-noncredential-fixture` and `noncredential-code-expression`. Paths,
rules and positive line numbers must match exactly; globs and traversal are
rejected. An optional full `commit` field restricts an entry to that historical
commit. There are no file-wide or prefix-wide allowances. Unknown fields,
duplicate JSON keys and duplicate entries fail closed.

The manifest alone creates **no trust**. The caller must supply an independently
reviewed SHA256 of its exact bytes:

```sh
python3 /absolute/stable/credential_guard.py --repo . --mode staged \
  --gitleaks /absolute/path/to/gitleaks \
  --external-review-manifest /absolute/stable/project-review.json \
  --trusted-review-sha256 <independently-approved-manifest-SHA256>
```

The external manifest permits protection without touching the user's index.
Alternatively, `--review-manifest scripts/security/credential-review.json`
selects a tracked relative manifest and still requires the independent digest.
Staged/history modes read that manifest from the actual index; worktree mode reads
its current tracked file bytes. Candidate content in staged mode is **always**
hashed from exported index blobs, never from the working tree. History reviews
hash the exact blob at the reported finding commit, never the current version.

Changing a manifest without updating the independently trusted pin is an error.
Changing a reviewed source file invalidates its previous content hash: any
remaining or new finding is unresolved until another explicit review. A finding
that disappears no longer needs an exception. Review manifests do not establish
credential validity. Never classify a live secret as a fixture to unblock a hook.

## Local hook installation

Install in the main development checkout whose local hook should be enabled:

```sh
python3 scripts/security/install_precommit.py --gitleaks /absolute/path/to/gitleaks
```

For a stable installation that survives branch changes and source-script removal:

```sh
python3 /absolute/stable/install_precommit.py --repo /path/to/project \
  --guard /absolute/stable/credential_guard.py \
  --gitleaks /absolute/stable/gitleaks \
  --external-review-manifest /absolute/stable/project-review.json \
  --trusted-review-sha256 <independently-approved-manifest-SHA256>
```

Omit both review options when no exceptions are needed. The installer does not
stage files or change the index, HEAD, branches or global Git settings. Its receipt
records the hook SHA256, guard SHA256 and manifest pin. The local hook executes
exactly the guard bytes whose hash it checked, with Python isolated mode, and
embeds the independent manifest pin. Arbitrary tracked manifest or guard edits
cannot silently expand trust. The stable hook discovers the active checkout at
runtime; it can protect linked worktrees using the common repository's hook.

Existing/custom hooks are refused. Installation from linked worktrees or external
Git/hook directories is refused because it could alter another checkout. Install
once from an eligible main checkout. Identical installation is idempotent. An
intentional upgrade requires `--upgrade-from-hook-sha256` with a digest from the
previous trusted installation receipt, and the existing bytes must exactly match
a recognized generated guard hook. A comment/prefix cannot authorize replacement.
The previous hook is preserved in a local backup. Other hooks are never replaced.

Local hooks can be deliberately bypassed by a developer, removed by someone with
local filesystem access, or omitted on a fresh clone. They do not substitute for
remote enforcement. A tracked manifest is portable metadata, not an automatically
trusted exemption; every installation must bind the approved digest separately.

## Manual scan of an unversioned source folder

```sh
python3 /absolute/stable/credential_guard.py --repo /path/to/source --mode source \
  --gitleaks /absolute/stable/gitleaks --exclude-dir Server
```

This is a bounded manual scan, **not commit enforcement or history verification**.
It never initializes Git. `dist` remains included. Known dependency/runtime/cache
and archive directories are omitted by their exact names; archive files are not
read or expanded. The JSON `source_scope` lists the default categories, configured
nested-project exclusions, each omission, and separate omitted-file/directory
counts. Directory counts are not estimates of omitted descendants. Repeat
`--exclude-dir` for an exact relative nested project that will be scanned separately.

Recognized local credential filenames are omitted without reading their contents,
and every omitted filename is reported safely. Env/config examples and templates
remain content-scanned. PEM bytes are inspected by the public-object policy;
private PEMs remain blockers. Symlinks are scanned as link text, never traversed.
Only an explicitly pinned external review manifest is accepted in source mode.

The manual source scope is limited to 20,000 selected files, 512 MiB of selected
content and 64 directory levels, with the per-file limit below. Unreadable files,
limits, disappearing files and empty scopes are errors, not passes. Unreadable
paths are recorded when available. A clean selected source scope says nothing
about explicitly omitted local credentials, dependencies, archives or history.

## Coverage limits

Compressed archives are not expanded. Gitleaks decoding is explicitly limited to
three levels. Content scanning cannot interpret every binary format. Git LFS
pointers, submodules, oversized files (over 256 MiB), unmerged indexes, a missing or
wrong-version scanner, and scanner errors fail closed where those objects are
encountered. Historical LFS contents and submodule repositories remain outside
history coverage. Historical binary diffs are forced to text to avoid attributes
hiding textual tokens; this does not decode binary containers. History excludes
unreachable objects, remote-only refs, provider logs and downloadable artifacts.
Ignore patterns, reviews and local scans do not remove old commits or revoke keys.
