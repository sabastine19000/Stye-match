# Credential protection setup — Stye-match

Source identity: `sabastine19000/Stye-match`. The security changes were prepared from `86c68944201448ee10fde63b1ca63e5276913acb`.

This security branch contains local scanning and ignore rules. It does not
enable server-side push protection or change the default source branch. No
publication, application build, hosted CI, or deployment is part of setup.

## Trusted package and review pins

The guard SHA-256 is `0240da74b98adcdc8c7af20ca57da9eef8c306467bd9a8093d1e00c0c3e12081`.

The installer SHA-256 is `b780911570936f39c5786be9d606d06fbef7835d3212f19a97ee9ffca4311b2a`.

The exact approved `scripts/security/reviewed-findings.json` SHA-256 is
`f65b36057b1b48860873c56c97f6046b80cf16dc34546a0bea00932fee4e5ab2`. Treat this recorded digest as an independently reviewed pin;
do not replace it with a digest computed from newly changed findings.

## Install the local commit hook

Use Python 3, Git, and the free Gitleaks **8.30.1** executable, verified against
the official release checksums. From this repository root, replace the scanner
path below with the location of that executable and run:

```sh
python3 scripts/security/install_precommit.py --repo . --gitleaks /absolute/path/to/gitleaks --review-manifest scripts/security/reviewed-findings.json --trusted-review-sha256 f65b36057b1b48860873c56c97f6046b80cf16dc34546a0bea00932fee4e5ab2
```

This installs a hook only in the current local Git checkout. A new clone needs
its own installation. The hook pins the exact guard code and the reviewed
manifest. Existing unrelated hooks are not overwritten. See `README.md` for
supported upgrades, linked worktrees, manual scans, and troubleshooting.

The hook scans the complete Git index. It fails closed when a scan cannot
complete, a sensitive filename is staged, or an unreviewed finding appears.
Review exceptions bind an exact path, rule, line, and complete file SHA-256;
history entries also bind the original commit. Changing approved file content
requires fresh review. Private keys and sensitive filenames cannot be excepted.

`credential-ignore-patterns.txt` is the byte-identical common pattern reference;
the patterns are also applied to the repository's relevant `.gitignore` files.
Ignore rules do not remove already tracked content or clean Git history.

## Scope of existing evidence

This source-only rollout scanned the exact current remote tree plus the
security additions in the staged index and tracked worktree. The local copy
has an unborn index rather than fabricated historical commits. The separate
December 7 audit contains the historical scan evidence; this empty review
manifest does not suppress historical findings. Reviewed findings
remain visible in reports, separately from unresolved findings. Passing a
local scan does not establish credential validity, cover remote branches that
were not fetched, or prove that an application never stores sensitive runtime
data. No provider credential-validity calls were made.
