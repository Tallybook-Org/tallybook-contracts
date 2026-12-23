# The merge gate

Every pull request into `main`, from anyone, has to pass the same five
checks. The first four are listed in
`.github/merge-gate.json`; the fifth is the
gate itself.

| Check | What it proves |
|---|---|
| `malware-audit` | The lines the pull request adds carry none of the Stellar Wave campaign's known tricks or the broader classes `scripts/audit-pr-malware.py` looks for (credential and wallet theft, reverse shells, persistence, obfuscation, dependency redirection). |
| `clamav-scan` | ClamAV finds no known malware in any tracked file. |
| `ci` | `cargo fmt`, the wasm build, the README-against-compiled-interface check, clippy, the full test suite and the deploy fee summary test pass. |
| `gate-selftest` | The gate keeps its own promises (`scripts/test_merge_gate.py`), and `merge-gate.json` names only checks that CI produces. |
| `auto-merge` | A maintainer approved the pull request's latest commit, and the four checks above are green on it. |

`auto-merge` is set by `scripts/merge_gate.py`,
which `.github/workflows/merge-gate.yml` runs from
`main`. It never checks out or runs a pull request's own code, so a pull
request cannot change how it is judged.

## How a pull request gets merged

1. The contributor opens the pull request. `auto-merge` shows as pending:
   "Waiting for @ciscokwiz to approve &lt;commit&gt;".
2. A maintainer approves **the latest commit**, in one of three ways:
   - **Files changed → Review changes → Approve → Submit review**.
   - A comment that is just `/approve`. It covers the commit that was
     latest when you posted it, so post it after the last push. If the gate
     has not yet marked that push as waiting, post it again.
   - `/approve <first 7 characters of the latest commit>`, which names the
     commit outright.

   A comment is the way to approve a pull request opened from the
   maintainer's own account, which GitHub does not let its author approve.
   Only a listed maintainer who has the admin or maintain role on the
   repository counts.
3. Once the other four checks are green on that commit, the gate sets
   `auto-merge` to green and merges with a merge commit, pinned to the
   approved commit. A comment approval is picked up at once, a review within
   about 10 minutes.

A push after the approval needs a new approval. A maintainer's "Request
changes" review blocks the merge until they approve.

The gate never merges a pull request that changes `.github/workflows/`,
because GitHub does not let the Actions token write workflow files. When
such a pull request is approved and green, `auto-merge` says so and a
maintainer merges it by hand. The same goes for changes to the gate's own
script and tests, and to the malware audit, which the gate flags as CI or
security files.

## Turning it on

Branch protection on `main` today requires `malware-audit` and `ci`. Once this gate is on `main` and has run once
(a status shows in the check picker only after it has been reported), the
owner adds `clamav-scan`, `gate-selftest` and `auto-merge` to the required
checks. Keep "Require branches to be up to date before merging" on.
