<!-- SPDX-License-Identifier: Apache-2.0 -->
# LamaDist Tooling Guide

This document describes the tools required for LamaDist development, how to set up your environment, and how to use the build system.

## Table of Contents

- [Overview](#overview)
- [Required Tools](#required-tools)
- [Developer Environment Setup](#developer-environment-setup)
- [mise Task Reference](#mise-task-reference)
- [GitHub Actions CI](#github-actions-ci)
- [Container Python Dependencies](#container-python-dependencies)
- [KAS Configuration](#kas-configuration)
- [Troubleshooting](#troubleshooting)

---

## Overview

LamaDist uses a containerized build approach to ensure reproducible builds across different development environments. The core tools are:

- **mise**: Single CLI entrypoint — polyglot tool/runtime manager and task runner ([mise.jdx.dev](https://mise.jdx.dev/))
- **podman** (preferred) or Docker: Provides the isolated, reproducible KAS build container
- **KAS**: Declarative Yocto/OE project setup and build tool (runs inside the container)
- **uv** + `pyproject.toml`: Python dependency management inside the container
- **GitVersion**: Automatic semantic versioning

Host developers only need **`mise`**, **`podman`** (or Docker), and **`git`**. No Python, venv, or Make is required on the host — mise manages any needed tools.

---

## Required Tools

### Host System Requirements

**Operating System**: Linux (Ubuntu 22.04 LTS recommended) or WSL2

**Minimum Hardware**:
- CPU: 4+ cores (8+ recommended)
- RAM: 8 GB minimum (16+ GB recommended)
- Disk: 100+ GB free space (SSD strongly recommended)
- Internet: For downloading sources and dependencies

### Core Tools

#### 1. mise

**Purpose**: Polyglot tool manager and task runner — single CLI entrypoint for all development tasks

**Installation**: See the [mise Getting Started guide](https://mise.jdx.dev/getting-started.html) for the latest instructions.

```bash
# Install mise (one-liner)
curl https://mise.run | sh

# Add mise to your shell (follow the output instructions, e.g. for bash):
echo 'eval "$(~/.local/bin/mise activate bash)"' >> ~/.bashrc
source ~/.bashrc

# Verify installation
mise --version
```

#### 2. podman (preferred) or Docker

**Purpose**: Run the KAS build container for reproducible Yocto builds

**podman Installation (Ubuntu/Debian)**:
```bash
sudo apt-get update
sudo apt-get install -y podman

# Verify installation
podman --version
```

**Docker Alternative**: Docker 20.10+ with BuildKit is also supported. See [Docker documentation](https://docs.docker.com/) for installation.

#### 3. Git

**Required Version**: 2.25+

**Installation**:
```bash
sudo apt-get install -y git

# Configure Git (replace with your information)
git config --global user.name "Your Name"
git config --global user.email "your.email@example.com"
```

### Optional Tools

#### GitVersion

**Purpose**: Automatic semantic versioning from Git history

```bash
# GitVersion runs in a container, no local installation needed
mise run info
```

#### Development Tools

For enhanced development experience:

```bash
# Code editors
sudo snap install code --classic  # VS Code

# Useful utilities
sudo apt-get install -y \
  vim \
  tmux \
  htop \
  tree \
  jq
```

---

## Developer Environment Setup

### Quick Start

```bash
# Clone the repository
git clone https://github.com/LamaGrid/lamadist.git
cd lamadist

# Trust the mise config (required for MISE_PARANOID=1 users)
mise trust

# Install tools (mise manages everything)
mise install

# Build image (2-6 hours on first build)
mise run build --bsp x86_64

# Images will be in: deploy/images/intel/
```

### Detailed Setup

#### Environment Variables

LamaDist uses environment variables for build configuration:

**.kas.env**: Environment variables passed to KAS container
- See `.kas.env` file for available variables
- Contains container/CI environment passthrough

**.kas.env.local**: Local overrides (not committed to git)
```bash
# Create local environment overrides
cat > .kas.env.local << 'EOF'
# Example: Set download directory
DL_DIR=/path/to/shared/downloads

# Example: Set shared state mirror
SSTATE_MIRRORS=file://.* http://my-sstate-server/PATH;downloadfilename=PATH

# Example: Limit CPU usage
BB_NUMBER_THREADS=4
PARALLEL_MAKE=-j 4
EOF
```

#### Build Cache Configuration

**Shared State Cache**: Cache of built packages
```bash
# Default location: .cache/sstate/
# Override with environment variable
export LAMADIST_HOST_SSTATE_DIR=/path/to/sstate
```

**Download Directory**: Source tarballs
```bash
# Set in .kas.env.local
DL_DIR=/path/to/downloads
```

### Build Output Locations

After a successful build:

```
build/
├── downloads/              # Source tarballs
├── tmp/
│   └── work/               # Build work directories
├── buildhistory/           # Build history tracking
└── buildstats/             # Build statistics

deploy/                     # DEPLOY_DIR, redirected out of build/
├── images/                 # Final images
├── rpm/                    # RPM packages
└── licenses/               # License manifests
```

**Image files**:
- `deploy/images/<machine>/`
  - `*.wic.xz`: Compressed disk image (release builds; debug builds
    produce uncompressed `*.wic`, QA builds `*.wic.zst`)
  - `*.ext4`: Root filesystem
  - `*.manifest`: Package list
  - `*.rootfs.json`: SPDX SBOM

---

## mise Task Reference

mise is the single CLI entrypoint for all LamaDist development tasks. Tasks are
defined as file tasks in `.mise/tasks/` and use [`usage`](https://usage.jdx.dev/)
specs for shell autocompletion of flags and arguments.

### Build Tasks

| Task | Description |
|------|-------------|
| `mise run build --bsp <bsp>` | Build images for specified BSP (default: x86_64) |
| `mise run build --bsp <bsp> --ci` | Build in CI mode (force checkout, no debug) |
| `mise run build --bsp <bsp> --qa` | QA mode: zstd compression for faster QA/PR builds |
| `mise run build --bsp <bsp> --release` | Release mode: machine-default xz compression, CVE checks |
| `mise run build --bsp <bsp> --include-scans` | Enable security scans (CVE manifest generation) |
| `mise run container:builder:build` | Build the KAS build container image |
| `mise run container:builder:build --ci` | Build container with podman; push when the registry credential is set (for CI) |

**Available BSPs**: `x86_64`, `qemuarm64`, `orin-nx`, `rk1`, `soquartz`

`qemuarm64` is the emulated aarch64 target (`qemuarm64-lamadist`): the
same OS stack as the boards on QEMU's `virt` machine under AAVMF, so the
ARM port has a boot gate without hardware.  It is not a board image.

**Examples**:
```bash
mise run build --bsp x86_64    # Build x86_64
mise run build --bsp rk1       # Build for RK1
mise run build --bsp x86_64 --ci  # CI-style build
mise run container:builder:build             # Rebuild container
```

### Validation & Testing Tasks

| Task | Description |
|------|-------------|
| `mise run check --bsp <bsp>` | Run static analysis, the layer unit tests (not in `--ci`), and validate KAS configuration |
| `mise run test --bsp <bsp>` | Validate build artifacts exist and are well-formed |
| `mise run vm --bsp <bsp>` | Boot test build artifacts with QEMU (`x86_64`, `qemuarm64`) |
| `mise run vm --bsp qemuarm64 --cpu <model> --smp <spec> --mem <MiB>` | Shape the `virt` machine's CPU model, core layout, and memory (no board firmware or peripherals) |
| `mise run vm --bsp <bsp> --no-tpm` | Boot with no TPM at all, reproducing a TPM-less or not-yet-ready first boot |
| `mise run ovmf-vars --bsp <bsp>` | Build the enrolled Secure Boot vars artifact (`x86_64`, `qemuarm64`) that `vm -S` boots; `--ci` runs virt-fw-vars directly inside the builder container |
| `mise run vm --bsp <bsp> --ci -S --tamper-uki` | Negative Secure Boot test: boot a scratch copy with a corrupted UKI and pass only when the firmware refuses it |

All validation and testing tasks accept the `--ci` flag for non-interactive
operation in CI environments.

The `qemuarm64` guest runs under TCG on an x86 host, roughly at real
time, so its login smoke gets a 900 s budget (`mise run test` sets it).
`--cpu`, `--smp`, and `--mem` change only the CPU model, core layout,
and memory of the `virt` machine; no board firmware or peripherals are
emulated, so a green run proves the OS stack, not a board bring-up.
`--smp` is passed to QEMU verbatim, so `8,clusters=2,cores=4` hands the
guest an RK3588-shaped 4+4 cluster map (`clusters=` needs QEMU 7.0 or
later; the builder container's QEMU boots only the default shape), but
every core runs the one `--cpu` model: `virt` has no per-cluster CPU
type.  `virt` also boots
only the CPU models on its own allowlist (its rejection message lists
them); `cortex-a78ae` exists in QEMU 10.2.3 but is not on that list,
and `max` exposes every extension TCG implements.  The AAVMF firmware
files come from `aavmf_firmware` in `.mise/tasks/_lib.sh`, which both
`vm` and `ovmf-vars` share; `LAMADIST_AAVMF_CODE`, `LAMADIST_AAVMF_VARS`,
`LAMADIST_AAVMF_SB_CODE`, and `LAMADIST_AAVMF_SB_VARS` override its
search.

**Examples**:
```bash
mise run check --bsp x86_64     # Run linters, layer unit tests (not in --ci), and validate KAS config
mise run test --bsp x86_64     # Check build artifacts
mise run vm --bsp x86_64     # QEMU boot test
mise run test --bsp qemuarm64  # aarch64 artifacts + login smoke under AAVMF
mise run vm --bsp qemuarm64 --cpu cortex-a76 --smp 8,clusters=2,cores=4 --mem 8192 --headless   # RK3588-shaped virt machine
```

### Development Tasks

| Task | Description |
|------|-------------|
| `mise run kas --bsp <bsp>` | Interactive KAS shell for specified BSP |
| `mise run container:builder:shell` | Shell in container (without KAS) |
| `mise run inspect --bsp <bsp>` | Dump KAS configuration for specified BSP |
| `mise run agent:private-words <options>` | Check commits or pull request text for private words |

**Examples**:
```bash
# Start interactive KAS shell
mise run kas --bsp x86_64

# Dump configuration to review
mise run inspect --bsp x86_64
```

**In KAS shell**:
```bash
# You're in a BitBake environment
bitbake core-image-minimal          # Build an image
bitbake -c cleansstate <recipe>     # Clean a recipe
bitbake -e <recipe>                 # Show recipe environment
bitbake-layers show-layers          # List layers
bitbake-layers show-recipes         # List recipes
```

### Private Word Check

This repository is public.  The check keeps the words of a private site,
such as its host names, out of what a change adds: added lines, new file
names, commit messages, and pull request text.  It does not report text
that already stands in the repository, and a merge commit counts only for
what it adds itself.

The Git hooks run it on each commit.  jj runs no Git hooks, so check the
commits before each push, and check the title and the body of a pull
request before you submit it:

```bash
# Each commit in a range: its message, added lines, and new file names
mise run agent:private-words --require-words --range origin/main..HEAD

# A pull request body, from a file or from standard input
mise run agent:private-words --require-words --text /path/to/body.md
```

In a jj workspace, which is no Git checkout, add `--repo` with the path
of the main checkout, and give the range as commit IDs or bookmarks.

The commit-msg hook cannot see how Git will clean up a message.  Without
an editor (`git commit -m` or `-F`), it checks every line.  After an
editor, it leaves out the lines that start with `#`, and everything from
a scissors line on.  Git's default cleanup removes the `#` lines, but it
removes the text below a scissors line only with `--verbose` or
`--cleanup=scissors`.  So the hook can miss text that Git stores, for
example after `git commit -F FILE -e`, or with another `--cleanup` value.
With another comment character, it can also block a commit for a comment
of Git's own.  The range check reads the stored message, so it finds
every line that the hook misses before a push.

The check does not read the author and committer fields of a commit, or
the text of a signed tag inside a merge commit.  A range that holds no
commit is an error.

**The list** is an untracked file, so that the words are never published.
The check takes the first of these: the `--words` option, the
`LAMADIST_PRIVATE_WORDS` variable, and
`.local/share/lamadist/private-words.txt` in the main checkout.  Each line
holds one entry, and every entry matches in any letter case:

```text
# Blank lines and lines that start with "#" are skipped.
examplehost
re:example-node-\d+
```

A plain entry matches as a whole word, so `examplehost` matches in
`examplehost-1` but not in `examplehosts`.  An entry that starts with
`re:` is a Python regular expression.

**The output** names the place, the line number, and the line number of
the entry in the list.  It never shows the entry or the matched text, and
it withholds a file name that matches.

| Exit code | Meaning |
|------|-------------|
| 0 | No match, or no list and no `--require-words` (standard error says that the check was skipped) |
| 1 | At least one match |
| 2 | Wrong use, a Git error, a range without a commit, a bad expression, or a missing or empty list with `--require-words` |

### Cleanup Tasks

| Task | Description |
|------|-------------|
| `mise run clean` | Remove build output artifacts |
| `mise run clean:all` | Remove entire build directory (with confirmation) |
| `mise run clean:builder` | Remove container image |

**Examples**:
```bash
# Clean outputs only (keep sstate)
mise run clean

# Full clean (will prompt for confirmation)
mise run clean:all
```

### Utility Tasks

| Task | Description |
|------|-------------|
| `mise run info` | Show build version (via GitVersion) |
| `mise tasks` | List all available tasks (built into mise) |

**Examples**:
```bash
# Get version
mise run info

# List all tasks
mise tasks
```

---

## GitHub Actions CI

CI uses a multi-stage GitHub Actions workflow on ARC (Actions Runner Controller)
scaling sets. The workflow is defined in `.github/workflows/ci.yml`.

### Runner Sets

| Runner | Purpose |
|--------|---------|
| `container-build-set` | Build the KAS build container image |
| `yocto-runner-set` | Run Yocto/KAS builds (persistent workspace + sstate) |

The `build-container` job gets the registry push credential on pushes
to `main`.  Its steps are the checkout action (pinned by commit), the
container storage step, and the push step; it installs and runs no
mise.  The push step runs `.mise/lib/builder-ci.sh` with the image's
`/usr/bin/bash -p` (the run line starts with `exec`, so the step's
shell is replaced), under a shell line that reads no profile, rc file,
or `BASH_ENV`.  The script calls podman by absolute path, runs its
other tools through a pinned `PATH`, and logs in to the registry with
an auth file in a temporary directory that it removes when it exits.
The directory comes from `mktemp -d`, which reads `TMPDIR`, so it
follows the `TMPDIR` that the script inherits.  The job's text in
`.github/workflows/ci.yml` and the script's text hold these properties.
`tests/ci/test_build_container_job.py` parses the workflow with PyYAML,
a YAML 1.1 parser; GitHub's own parser may read some forms differently,
and the test cannot check that.  It fails on the characters U+0085,
U+2028, and U+2029 (YAML 1.1 reads them as line breaks and YAML 1.2
reads them as text), on a duplicate mapping key, and on more than one
YAML document.  It compares the `build-container` job's step names, in
order, its checkout step, and its push step with the values kept in the
test, and it ignores comments and key order.  It does not compare the
storage step, the job's other keys, or the rest of the workflow.  The
test needs PyYAML, which `tests/ci/requirements.txt` declares as a test
dependency with hashes (compiled from `tests/ci/requirements.in` with
`uv pip compile`, as for `tests/validate`).  The Checks workflow runs
it (see Checks Workflow below); no hook does.  To run it by hand, make a
virtual environment, install the requirements into it, and run pytest
with its Python:

```bash
uv venv .cache/ci-tests-venv
uv pip install --python .cache/ci-tests-venv/bin/python \
    --require-hashes -r tests/ci/requirements.txt
.cache/ci-tests-venv/bin/python -m pytest tests/ci
```

A site that runs this job must keep storage that outlives a job, or
that other jobs can write, from holding, at any time while this job
runs, a file that this job runs, reads as configuration, or pushes, and
that another job could have written or replaced.  For example, the
runner's cache of actions, the runner's temporary directory, the job's
home directory, podman's image store (its graph root and layer cache),
the workspace (including its `.git` directory), and any storage shared
between jobs may be such storage, depending on the site.  The builder's
base images (the `FROM` lines of `container/Dockerfile` and its `uv`
`COPY`) are pulled by tag, so the build runs third-party build code in
the same job as the login and push.  The script keeps the password out
of the build's environment, but its value is still in the script's own
memory, and in the process's initial environment block, while the build
runs.  The runner may also hold a copy for the step's life: in
Kubernetes hook mode, a step script under its temporary directory, and
briefly in the argv of the hook's `env` call (a job log from the site
shows that mode; the argv was not checked).  Whether the kernel's ptrace
rules let a build step reach the script's copy on the runner was not
checked.

### Workflow Stages

1. **Build Container** (`container-build-set`): Conditionally builds the
   KAS build container with `.mise/lib/builder-ci.sh` (podman by absolute
   path) when a file in `container/`, that script,
   `.mise/tasks/container/builder/build`, or `.github/workflows/ci.yml`
   has changed.  The job runs no mise, so `.mise.toml` sets nothing in
   it: the script takes the local image name from the workflow's
   `LAMADIST_CONTAINER_IMAGE`.  When the registry credential is set,
   pushes the image to the in-cluster OCI registry for downstream jobs
   to pull as their workspace container; pull request runs build without
   pushing.  `mise run container:builder:build --ci` runs the same
   script, so it needs `/usr/bin/bash` and `/usr/bin/podman`.
2. **Build x86_64** (`yocto-runner-set`): Uses the builder image from the
   registry as its workspace container and runs
   `mise run build --bsp x86_64 --ci`. Runs automatically on push to `main`
   and on pull requests.
3. **Build other targets** (`yocto-runner-set`): Same pattern for `rk1`,
   `soquartz`, and `orin-nx`, but only triggered via `workflow_dispatch`.

### Workspace Management

- **Sstate cache** (`/__w/_sstate`): Always preserved across builds.
- **Build directory**: Cleaned on merges to `main`; reused on PR builds.

### Checks Workflow

`.github/workflows/checks.yml` runs the static checks and the test
suites on pull requests to `main` and on pushes to `main`.  It needs a
GitHub-hosted Ubuntu runner and nothing from a site: no secret, no
variable, no environment, and a token that can only read the
repository.  The Checks job runs on a GitHub-hosted runner, so it uses
no site runner role and needs no site value.  A failed check or test
fails the job.

- **Static checks**: `hk check --all`, the first step of
  `mise run check`, with the tools that `mise.lock` pins.  The rest of
  that task (the KAS configuration dump) needs the builder image and
  does not run here.
- **Tests**: pytest under Python 3.14 in a virtual environment built
  from the hash-pinned `tests/validate/requirements.txt`, as the check
  task builds it.  The job runs `tests/container`, `tests/icecc`,
  `tests/layer`, `tests/repo`, `tests/sizing`, and the unit tests of
  `tests/validate` this way.  It leaves out the tests that need the kas BitBake
  checkout (the task isolation test that runs BitBake's own check, and
  `tests/sizing/test_sched.py`) and the live validation features, which
  need a QEMU or device target.  Under `CI`, the mirror end-to-end tests
  fail rather than skip without rclone, which mise installs.

- **Tests under Python 3.10**: `container/publish/publish.py` runs
  under the builder image's Python 3.10, so the job runs `tests/publish`,
  `tests/ci`, and `tests/workflow_lint` under 3.10, in a second virtual
  environment built from the hash-pinned
  `tests/ci/requirements-py310.txt`.  That file is compiled from
  `tests/ci/requirements.in` with `--python-version 3.10`.

### Publishing build cache objects

The x86_64 and qemuarm64 jobs carry two steps that fill the cache
mirrors; no build reads the mirrors yet.  `Publish snapshot` runs
before the build and records the cache objects that exist.  `Publish to
mirrors` runs after the build and the task isolation check, and copies
to the mirrors the sstate archives and downloads that appeared since
the snapshot, and the build's own buildstats.  Where jobs share the
caches, what appeared can include another job's objects.
It also includes the archives that setscene fetched from the upstream
sstate mirror into `SSTATE_DIR` during the build, and those are
published too, as intended: the mirrors are private caches for this
project's builds, and a complete mirror is the goal.  The docstring of
`container/publish/publish.py` holds the selection rules.  Only a 200
answer to a HEAD counts as present, so a mirror that answers 200 to
every HEAD gets no cache objects (it still gets this build's
buildstats, the usage list, and the manifest), and publish reports it
ok with 0 objects.  The usage list names the archives with an mtime at
or after the snapshot that a mirror's HEAD found or left unknown.  Of
the buildstats, only the directory named by this build's BUILDNAME goes.

A failed publish step does not fail the job.  Publish serves the
mirrors in list order under one deadline (`LAMADIST_PUBLISH_DEADLINE`,
30 minutes by default), shared out as it goes: each mirror's survey and
upload get a share of the time left, and a mirror that finishes early
passes its time on.  The CI steps pass no `LAMADIST_PUBLISH_DEADLINE`
through `env -i`, so CI runs with the default.  The shares bound a
mirror only in part: each socket operation of a status read or a HEAD
has a 10-second limit, not the whole exchange or a host name lookup, so
a mirror that sends a byte every few seconds can run past its share;
hashing the downloads for the manifest and summing the upload size run
without a deadline check; and each purge has up to 60 seconds outside
the deadline.  A HEAD that leaves its name unknown (no answer, or an
answer other than 200 or 404, a redirect included, which is not
followed) may be sent once more, and a mirror fails when three names in
a row stay unknown; any 200 or 404 starts that count again.  A cache
directory that cannot be listed, or a tree too deep to walk, fails the
snapshot step (exit 2) or the publish (`failed`), so an unreadable
directory never reads as empty.  When a mirror's share runs out before
its moves are done, publish tries to purge what it staged there (one
purge, 60 seconds), so a build whose upload overruns its share, such as
a cold build, publishes nothing to that mirror past the moves already
done.  That failure is intended: the mirror misses objects, rather than
the job running past the deadline.

The steps run the copy of `publish.py` baked into the builder image
(`/usr/local/lib/lamadist/publish.py`) under `env -i`, and hand it the
secrets on standard input, so no command line that the step itself
runs carries a secret.  A runner's own hook may still keep a step
script in a file, or put step values briefly in the argv of a command
of its own.

The steps are off until the `LAMADIST_PUBLISH_MIRRORS` secret lists a
mirror: with no list, neither step publishes.  Only a push to `main`
runs them: a pull request or dispatch run of the workflow as written
skips both.  Before the list is set, the repository and the site must
meet these conditions:

0. On a push to `main` with no list, both steps ran green and printed
   `publish: no mirrors configured, nothing to do`.  That run shows only
   that the baked script starts and prints the no-mirror line; it tests
   no snapshot, survey, or upload.
1. The secrets `LAMADIST_PUBLISH_MIRRORS` (space-separated
   `HOST:READ_PORT:WRITE_PORT` entries), `LAMADIST_PUBLISH_USER`, and
   `LAMADIST_PUBLISH_PASSWORD` exist.  The publishing jobs name no
   environment, so these are repository secrets.
2. Each mirror refuses anonymous writes, and refuses overwrites and
   deletes outside staging.  The moves' `--ignore-existing` is a check
   on the client side, so only the mirror can stop a second writer from
   replacing a published object.  Each mirror also expires stale
   `.inflight-*` staging trees, after an age of its choosing: a publish
   killed outright (SIGKILL), a failed purge, or an unreachable mirror
   leaves its tree.  Each mirror also refreshes its status file,
   `/.status/df.json`, at least every 2 minutes.
3. The transport to each mirror's write port is protected: the publish
   credential goes as HTTP Basic auth, over plain `http`.
4. The job's storage and image are out of other jobs' reach: tool
   storage (the mise store) and the runner's temporary directory
   (`RUNNER_TEMP`) per job; caches (sstate, downloads, buildstats) that
   fork jobs cannot write; and a builder image tag that only `main`'s
   container build can write, since the steps trust the tools in it.  A
   fork job that writes the tool storage or a cache can put code or
   objects next to the credential, and the mirrors inherit them.  The
   caches must also be per job.  A build that publishes compiles every
   object locally, and the mirrors must hold only locally compiled
   objects, while a pull request build may compile on icecc helpers.
   With shared caches, an object that a pull request build compiled on
   a helper and wrote while a main build ran is new to that build's
   snapshot, so that build publishes it; and a main build can build
   new objects from a sysroot that a pull request build compiled on a
   helper, so helper output reaches the mirrors inside them.  Shared
   caches also keep the mirrors short of complete: a main build offers
   only objects new since its own snapshot, so an object that a pull
   request build wrote first is not offered.

After the list is set, check the first publishing build: its snapshot
step must exit 0, and its report must show the verdict, and an object
count for each mirror.  A failing publish step leaves the job green, so
on later builds watch the publish steps' annotations.

tests/ci pins the cache path literals and the builder image reference
of the publishing jobs.  At the site-contract cutover, change them in
the workflow and in tests/ci in the same change.

---

## Container Python Dependencies

Inside the build container, Python dependencies are managed with **`uv`** and **`container/pyproject.toml`**:

```mermaid
flowchart LR
    pyproject["container/pyproject.toml"] -- "mise run container:builder:lock" --> reqs["container/requirements.txt"]
    reqs --> container["Container"]
```

- **`container/pyproject.toml`**: High-level Python dependency specifications (PEP 621)
- **`container/requirements.txt`**: Locked, compiled dependencies generated by `mise run container:builder:lock` and committed to the repo.
- The **host does NOT need Python** — all Python tooling runs inside the container

---

## Dependency Management

LamaDist uses a "Manifest + Lockfile" strategy to ensure reproducible builds for all dependencies.

| Ecosystem | Manifest | Lockfile | Update Task |
| :--- | :--- | :--- | :--- |
| **APT** (Container) | `container/packages.txt` | `container/packages.lock` | `mise run container:builder:lock` |
| **Python** (Container) | `container/pyproject.toml` | `container/requirements.txt` | `mise run container:builder:lock` |
| **Mise** (Tools) | `.mise.toml` | `mise.lock` | `mise lock` |

### Updating Dependencies

To update all dependencies to their latest allowed versions:

```bash
# Update lockfiles
mise run container:builder:lock
mise lock

# Rebuild container with new dependencies
mise run container:builder:build
```

### Build Enforcement

The build system (`mise run build`) automatically checks dependency freshness:

- **Warning**: If updates are available, a warning is printed.
- **Error**: If lockfiles are stale (>7 days old), the build fails.

---

## KAS Configuration

### KAS Overview

KAS (Setup tool for bitbake based projects) provides declarative configuration for Yocto builds.

**Benefits**:
- Reproducible builds
- Version-controlled configuration
- Easy composition of features
- No manual setup of `bblayers.conf` or `local.conf`

### Configuration Structure

```
kas/
├── main.kas.yml              # Base configuration
├── bsp/                      # BSP-specific configs
│   ├── x86_64.kas.yml
│   ├── orin-nx.kas.yml
│   ├── rk1.kas.yml
│   └── soquartz.kas.yml
├── extras/                   # Optional features
│   └── debug.kas.yml
└── installer.kas.yml         # Installer image config
```

### KAS Configuration Composition

KAS configs can be layered using `:` separator:

```bash
# Base + BSP
kas build main.kas.yml:bsp/x86_64.kas.yml

# Base + BSP + Debug
kas build main.kas.yml:bsp/x86_64.kas.yml:extras/debug.kas.yml

# Via mise (automatically includes debug)
mise run build --bsp x86_64
```

### Key KAS Configuration Elements

#### main.kas.yml

- Defines repositories (layers)
- Sets distribution (`lamadist`)
- Configures shared `local_conf_header` settings
- Specifies default branch (`wrynose`)

#### BSP configs (bsp/*.kas.yml)

- Set `machine` variable
- Add BSP-specific repositories
- Define build targets
- Add machine-specific `local_conf_header` settings

#### Extras (extras/*.kas.yml)

- Optional feature overlays
- Debug settings
- Development tools
- Testing configurations

### Customizing KAS Configuration

To add local customizations without modifying tracked files:

1. **Create local KAS config**:
   ```yaml
   # kas/local.kas.yml (add to .gitignore)
   header:
     version: 15

   local_conf_header:
     my_custom_config: |
       # Custom BitBake configuration
       BB_NUMBER_THREADS = "8"
       PARALLEL_MAKE = "-j 8"
   ```

2. **Use in builds**:
   ```bash
   # (The exact syntax will depend on mise task implementation)
   mise run kas --bsp x86_64
   kas build main.kas.yml:bsp/x86_64.kas.yml:kas/local.kas.yml
   ```

---

## Troubleshooting

### Common Issues and Solutions

#### Issue: podman permission denied

**Symptom**:
```
ERRO[0000] cannot find UID/GID for user ...
```

**Solution**:
```bash
# Ensure your user has a subuid/subgid mapping
grep $USER /etc/subuid || sudo usermod --add-subuids 100000-165535 $USER
grep $USER /etc/subgid || sudo usermod --add-subgids 100000-165535 $USER

# Reset podman storage if needed
podman system reset

# Verify
podman run --rm hello-world
```

#### Issue: KAS permission denied reading config files

**Symptom**:
```
PermissionError: [Errno 13] Permission denied: '/0/kas/main.kas.yml'
```

This occurs when rootless podman maps the host user's UID to a different UID
inside the container.  The build container runs as `builder` (UID 1000), and
without `--userns=keep-id` the mounted project files appear owned by a
different UID, making them unreadable.

LamaDist tasks pass `--userns=keep-id` to podman automatically, matching the
upstream `kas-container` behavior.  If you see this error, ensure you are
running the latest version of the tasks.

**Workaround** (if using a custom container command):
```bash
# For podman, always pass --userns=keep-id when mounting host volumes
podman run --userns=keep-id -v /my/project:/work ...
```

#### Issue: Docker permission denied (if using Docker)

**Symptom**:
```
docker: Got permission denied while trying to connect to the Docker daemon socket
```

**Solution**:
```bash
# Add user to docker group
sudo usermod -aG docker $USER

# Logout and login again, or:
newgrp docker

# Verify
docker ps
```

#### Issue: OCI permission denied with VirtualBox installed

**Symptom**:
```
Error: crun: creating `/dev/vboxusb/001/003`: openat2 `dev/vboxusb`: Permission denied: OCI permission denied
```

This occurs when a container bind-mounts the host `/dev` and VirtualBox USB
device nodes have restrictive permissions. LamaDist tasks do **not** mount
`/dev` (matching upstream kas-container behavior), so this should not happen.
If you see this error, ensure you are running the latest version of the
tasks.

**Workaround** (if using custom `--runtime-args`):
```bash
# Avoid mounting the entire /dev — use specific device mounts instead
# Bad:  -v /dev:/dev
# Good: --device /dev/loop-control (only when loop devices are needed)
```

#### Issue: mise install failures

**Symptom**:
```
mise ERROR tool not found or failed to install
```

**Solution**:
```bash
# Run mise doctor for diagnostics
mise doctor

# Clear mise cache and retry
mise cache clear
mise install

# Check mise version is up to date
mise self-update
```

#### Issue: BitBake server timeout

**Symptom**:
```
Timeout while waiting for a reply from the bitbake server (60s ...)
```

This occurs when BitBake's server process hangs during initialization. Common
causes inside a container:

- **Hash equivalence upstream unreachable** — if `BB_HASHSERVE_UPSTREAM` is
  set and the hostname cannot be resolved or the port is firewalled, DNS/TCP
  hangs block server startup for the full timeout period.
- **Insufficient memory** — BitBake needs several GB of RAM to parse recipes.
  Check `dmesg` or `journalctl` for OOM killer activity.
- **SSTATE_DIR mismatch** — if `local.conf` sets `SSTATE_DIR` to a path
  that is not writable, server initialization can fail silently.

**Solution**: Ensure the KAS configuration does **not** hardcode `SSTATE_DIR`
(the env var from the container mount should be used) and does not reference
unreachable external hash equivalence servers.

#### Issue: Out of disk space

**Symptom**:
```
ERROR: No space left on device
```

**Solution**:
```bash
# Check disk usage
df -h

# Clean old build artifacts
mise run clean

# Clean sstate cache (will cause full rebuild)
rm -rf .cache/sstate/

# Prune container images
podman system prune -a   # or: docker system prune -a
```

#### Issue: Build fails with hash mismatch

**Symptom**:
```
ERROR: Checksum mismatch!
```

**Solution**:
```bash
# Clear downloads and sstate
rm -rf build/downloads/<failing-package>*
rm -rf .cache/sstate/*<failing-package>*

# Retry build
mise run build --bsp x86_64
```

#### Issue: Container build fails

**Symptom**:
```
ERROR: failed to solve: failed to fetch...
```

**Solution**:
```bash
# Clear container build cache
podman system prune -a   # or: docker builder prune -a

# Rebuild container
mise run container:builder:build
```

#### Issue: KAS cannot find layer

**Symptom**:
```
ERROR: Layer 'meta-xxx' is not in the collection
```

**Solution**:
```bash
# Force checkout and rebuild all layers
mise run build --bsp x86_64

# Or manually in kas shell
mise run kas --bsp x86_64
bitbake-layers show-layers  # Verify all layers present
```

### Performance Optimization

#### Speed Up Builds

1. **Use SSD**: Store build directory on SSD
2. **Increase parallelism**:
   ```bash
   # In .kas.env.local
   BB_NUMBER_THREADS=<cpu_cores>
   PARALLEL_MAKE=-j <cpu_cores * 1.5>
   ```
3. **Use shared sstate cache**: Point to network sstate mirror
4. **Use shared download directory**: Reuse downloads across workspaces

#### Reduce Disk Usage

1. **Clean old builds regularly**: `mise run clean`
2. **Limit sstate cache size**: Use `sstate-cache-management` script
3. **Share downloads**: Use `DL_DIR` on separate partition

### Getting More Information

#### Check BitBake logs

```bash
# Main BitBake log
less build/tmp/log/cooker/<machine>/<timestamp>.log

# Task logs
less build/tmp/work/<arch>/<recipe>/<version>/temp/log.do_<task>.<pid>
```

#### Debug in KAS shell

```bash
# Enter KAS shell
mise run kas --bsp x86_64

# Run BitBake with debugging
bitbake -D core-image-minimal

# Show dependencies
bitbake -g core-image-minimal
```

---

## Additional Resources

### Documentation
- [Yocto Project Documentation](https://docs.yoctoproject.org/)
- [KAS Documentation](https://kas.readthedocs.io/)
- [BitBake User Manual](https://docs.yoctoproject.org/bitbake/)
- [mise Documentation](https://mise.jdx.dev/)

### Community
- [Yocto Project Mailing Lists](https://lists.yoctoproject.org/)
- [Yocto Project Discord](https://discord.gg/yocto)

### Tools
- [mise](https://mise.jdx.dev/)
- [podman Documentation](https://docs.podman.io/)
- [uv Documentation](https://docs.astral.sh/uv/)
- [GitVersion Documentation](https://gitversion.net/)
