#!/usr/bin/env python3
"""Install a local, hash-pinned credential hook without replacing unrelated hooks."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import tempfile

from credential_guard import EXPECTED_VERSION, GuardError, command, git, load_reviews


HOOK_HEADER = "# credential-guard-hook-v2"


def hook_contents(settings):
    encoded = json.dumps(settings, sort_keys=True, separators=(",", ":"))
    bootstrap = '''import hashlib, json, pathlib, subprocess, sys
SETTINGS = SETTINGS_LITERAL

def stop(code):
    print(json.dumps({"status": "error", "errors": [code]}))
    raise SystemExit(2)

try:
    found = subprocess.run([SETTINGS["git"], "-c", "core.fsmonitor=false", "rev-parse", "--show-toplevel"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if found.returncode:
        stop("hook-repository-unavailable")
    root = pathlib.Path(found.stdout.decode().strip()).resolve()
    guard = pathlib.Path(SETTINGS["guard"])
    if not guard.is_absolute():
        guard = root / guard
    code = guard.read_bytes()
    if hashlib.sha256(code).hexdigest() != SETTINGS["guard_sha256"]:
        stop("hook-guard-digest-mismatch")
except (OSError, UnicodeError, ValueError):
    stop("hook-guard-unavailable")

sys.argv = [str(guard), "--repo", str(root), "--mode", "staged",
            "--gitleaks", SETTINGS["scanner"], "--expected-version", SETTINGS["version"]]
if SETTINGS["review_source"] != "none":
    flag = "--external-review-manifest" if SETTINGS["review_source"] == "external" else "--review-manifest"
    sys.argv += [flag, SETTINGS["review_manifest"], "--trusted-review-sha256", SETTINGS["review_sha256"]]
# Execute exactly the bytes whose digest was checked, eliminating a reread race.
exec(compile(code, str(guard), "exec"), {"__name__": "__main__", "__file__": str(guard)})
'''.replace("SETTINGS_LITERAL", repr(encoded))
    # The metadata is inert and permits exact reconstruction when an owner supplies
    # a previously recorded hook digest for an intentional upgrade.
    return ("#!/bin/sh\n" + HOOK_HEADER + "\n# settings: " + encoded + "\n"
            + "exec " + shlex.quote(settings["python"]) + " -I - <<'CREDENTIAL_GUARD_LOCAL_BOOTSTRAP'\n"
            + bootstrap.replace("SETTINGS = " + repr(encoded), "SETTINGS = json.loads(" + repr(encoded) + ")")
            + "CREDENTIAL_GUARD_LOCAL_BOOTSTRAP\n")


def legacy_hook_contents(scanner):
    return ('#!/bin/sh\n'
            '# Local offline credential guard. No network, upload, or deployment.\n'
            'ROOT=$(git rev-parse --show-toplevel) || exit 2\n'
            'exec python3 "$ROOT/scripts/security/credential_guard.py" '
            '--repo "$ROOT" --mode staged --gitleaks ' + shlex.quote(scanner) +
            ' --expected-version ' + shlex.quote(EXPECTED_VERSION) + '\n')


def recognized_generated_hook(contents):
    """Require an exact generated body, never a prefix/comment-only claim."""
    try:
        lines = contents.splitlines()
        if len(lines) == 4:
            words = shlex.split(lines[3])
            if len(words) == 11 and contents == legacy_hook_contents(words[8]):
                return True
        if len(lines) > 3 and lines[1] == HOOK_HEADER and lines[2].startswith("# settings: "):
            settings = json.loads(lines[2][12:])
            required = {"schema", "guard", "guard_sha256", "git", "python", "scanner", "version",
                        "review_source", "review_manifest", "review_sha256"}
            if (isinstance(settings, dict) and set(settings) == required and settings["schema"] == 2
                    and settings["review_source"] in {"none", "index", "external"}
                    and all(isinstance(v, str) for k, v in settings.items() if k != "schema")
                    and contents == hook_contents(settings)):
                return True
    except (ValueError, IndexError, KeyError, TypeError):
        pass
    return False


def install(repo, scanner, guard_path=None, review_manifest=None, trusted_review_sha256=None,
            external_review_manifest=None, upgrade_from_hook_sha256=None):
    repo = Path(repo).resolve()
    root = Path(git(repo, "rev-parse", "--show-toplevel").stdout.decode().strip()).resolve()
    guard = Path(guard_path).resolve() if guard_path else root / "scripts/security/credential_guard.py"
    if not guard.is_file():
        raise GuardError("guard-not-present")
    if guard_path and not Path(guard_path).is_absolute():
        raise GuardError("external-guard-path-must-be-absolute")
    configured = git(root, "config", "--path", "--get", "core.hooksPath", check=False)
    if configured.returncode == 0 and configured.stdout.strip():
        raise GuardError("custom-hooks-path-not-overwritten")
    git_dir = Path(git(root, "rev-parse", "--absolute-git-dir").stdout.decode().strip()).resolve()
    common = Path(git(root, "rev-parse", "--git-common-dir").stdout.decode().strip())
    if not common.is_absolute():
        common = root / common
    if git_dir != common.resolve():
        raise GuardError("linked-worktree-shared-hooks-not-modified")
    if not git_dir.is_relative_to(root):
        raise GuardError("external-git-directory-not-modified")
    executable = shutil.which(scanner)
    if not executable:
        raise GuardError("gitleaks-not-installed")
    executable = str(Path(executable).resolve())
    version = command([executable, "version"])
    observed = re.search(rb"(?<!\d)v?(\d+\.\d+\.\d+)(?!\d)", version.stdout)
    if version.returncode or not observed or observed.group(1).decode() != EXPECTED_VERSION:
        raise GuardError("gitleaks-version-mismatch")
    load_reviews(root, "staged", review_manifest, trusted_review_sha256, external_review_manifest)
    hooks = Path(git(root, "rev-parse", "--git-path", "hooks").stdout.decode().strip())
    if not hooks.is_absolute():
        hooks = root / hooks
    if not hooks.resolve().is_relative_to(git_dir):
        raise GuardError("external-hooks-directory-not-modified")
    settings = {"schema": 2, "guard": str(guard) if guard_path else "scripts/security/credential_guard.py",
                "guard_sha256": hashlib.sha256(guard.read_bytes()).hexdigest(),
                "python": str(Path(sys.executable).resolve()), "git": str(Path(shutil.which("git")).resolve()),
                "scanner": executable, "version": EXPECTED_VERSION,
                "review_source": "external" if external_review_manifest else "index" if review_manifest else "none",
                "review_manifest": str(external_review_manifest or review_manifest or ""),
                "review_sha256": trusted_review_sha256 or ""}
    contents = hook_contents(settings)
    encoded = contents.encode()
    receipt = {"status": "installed", "scope": "local-repository", "hook_schema": 2,
               "hook_sha256": hashlib.sha256(encoded).hexdigest(), "guard_sha256": settings["guard_sha256"],
               "external_guard": bool(guard_path), "review_manifest_sha256": trusted_review_sha256 or None}
    hooks.mkdir(parents=True, exist_ok=True)
    hook = hooks / "pre-commit"
    if hook.exists() or hook.is_symlink():
        if hook.is_symlink() or not hook.is_file():
            raise GuardError("existing-hook-not-overwritten")
        previous = hook.read_bytes()
        if previous == encoded:
            return dict(receipt, status="already-installed")
        previous_digest = hashlib.sha256(previous).hexdigest()
        if (not upgrade_from_hook_sha256 or previous_digest != upgrade_from_hook_sha256
                or not recognized_generated_hook(previous.decode("utf-8"))):
            raise GuardError("existing-hook-not-overwritten")
        # The explicit digest must come from a prior trusted installation receipt.
        # Preserve the previous bytes for local rollback; never overwrite a backup.
        backup = hooks / ("pre-commit.credential-guard-" + previous_digest + ".bak")
        if backup.exists():
            if backup.is_symlink() or backup.read_bytes() != previous:
                raise GuardError("hook-backup-conflict")
        else:
            with backup.open("xb") as stream:
                stream.write(previous)
            backup.chmod(0o600)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(prefix=".credential-guard-hook-", dir=hooks, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(encoded)
            temporary.chmod(0o700)
            if hook.is_symlink() or hashlib.sha256(hook.read_bytes()).hexdigest() != previous_digest:
                raise GuardError("hook-changed-during-upgrade")
            os.replace(temporary, hook)
        finally:
            if temporary and temporary.exists():
                temporary.unlink()
        return dict(receipt, status="upgraded", previous_hook_sha256=previous_digest)
    if upgrade_from_hook_sha256:
        raise GuardError("prior-hook-not-present")
    with hook.open("xb") as stream:
        stream.write(encoded)
    hook.chmod(0o700)
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--gitleaks", default="gitleaks")
    parser.add_argument("--guard", help="Absolute stable guard executable; its bytes are pinned in this hook")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--review-manifest", help="Tracked relative review manifest")
    group.add_argument("--external-review-manifest", help="Absolute externally managed review manifest")
    parser.add_argument("--trusted-review-sha256", help="Independently approved manifest digest")
    parser.add_argument("--upgrade-from-hook-sha256", help="Trusted prior hook digest; recognized guard hooks only")
    args = parser.parse_args()
    try:
        output = install(args.repo, args.gitleaks, args.guard, args.review_manifest, args.trusted_review_sha256,
                         args.external_review_manifest, args.upgrade_from_hook_sha256)
        code = 0
    except GuardError as error:
        output = {"status": "error", "error": str(error)}
        code = 2
    except (OSError, ValueError):
        output = {"status": "error", "error": "local-install-error"}
        code = 2
    print(json.dumps(output))
    return code


if __name__ == "__main__":
    sys.exit(main())
