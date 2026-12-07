# ADR 0015: A CI Site Contract Between the Repository and Its Runners

## Status

Accepted (2026-10-06).  Proposed 2026-10-05.  The pull requests open
when it was proposed have merged: #57 (2026-10-09), #56 (2026-10-13),
and #55 (2026-11-30).
Context and Remediation reworded for publication, 2026-11-29; the
Decision is unchanged in substance.

## Context

This repository is public, and so is everything its CI produces:
workflow files, comments, commit messages, pull request text, and
the GitHub Actions logs of every run.  The builds themselves run on
self-hosted runners.

Over time the repository has absorbed details of that private
infrastructure:

- **Names and layout.**  Workflows name the runner groups, the
  registry endpoint, where the device lease is kept, and the runner's
  volume layout.
- **Operational history in comments.**  Comments record operational
  history.
- **Security posture in comments and commit messages.**  Security
  comments say what was weak before the change.
- **Documentation.**  `docs/TOOLING.md` and `AGENTS.md` describe the
  runner groups by name.
- **Logs.**  Every job prints its environment, so site values appear
  in public logs whether or not the source names them.

None of this is a credential.  But together they describe the site's
topology to anyone who reads the repository, they couple the build to
one site's naming, and every infrastructure change (renaming a runner
group, moving a volume) becomes a change to this public repository.

Threat model: a reader of the public repository should learn what a
LamaDist CI site must provide, not how this one is built or where it
is weak.

| Severity | What | Examples |
| --- | --- | --- |
| Critical | Anything that grants access | credentials, keys, tokens |
| High | Where to aim | addresses or hostnames of private machines; a named weakness of a live system |
| Medium | Topology | runner, namespace, volume, and registry names; ports; mount paths; security-profile details |
| Low | Generic layout | that a cache exists; that runners are self-hosted |

A named weakness counts as high even without an address: "service X
accepts Y" tells an attacker what to try first once inside.

## Options

1. **Status quo, plus care.**  Keep site details in the workflows and
   avoid adding more.  Costs nothing now; the coupling and the
   existing exposure remain, and nothing stops the next leak.
2. **Move values into repository variables.**  Replace literals with
   `${{ vars.* }}`.  Removes names from the source but not from the
   logs, since variables print in clear text, and leaves the
   repository's shape (which roles exist, which paths it expects)
   undocumented.
3. **A site contract.**  The repository defines CI roles, fixed
   in-container paths, and named inputs, and documents them.  The
   private operator repository binds them to real infrastructure.
   Values that are site-specific but harmless travel as variables;
   values that should not appear in logs travel as secrets, which
   GitHub masks.

## Decision

Option 3, with a guard against regression.

1. **Roles, not resources.**  Jobs run on role labels:
   `lamadist-container` (builds and pushes the builder image),
   `lamadist-yocto` (BitBake builds and QEMU validation), and
   `lamadist-device` (jobs that reach the hardware test device).  A
   site provides runners carrying those labels, however it
   implements them.  Device jobs get their own role because only
   their runners hold the device lease permission and the device
   access keys; a `lamadist-yocto` runner has neither.
2. **Fixed in-container paths.**  A site mounts persistent storage at
   `/cache/sstate`, `/cache/downloads`, and `/cache/buildstats`
   inside the job container.  Workflows use only those paths and the
   runner-provided workspace; they never reference the runner's
   internal work tree.
3. **Named inputs.**

   | Input | Kind | Required | Purpose |
   | --- | --- | --- | --- |
   | `LAMADIST_BUILDER_IMAGE` | variable | yes | Builder image reference for job containers |
   | `LAMADIST_REGISTRY` | secret | for image pushes | Registry the builder image is pushed to |
   | `LAMADIST_REGISTRY_USER`, `LAMADIST_REGISTRY_PASSWORD` | secret | for image pushes | Push credential (main-branch environment only) |
   | `LAMADIST_ICECC_SCHEDULER` | secret | with `--icecc` | Distributed-compile scheduler |
   | `LAMADIST_PUBLISH_MIRRORS`, `_USER`, `_PASSWORD` | secret | when publishing | Cache mirrors |
   | `LAMADIST_DEVICE_LEASE_NAMESPACE`, `LAMADIST_DEVICE_LEASE_NAME` | secret | for device validation | Where the device lease lives; must match where the site grants the lease permission |
   | `LAMADIST_DEVICE_HOST`, `_PORT`, `_USER` | secret | for device validation | How device jobs reach the test device |

   A job container image cannot come from a secret (GitHub does not
   expose secrets to `jobs.<id>.container`), so the image reference
   is a variable and its registry name appears in logs.  Sites should
   give that registry a generic name.
4. **Resource floors, stated generically.**  The contract states what
   a role needs, from measurements: for example, a cold x86_64 build
   with `rm_work` needs about 60 GiB of work and cache disk and a
   10 GiB memory limit at 8 CPUs.  Incident history and run IDs stay
   out of the repository.
5. **A security profile.**  `lamadist-yocto` jobs must work as a
   non-root user with all capabilities dropped and no privilege
   escalation, and must allow unprivileged user namespaces (BitBake
   isolates task networking with them; CI fails if it cannot).  The
   user-namespace allowance is a host setting, so a site guarantees
   it rather than declaring it in a job manifest.
6. **The contract is documented** in `docs/CI-SITE.md`, which replaces
   the runner description in `docs/TOOLING.md`.
7. **Comment and text rule.**  Comments, commit messages, and pull
   request text state requirements and constraints ("the job's
   memory limit").  They never state site facts, incidents, or what a
   change protects against on this site: not which runner profile
   allows escalation, which service accepts what, or what a host's
   settings are.  Security rationale, measurements, and incident
   detail live in the operator's private records; the public text says
   what the code requires.
8. **A guard.**  A pre-commit step and a commit-message check reject
   tracked text matching a denylist of site terms.  The denylist is an
   untracked local file, so the list itself is never published.  The
   same check runs on pull request bodies before they are submitted.
9. **Quieter logs.**  Site values do not go in the workflow-level
   `env:` block, which every step prints; they are scoped to the
   steps that use them, and secret-backed values are masked.
   Masking hides only the exact secret string: tools that resolve it
   (BitBake, iceccd, rclone) may still log an address or a short
   name derived from it, so builds keep that output out of the job
   log where they can.  Runner and step debug logging stays off: it
   prints runner and container names, image paths, and secret names,
   and a debug re-run publishes that log like any other.

## Remediation

### Open pull requests

The pull requests open when this ADR was proposed (#55, #56, and #57)
have merged.

### Main and public logs

Main moves to the contract in one cutover pull request; merged
history is not rewritten.

- **Workflows:** runner labels, the builder image, the registry, and
  cache paths move to the contract; site values leave the
  workflow-level `env:` block.
- **Comments:** sizing and incident comments become constraints,
  without run IDs or incidents.
- **Device scripts:** the device lease's location loses its built-in
  default.
- **Docs:** `docs/CI-SITE.md` is new; the runner sections of
  `docs/TOOLING.md` and `AGENTS.md` point to it.
- **Logs:** debug re-runs are not used on this repository.

Cutover order:

1. The denylist guard, as its own pull request.
2. The contract cutover: the workflow pull request and the operator's
   binding in one window, with the job queue empty.

## Consequences

- The workflows stop changing when the site changes; the operator
  repository carries the binding.
- Cutover is coordinated and hard: runner labels, mount paths, and
  variables change in the same window as the workflows, with the job
  queue empty.  A runner answers to one label, so jobs queued under
  an old label at that moment never run and must be re-run.
- Another site (a contributor's own runners, a hosted service)
  becomes possible from the documentation alone.
- Security work becomes slower to explain in public: the rationale
  for a hardening change lives in the operator's private records, and
  the public commit says what the code now requires.
- Public history is not rewritten.  Merged commits, past pull request
  text, and existing logs stay as they are.
- The guard is only as good as its denylist; it complements review,
  it does not replace it.

<!-- markdownlint-configure-file { "MD013": { "tables": false } } -->
