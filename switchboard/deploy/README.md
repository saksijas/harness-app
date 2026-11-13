# Deploying Switchboard

How to run Switchboard on the Hetzner box (Debian or Ubuntu, systemd, Tailscale) with
worker isolation. Nothing here is applied automatically: run the steps as root, then
the verification checklist at the end. Paths in commands are relative to
`/opt/switchboard/app/switchboard` unless absolute.

## What isolation means here

<!-- fullaccess -->
**This guide is server mode** (`worker_user` set). Full-access mode (`full_access`, on by
default on macOS) applies only to a laptop, where build runs and validation run with no sandbox,
full network and your environment: see "Full-access mode" in
[README.md](../README.md#full-access-mode). On a server the key is ignored and everything
below holds; doctor prints `full_access ignored (server mode)` when it is set. On a laptop,
`restart_daemon` re-execs `switchboard serve` itself (no launchd step), and
`host_command` runs as the daemon user.
<!-- end fullaccess -->

- The daemon runs as `switchboard`. It owns the database (`/var/lib/switchboard`, 0700)
  and the API socket (`/run/switchboard/switchboard.sock`, 0600 in a 0700 directory).
- Every Claude CLI (workers and the orchestrator) runs as `sbworker`, started through
  `worker-cli` → `sudo` → `claude-worker`. `sbworker` reaches repos and worktrees
  through the `sbwork` group and nothing of the daemon's. The orchestrator's session
  runs in `/srv/switchboard/worktrees/_orchestrator` (`worktree_root/_orchestrator`).
- Bash commands of those sessions run in the Claude Code sandbox (bubblewrap on Linux,
  seatbelt on macOS), with `autoAllowBashIfSandboxed` off, so every command still needs
  the auto-allow list or your approval. Keep `sandbox.enabled: true`; set it to `false`
  only on a machine where the sandbox is unavailable (`switchboard doctor` then FAILs
  the `sandbox` check, on purpose).
- Every Codex app-server runs as its own user, `sbcodex`, started through
  `codex-worker-cli` → `sudo` → `codex-worker`. `sbcodex` is in `sbwork` (worktrees and
  the repos' `.git` work as for `sbworker`) and in no other shared group. Each runtime's
  account directories are 0700 to its own user, so Claude cannot read Codex credentials
  and Codex cannot read Claude's. See "Codex isolation" below.
- The bot token lives only in `/etc/switchboard/env`. The daemon removes it from its
  environment at startup, and sudo's `env_reset` drops everything that is not in the
  sudoers `env_keep` list, so no agent sees it.
- GitHub (M3c) is the daemon's alone. Its token sits in the daemon user's gh config
  dir (`gh_config_dir`, `/srv/switchboard/gh`, 0700, owned by `switchboard`), which
  `sbworker` and `sbcodex` cannot open and the Claude sandbox denies (`denyRead`).
  Every `GH_*` and `GITHUB_*` variable is scrubbed from both workers' environments,
  and only Core's own git calls (the clone; since M4 also the delivery's `ls-remote`,
  fetch and push) and Core's `gh pr` calls get the token, through `gh auth
  git-credential` and the pinned `GH_CONFIG_DIR`. Worker `git push` stays blocked.
- (M4) Validation commands of a delivery candidate run as `sbworker` through
  `check-worker-cli` → `sudo` → `check-worker`, inside bubblewrap: `/` read-only, the
  throwaway check checkout writable, a private `/tmp`, the accounts root, the gh dir,
  (M4L) the Linear key dir and the state dir masked by empty tmpfs mounts, no network
  at all (M4S: a command with `network: true` is refused at admission, by the
  validation step and by `check-worker` itself), and an environment the wrapper builds
  itself (sudo keeps nothing for it). See "Accepted risk: validation runs candidate
  code" below.
- (M4S) Every agent CLI on a server runs in its role's **network namespace**, whose only
  interface is `lo`: `sb-ro` for the planner, the reviewers, the stack reviewer, the
  orchestrator and account probes and logins; `sb-b-<alias>` for the builders of each
  repo with a `validation:` block. The only way out of a namespace is its own
  allowlisting proxy at `127.0.0.1:3128` (systemd creates the listening socket inside
  the namespace; the proxy runs outside as `sbproxy`). It tunnels `CONNECT host:443` to
  exact hostnames only: the model hosts for every namespace, plus the repo's
  `egress.hosts` for a builder namespace. No DNS, no other port, no IP literal, no
  private or tailnet address. A root launcher, `sb-netns-exec`, enters the namespace
  and drops to the worker user, and an nft rule drops anything a worker user sends
  from the host namespace. Only root widens an allowlist. See step 6d.
- The web UI (the dashboard under `/app/`, the API and the M1 pages) is reachable only
  through `tailscale serve`. Never use Funnel. Access is Tailscale only: every request
  must carry the `Tailscale-User-Login` header, which Serve adds, equal to
  `tailscale_login`, and state changes from another site are rejected (same-origin
  check). There is no other sign-in and no Web Push; Telegram is the notification
  channel. (`auth` and `push` in `switchboard.yaml` are unused; leave them commented
  out.)

### Accepted risk: workers can write the repo's `.git`

A worktree commit writes objects and refs into the main clone's `.git`, so the sandbox
allows writes there (`filesystem.allowWrite`) and the clone's `.git` is group-writable for
`sbwork`. A worker can therefore move refs, including the default branch, and edit the
metadata of sibling worktrees (other tasks' `sb/<task>` branches). That is an integrity
risk to your repo, accepted. What keeps it from becoming code execution as the daemon:

- Only `.git` is group-writable. `/srv/switchboard/repos` and each clone root are 2750
  (step 6), so `sbworker` cannot rename `.git` (or the whole clone) away and drop in a
  repository whose config defines a filter driver for the daemon's `git worktree add`
  to run. The main checkout's files are readable, not writable, for `sbwork`.
- `.git/config` and `.git/hooks` are made **immutable** (`chattr +i`, step 6). Group
  permissions alone do not protect them: `.git` itself must stay group-writable (gc,
  packed-refs), so without the immutable flag `sbworker` could rename `.git/config` away
  and write a new one (a filter driver would then run inside the daemon's own
  `git worktree add`) or swap `hooks/`.
- The sandbox denies writes to both paths (`filesystem.denyWrite`), and anything outside
  the sandbox still needs the auto-allow list or your approval.
- Daemon git calls set `GIT_CONFIG_NOSYSTEM=1`, so a system-wide filter (for example
  from `git lfs install --system`) cannot be triggered by a `.gitattributes` a worker
  commits.
- `switchboard doctor` checks all of this (`repo permissions`): no clone root or parent
  is group- or world-writable or owned by `sbworker` (an owner can chmod it back), and
  `.git/config` and `.git/hooks` are neither writable by group or others nor (on Linux)
  missing the immutable flag. It also fails a repo whose config enables
  `extensions.worktreeConfig` (workers can write each task's `config.worktree`), a
  planted `.git/commondir`, and `include.path` / `includeIf.*` entries in `.git/config`
  (the included file may be one workers can write: inline or remove them).
- (M4) Every daemon git call also sets `GIT_NO_REPLACE_OBJECTS=1` and
  `GIT_GRAFT_FILE=/dev/null`: a worker can write `.git/refs/replace/` and
  `.git/info/grafts`, and with them git would show a benign commit (or parent) where
  the real one is, so a review would see one thing while the push sends another.
  Delivery also refuses to freeze while `.git/shallow` exists (Switchboard never makes
  shallow clones), and its fetch, ls-remote and push read
  `<state_dir>/git/remote.gitconfig` (created empty, 0600) instead of the daemon user's
  `~/.gitconfig`, with `push.followTags`, submodule recursion and tags off.
- Every daemon git call passes `-c core.hooksPath=/dev/null -c core.fsmonitor=false`
  and runs with `GIT_DIR` and `GIT_COMMON_DIR` pinned to the repo's own `.git`. A worker
  could otherwise create `.git/commondir` pointing at a git dir it controls, whose config
  (a filter driver) git would run during the daemon's checkout. Because git's ref store
  still follows that file, the daemon also refuses to run any git command while
  `<repo>/.git/commondir` exists (a main repository never has one): creating and closing
  tasks then fail with a `commondir` error until you remove the file and review the repo.
- A read-only (plan/review) Claude run gets the same pin for its own git commands,
  which Switchboard may auto-allow (`git status`, `git diff`, ...): `GIT_DIR` is the
  task's `.git/worktrees/<task>`, `GIT_COMMON_DIR` the real `.git`, plus `GIT_WORK_TREE`,
  `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_OPTIONAL_LOCKS=0`,
  `GIT_PAGER=cat` and `GIT_CONFIG_COUNT`/`KEY_n`/`VALUE_n` forcing
  `core.fsmonitor=false`, `core.hooksPath=/dev/null`, `core.pager=cat` and (M4)
  `core.useReplaceRefs=false` and `core.commitGraph=false`, plus
  `GIT_NO_REPLACE_OBJECTS=1` and `GIT_GRAFT_FILE=/dev/null`. A build run of
  the same task could otherwise plant a git dir (a `core.fsmonitor` command) and point
  the task's `commondir` at it. The sudoers rule keeps these variables (section 4). If
  the pin cannot hold (a planted `.git/commondir`, or the repo enables
  `extensions.worktreeConfig`, whose `config.worktree` the worker can write), every git
  command of a read-only run goes to you instead. The pin also requires the task's
  `.git/worktrees/<task>/commondir` to read `../..` (or resolve to the real `.git`):
  git's ref store follows that file even with `GIT_COMMON_DIR` set (git 2.54), so a
  repointed one would make the task branch resolve to another commit. The dashboard's
  "files changed" query refuses (with a `commondir` error) in that case too.
- A build run gets a narrower pin (`GIT_DIR`, `GIT_COMMON_DIR`, `GIT_WORK_TREE` and
  `GIT_CONFIG_COUNT`/`KEY_n`/`VALUE_n` forcing `core.fsmonitor=false`,
  `core.hooksPath=/dev/null` and (M4) `core.useReplaceRefs=false` and
  `core.commitGraph=false`; the worker's global config stays, commits need `user.*`).
  The Claude CLI and the Codex app-server run `git status`/`git log` themselves at
  session start, outside the sandbox: without the pin a build command could repoint
  the worktree's `.git` file or the task's `commondir` at a planted `core.fsmonitor`
  and get it run on the next session. If the pin cannot hold (same conditions as
  above), the build run is refused and fails with `refused to start a build run: ...`;
  fix what it names and start it again. Consequences: repo hooks (`.git/hooks`,
  `core.hooksPath`) never run for agent commits, and an agent `git` command aimed at
  another repository (`git -C /elsewhere`, `git clone`) still uses the task's pin.
  Codex runs get the same pin as Claude runs of their capability; a read-only Codex run
  whose pin cannot hold is refused too (Codex has no per-command git gate).
- (M4S) Every daemon git call goes through one wrapper (`worktrees.daemon_git`). A call
  that compares a work tree (`status`, `diff-files`, `diff-index`, a `diff` against the
  work tree) always gets `--ignore-submodules=all`: a nested repository a worker adds to
  the index would otherwise have its own config (a clean filter) run by the daemon's
  git as the daemon user, and a worker's `.gitmodules` (`ignore = none`) beats the
  config form, so the flag is the hold. A command that writes a task worktree or its
  index is refused there. `submodule.recurse=false`, `diff.submodule=short`,
  `core.attributesFile=/dev/null` and `GIT_ATTR_NOSYSTEM=1` are pinned; the freeze and
  publish conflict checks swap every configured merge driver for `git merge-file`; and
  `verify_objects` re-hashes every object it lists (git 2.54 let a planted tree or blob
  through). An agent CLI's own `git status` at session start runs outside the sandbox,
  where no config keeps it out of a nested repository, so an agent start is refused while
  the worktree's index has a gitlink whose directory holds its own `.git` (a repo with
  populated real submodules cannot run agents).
- (M4S) On a laptop, where `.git/config` is not immutable, Core records its sha256
  (`repo add`, or the first daemon start after the upgrade) and refuses every worktree
  add, agent start, session reopen, freeze and files-panel diff once it changed; the fix
  is `switchboard repo trust-git-config <alias>` ("Appendix: laptop mode").
- Worktree branches are created with `--no-track`, so the daemon never writes
  `.git/config`.
- Worktree removal uses `git worktree remove --force`, which does not run
  `git status` in the worker-writable worktree (`src/switchboard/core/worktrees.py`;
  keep `--force`).

Refs and objects stay writable: review agent branches before merging them, and keep a
remote copy of the default branch.

### Accepted risk: one worker user for every Claude account

All Claude accounts' config dirs (`/srv/switchboard/accounts/<claude alias>`: OAuth
credentials and session transcripts, including the orchestrator's) belong to `sbworker`,
the same user every Claude CLI runs as (Codex homes belong to `sbcodex`). Sandboxed Bash commands cannot read them: the sandbox denies reads of
every account's config dir (`filesystem.denyRead`, built from `accounts.yaml`) and, since
M3c, of the gh config dir (`gh_config_dir`), and `switchboard doctor` FAILs `sandbox` if
one is missing. The gh config dir is also unreadable to `sbworker` and `sbcodex` by
ownership (`switchboard`, 0700; doctor's `gh config isolation` and `sbcodex gh config
isolation` probe it). Codex's own sandbox cannot restrict reads at all (its sandbox
policy has no read paths), which is why server mode keeps Codex on its own user,
`sbcodex`. What remains:

- Tools that do not run in the sandbox (Read, Glob, Grep, Edit...) are governed only by
  the permission policy: a worker's Read outside its worktree is not auto-allowed, so it
  reaches you as a permission question. Deny reads of `/srv/switchboard/accounts`.
- Commands in `sandbox.excluded_commands` run outside the sandbox (still behind the
  permission prompt) and are not covered by `denyRead`.
- The CLI itself, as `sbworker`, can read every account's credentials.

Claude and Codex have separate OS users from M3a; per-account users within one runtime
are later.

<!-- M4S final fix D -->
### Accepted risk: CI runs the builder's commits before you merge (M4S)

Switchboard pushes `sb/<task>` to your repository and opens the PR there. A workflow
that runs on `push` for that branch, or on `pull_request` / `pull_request_target` to the
default branch, runs the builder's code with every secret it uses before anyone merges.
The agent-config gate asks before a candidate changes CI config; it cannot stop CI that
is already on the default branch. Use required reviews, give secrets to
`pull_request` workflows from forks only, and keep deploy secrets in GitHub
environments that need an approval. Doctor's `ci secrets` line (WARN) names each
workflow at a repo's default branch that would run Switchboard's branches with secrets
(a static parse of `.github/workflows/*.yml`, best effort); there is no line when no
repo has a workflow.
<!-- end M4S final fix D -->

### Accepted risk: validation runs candidate code (M4)

A delivery's `validation:` commands (repo list, step 6 "Delivery repos") run the
builder's candidate: its tests, its build scripts, whatever the commit contains. Core
never runs them as the daemon. On a server each command runs as `sbworker` in
bubblewrap (`deploy/check-worker`): `/` read-only, the candidate's throwaway check
checkout (`/srv/switchboard/worktrees/<repo>/<task>.c<N>.check`) writable, `/tmp`
private, `/srv/switchboard/accounts`, `/srv/switchboard/gh`, `/srv/switchboard/linear`
(M4L) and `/var/lib/switchboard` replaced by empty tmpfs mounts, `--unshare-net` always (M4S),
`--clearenv` with `PATH=/usr/local/bin:/usr/bin:/bin`, `LANG=C.UTF-8`, `CI=1` and `HOME`
and `TMPDIR` inside the checkout's `.switchboard/` (created inside the sandbox since the
M4 final security review, M9: a committed `.switchboard` symlink is never followed as
`sbworker` outside it), a timeout (`timeout_seconds`, then a kill 10 s later) and
`--die-with-parent`. On a timeout the daemon relies on that wrapper timeout: bubblewrap's
PID namespace ends every process of the command, `setsid` children included (M10). What remains: the command can read everything
else `sbworker` can read (other worktrees through `sbwork`, world-readable files); since
M4S no command reaches the network (`check-worker` refuses `network 1`, exit 64). A `preflight` (bubblewrap
running `/bin/true`) decides an infrastructure error alone, so a command's own exit 64 is
never mistaken for one; an infrastructure error stops the delivery with a question and
never consumes a correction cycle. Validation receipts (exit code, duration, output
digest, a redacted tail) are measured by Core, never reported by an agent; logs go to
`<state dir>/validation/<validation id>/` (`delivery.validation_log_dir`), the first 5 MB
of each command.

Laptop mode (no `worker_user`): Linux runs the same bubblewrap profile directly as you,
with the account dirs, the gh dir, the state dir and every M3c credential location in
your home masked. M4 final security review (I3): it also masks your session runtime dir
`/run/user/<uid>` (user D-Bus, ssh/gpg agents, podman, `systemd --user`, which could
start a unit outside the sandbox) with an empty tmpfs, binds `/dev/null` over the
container daemon sockets that exist (`/run/docker.sock`, `/var/run/docker.sock`,
containerd, podman), and unshares SysV IPC (`--unshare-ipc`); since M4S it never opens
the network (the old opt-ins `validation.linux_network` and `macos_network` are UNUSED
and ignored). macOS uses `sandbox-exec`
(`deploy/check-worker.sb`), **best effort**: it denies the network, writes outside the
checkout (and `/dev/null`, `/dev/tty`, the per-user temp folders under
`/private/var/folders`), reads of the account dirs, the gh dir, the state dir and every
M3c credential location (`~/.ssh`, `~/.config/gh`, `~/Library/Keychains`, ...), and
Keychain lookups through the security daemon (`mach-lookup` of
`com.apple.SecurityServer` / `com.apple.securityd`). M4 final security review (C1): a
command could ask LaunchServices to start an app bundle from the checkout (`open X.app`,
`LSOpenCFURLRef`, AppleEvents), and launchd ran it **outside** the sandbox. The profile
now denies every `mach-lookup` except an allowlist (user/group lookups, notifications,
logging; with the network opt-in also DNS, `trustd` and SystemConfiguration), denies
LaunchServices (`com.apple.coreservices.launchservicesd`, `com.apple.lsd.*`, the
quarantine resolver, `coreservicesd`, the AppleEvents server), the pasteboard and the
security daemons explicitly after every allow, denies `appleevent-send`, denies running
`/usr/bin/open`, `/bin/launchctl`, `/usr/bin/osascript`, `/usr/bin/automator` and
`/usr/bin/shortcuts`, and denies `process-info*` on other processes. python, git, make,
cc, swift, node and npm were measured to work under it; tools that need other system
services (Xcode builds, simulators, the Keychain) do not. A test runs the escape for real
on a Mac (`test_macos_sandbox_stops_the_launchservices_escape`). Residual risk, recorded
as accepted: the profile is still `(allow default)` with denials, so other escape
vectors may exist; `process-info*` does not stop `sysctl(KERN_PROCARGS2)`, so a command
can read the launch environment of your other processes, including the daemon's (keep
the Telegram token in `telegram_token_file`, not the environment); the per-user temp
folders under `/private/var/folders` stay writable. Doctor's `delivery sandbox` is a WARN
on macOS that says so; validate untrusted code on a Linux server (`check-worker`). A
`setsid` child of a command is found by its `SB_CHECK_ID` environment marker and killed
when the command ends (M10; a child started with a scrubbed environment escapes that).
The command still runs as you, can read the rest of your home directory and can talk to
other local services over sockets. A
`network: true` command is refused everywhere since M4S (at admission, in doctor's
`validation network` and in the runner); `validation.macos_network: true` no longer opens
anything. There is no unsandboxed mode: with
no sandbox available a delivery stops with an infrastructure error and doctor's
`delivery sandbox` names the fix. `sandbox-exec` is deprecated by Apple; it still works
on current macOS, which the live checklist (f) checks.

### Accepted risks (M4S)

M4S (the Rule of Two, README "Security") closes every gap of its audit or accepts it here,
with a doctor line where one can say so:

- **R1. The model endpoints accept data for any account.** Every namespace reaches the model
  hosts (`egress.model_hosts`), and they accept requests with any key: an agent holding
  someone else's API key could send data out through `api.anthropic.com` or
  `chatgpt.com`. Workers hold no other key (each authenticates from its own account dir,
  and every model key name is scrubbed from agent environments), so a key would have to
  arrive in untrusted text. Every agent product shares this risk.
- **R2. An allowed host is reachable for any purpose, uploads included.** The proxy sees
  only `CONNECT host:443` and never decrypts (no TLS interception). `github.com`,
  `api.github.com`, `uploads.github.com`, `gitlab.com`, `bitbucket.org`,
  `registry.npmjs.org` (`npm publish` uses the same host) and `upload.pypi.org` are
  upload-capable: doctor's `upload-capable hosts` WARNs for each one a repo (or
  `egress.model_hosts`, or `sandbox.network_allowed_domains`) lists. A read-only mirror
  (devpi, Verdaccio in read-only mode, an internal Artifactory) in `egress.hosts` instead
  of the public host removes the channel. PyPI downloads (`pypi.org`,
  `files.pythonhosted.org`) do not include the upload host.
- **Laptop mode is best effort.** There is no namespace and no proxy. The Claude Bash
  sandbox limits a builder's commands to its repo's `egress.hosts` (other roles: none),
  but approved command escapes, `sandbox.excluded_commands` and the CLI processes' own
  connections are not confined. Doctor's `egress` line is always a WARN that says what is
  and is not enforced. Use server mode for unattended Linear intake.
- **Codex reads everything on a laptop** (unchanged since M3a): its sandbox has no read
  restriction, so a laptop Codex run can read your credentials, the gh dir and the Linear
  key dir (`codex read isolation`, FAIL). Its sandbox is offline (`networkAccess:
  false`), and since M4S it has no web search and none of the account's own MCP servers.
- **A process can read another same-user process's launch environment on macOS.** A
  sandboxed command can read the launch environment of your other processes
  (`sysctl(KERN_PROCARGS2)`), the daemon's included, so anything exported into the
  daemon's environment (a model API key, the Telegram token) stays readable that way.
  Keep model keys in the account dirs and the bot token in `telegram_token_file`. An
  account with `model_key_env` hands its key to every sandboxed command its runs start
  (doctor WARNs `model key env <alias>`). Linux relies on bubblewrap's PID namespace
  (live check L24, which also records whether the CLI fell back to
  `enableWeakerNestedSandbox`).
- **Workers can still move refs** (the `.git` risk above): a builder could repoint
  `refs/remotes/origin/<default>` before you run `switchboard repo mcp-pin`, which reads
  the default branch's `.mcp.json` from there. The command prints every server, its
  command and its hashes before it asks: read that table (`--yes` skips the review).
- **R11. Domain fronting** (final fix B). The proxy checks the CONNECT host against the
  list and never looks inside the TLS stream: it does not compare the ClientHello's SNI,
  or the HTTP `Host` inside it, with the CONNECT host. A process allowed to reach a
  CDN-fronted host (a package registry behind Fastly or Cloudflare, say) can open a
  tunnel to it and ask the CDN for another customer's site, so data can reach a host
  nobody listed through an allowed CDN edge. An SNI check would catch only the crude
  form (the inner `Host` is encrypted), and Switchboard does not intercept TLS (no CA in
  the workers). What stands: exact hosts only, model hosts only for read-only roles,
  builders get only their repo's hosts (prefer a read-only mirror inside your network),
  and the `upload-capable hosts` and `sandbox domains` WARNs.
- **R12. The launcher masks every host daemon socket under `/run`** (final fix B). A
  pinned MCP server or tool that needs one (a local PostgreSQL over `/run/postgresql`, a
  system D-Bus service) cannot reach it from a namespace, on purpose: such a socket is a
  way around the proxy. Use a TCP endpoint you list in `egress.hosts`, or run the
  service elsewhere.
- **R13. CI runs the builder's code before a human merges** (final fix D): see "Accepted
  risk: CI runs the builder's commits before you merge (M4S)" above; doctor's `ci
  secrets` WARN names the workflows.
- **R14. The laptop `.git/config` guard is re-checked, not locked** (final fix D). The
  guard is re-hashed right before each daemon git call of the freeze step, the publish
  step and the files panel, so a change made during review is refused at publish before
  any git runs. What remains is the milliseconds between that re-hash and git's own read
  of the file: a writer racing git can still win. Who can write the file on a laptop is
  what limits it: Claude's Bash sandbox denies `.git/config`, and a Codex build run's
  writable roots no longer include it (the worktree, `.git/objects`, `.git/refs`,
  `.git/logs` and `.git/worktrees/<task>` only). Left: approved escapes,
  `excluded_commands` and the CLIs' own processes, which run as you. Servers keep
  `.git/config` immutable (`chattr +i`).
- **R15. `mcp-pin` and manual runs read a ref a worker can move** (final fix D). `repo
  mcp-pin` pins what GitHub holds when GitHub is configured (`ls-remote`, then that
  commit fetched and checked); without GitHub it reads the local default branch and says
  it is not verified. A manual run's repository instructions (data only, never
  instructions) and doctor's `mcp pins` line still read `refs/remotes/origin/<default>`:
  a moved ref changes what the agent reads as data, or what doctor compares, never what
  a run loads (runs check their own worktree against the pins).
- **R16. The exfiltration scan is a tripwire** (final fix D). It reads base64, hex and
  the value after a hash prefix (two layers), the raw commit objects, every changed path,
  PNG text and metadata, and each binary's bytes for token shapes. Not decoded: a token
  split across lines or concatenated in code, other encodings (base32, base85, rot13,
  character codes, URL encoding, zero-width characters), XOR, compression, steganography,
  and data sent in a query string to a host the base already names. Your review of the
  diff and the builder's allowlist are the controls for those. Secret-class findings are
  never capped and come first in the question; only noise is capped.
- **Exposures that remain** (Tasks 19 and 20; open items in the M4S execution record):
  - Core still reads the checkout's `.claude/settings.json` in two places: the env
    refusal (redundant now, kept because it fails closed: a builder can use it to stop
    the reviewer's run from starting, but the agent-config gate shows the change first)
    and `enabledPlugins` (a builder or PR author can switch the reviewer's operator
    plugins off).
  - A run's Setup report still lists repo hooks and missing hook binaries, which no
    longer run.
  - The untrusted Codex project setting relies on codex-cli honouring it (0.159.3 does,
    checked offline); the check after the thread starts catches only trust Codex writes
    to disk (live check L23).
  - M3's `ensure_worktree` checks out `sb/<task>` with the daemon user's global git
    config, so a global git-lfs filter would run there (a worker chooses the paths, not
    the program).
  - A repo with populated real submodules has its agent starts refused (the nested
    repository check in "Accepted risk: workers can write the repo's `.git`").
  - The pre-PR exfiltration scan is a tripwire: it reads exactly what the push would
    upload and flags known secret shapes, encodings, entropy, new URL hosts and env or
    ps dumps, but data encoded in a way it does not recognise passes (R16, above). Publication stays
    Core's alone, and the PR is still reviewed by a human before merge.

### Codex isolation

Server mode: Codex runs as `sbcodex`, Claude as `sbworker`, and `codex_worker_user` must
differ from `worker_user` (the daemon refuses to start otherwise). Each account dir is
0700 to its own user, so a sandboxed command (or the agent itself) of one runtime cannot
read the other's credentials and cannot copy a token into a worktree for the daemon to
publish. `switchboard doctor` probes both directions (`sbcodex cannot read <claude
alias>`, `sbworker cannot read <codex alias>`), that Codex homes are 0700, owned by
`sbcodex` and are `/srv/switchboard/accounts/<codex alias>` like `codex-worker`
requires (`codex homes`), and that `/srv/switchboard/accounts` is `root:root 0711`
(`accounts dir`). Both users can still read each other's worktrees (the shared
`sbwork` group), by design.

`codex-worker` also validates the account home it is given: `CODEX_HOME` (after
`realpath`, so no `..` and no symlink out) must resolve to `/srv/switchboard/accounts/<codex alias>`,
exactly one path component below the accounts root and named `codex-` plus at least one
character, and be owned by the user running the
wrapper (`sbcodex`). Anything else, including a Claude account dir or `/etc`, is refused.

Within a build run (read-only roles: see "Read-only roles, repo MCP servers and plugins"
below): approval policy `on-request`, thread `sandbox: workspace-write`, and the
turn's `sandboxPolicy` has writable roots only the task worktree and the repo's `.git`,
with `networkAccess: false` and `excludeSlashTmp` / `excludeTmpdirEnvVar` set: Codex
leaves `/tmp` and `$TMPDIR` writable by default, and on the server `/tmp` is shared across
runs and between `sbcodex` and `sbworker`. Each run gets its own temp dir instead,
`<worktree>/.switchboard/tmp` (inside the writable roots; `/.switchboard/` is added to the
repo's `.git/info/exclude`), passed as `TMPDIR`. The sudoers rule keeps `TMPDIR` and
`codex-worker` accepts it only as `/srv/switchboard/worktrees/<repo>/<task>/.switchboard/tmp`.

Inside the sandbox Codex runs commands without asking. A command approval
(`item/commandExecution/requestApproval`) is Codex asking to run a command **outside**
the sandbox, with network and writes beyond the worktree, so it is never auto-allowed:
every one reaches you as a permission question titled "Run OUTSIDE the Codex sandbox
(network on, writes beyond the worktree): <command>" (input to a running terminal,
`writeStdin`, likewise). The repo's `auto_allow_commands` applies to Claude only; Claude's
auto-allowed commands stay inside its own sandbox. File changes are auto-allowed when
every path (and move target) is inside the worktree and not under `.git` or `.claude`;
anything else is asked. Network approvals and requests to widen the sandbox
(`item/permissions/requestApproval`) are always declined, never asked: you see a note in
the run's activity. If you deny an approval with a message, Codex only gets `decline` (its
approval response has no message field), so the message is posted as a note in the run's
activity. Stopping a run while an approval is pending answers it with `cancel`. If Codex
withdraws a pending approval (`serverRequest/resolved`, for example after you interrupt
the turn), the question is cancelled in the inbox and the run carries on.

In laptop mode (no worker users) Codex runs as you; sandboxed commands can read files
outside the worktree, including Claude credentials and every account home. This is an
accepted risk there; `switchboard doctor` reports it (`codex read isolation`, FAIL, like
`worker user`, and names the gh config dir when `gh_config_dir` is set, and (M4L) the
Linear key dir when `linear_config_dir` is set). M3c's home read
confinement covers Claude only, not Codex (see "Appendix: laptop mode").
`tests/live/test_codex_live.py::test_unrelated_account_homes_are_readable_by_sandboxed_commands`
characterizes it against a real Codex.

### Read-only roles, repo MCP servers and plugins (M3b)

Plan and review tasks run with the `read_only` capability: they may write only under
`<worktree>/.switchboard/` (README, "Personas"). For Claude an in-process `PreToolUse`
hook and `can_use_tool` enforce it, so a repo's own `permissions.allow` cannot widen it.
A read-only Codex run gets the `read-only` thread sandbox and `sandboxPolicy: readOnly`
on every turn: its commands can write nothing, not even the run's private `TMPDIR`
(tools that need a temp dir fail, and their escalation reaches you as a question titled
"Run OUTSIDE the Codex sandbox (network on, can write product source)"). Codex applies
an approved file change itself, outside the sandbox, so the path check is the only
limit there: every path and move target must resolve inside `.switchboard/` and an
existing target must be a regular file with one link (`lstat`, `nlink == 1`), else it is
declined, never asked. A read-only Codex run whose git pin cannot hold is refused.

Repo MCP servers are off unless `allow_mcp: true` is set for the repo in `repos.yaml`.
Claude runs use `--strict-mcp-config` (the repo's `.mcp.json` is ignored). Codex runs
read Codex's own view of the configuration (`config/read`) before the thread starts and
turn off every server in the project layer; the run is refused when that view cannot be
read or has a layer type or shape Switchboard does not know (fails closed), and the run
gets a note naming the servers it turned off. Skills may not install MCP servers
(`features.skill_mcp_dependency_install = false`). Each Codex thread also carries the
git pin as `shell_environment_policy.set`, so neither your account's `config.toml` nor a
repo's `.codex/config.toml` can strip it from commands.

(M4S) **Tools and repo context per role.** Build runs get the same in-process
`PreToolUse` hook as read-only runs, so a repo's `permissions.allow` (`Bash(curl:*)`,
`WebFetch`) cannot pre-approve a call before Switchboard's policy decides. Every role has
a fixed tool profile, recorded in the run's persona snapshot and passed as `tools=`:
WebFetch, WebSearch and the Task tool are in none, and the policy denies the web tools as
a backstop. Codex threads set `web_search = "disabled"`; a run whose Codex configuration
turns web search on is refused before the thread, and a `webSearch` item in a run fails
it (`policy`). Claude sessions of every role pass `setting_sources=[]` (no `CLAUDE.md`,
`.claude/rules`, skills, project settings or hooks load from a checkout) and turn
auto-memory off (`CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` and `--settings
{"autoMemoryEnabled": false}`, which survives sudo's `env_reset`); Codex threads mark the
checkout and the repository untrusted, with `project_doc_max_bytes = 0` and
`skills.include_instructions = false`. Core reads the repo's instructions at a trusted
commit (a delivery's start SHA, a stack review's trusted merge base, the default branch
for a manual run) and gives them to the agent fenced as `repo_instructions_untrusted`.

(M4S) **MCP servers load only when pinned.** Claude runs always pass
`--strict-mcp-config`; with `allow_mcp: true` Switchboard reads the worktree's
`.mcp.json`, checks each server against its pin and passes exactly the matching ones.
Codex runs turn off every server of every configuration layer except Switchboard's own
session flags (the account's own `CODEX_HOME/config.toml` included) unless the repo allows
MCP and the server is pinned; doctor's `codex account mcp` names the servers each
account's file defines, which every run turns off. A pin (`switchboard repo mcp-pin
<alias>`, as the daemon user) holds the server's canonical definition, the sha256 of its
env values (never the values) and the sha256 of its command file and of every argument
that names a file, read at the default branch (`refs/remotes/origin/<default>`), never
from a worktree. A launcher that downloads code (`npx`, `uvx`, `pipx`, `bunx`, also
behind `sh -c`), a relative command, or one under an agent-writable directory
(worktrees, repos, account dirs, `/tmp`, `/var/tmp`, worker homes) cannot be pinned.
Every start and resume re-checks; a mismatch fails the run (`mcp`) with the re-pin as the
fix. A re-pin supersedes the old row and `--unpin NAME` stops one server; nothing is
deleted (migration 8's `mcp_pins`). Doctor's `mcp pins` FAILs while an `allow_mcp` repo
has an unpinned or changed server at its default branch. On a server the command must be
readable by the daemon (it hashes the file) and not writable by a worker.

Claude plugins come only from `plugin_dir` (see "6b. Plugins"), which must be root-owned
and not writable by group or others: a worker that could write it could add a plugin or
a `hooks/` directory after Switchboard checked it. Plugins with hooks or MCP/LSP servers
are refused.

### One writer per workspace

A task has one worktree and at most one run holding it. Starting a task that already has
a run, or whose start is still in flight, is refused: the API answers 409 (as it does
for a runtime the daemon does not have), an
orchestrator tool returns `task <id> already has a run in progress (<run id>|starting)`
(`WorkspaceBusy`, shown to you as "workspace busy"), and the queue pump skips the task
and tries it next tick. The claim is a row in the `reservations` table (journaled as
`reservation.claimed`, `.bound`, `.released`, `.conflict` task events), made before any
worktree or process exists. After a crash the startup reconcile releases a claim whose
start never became a run and one whose run ended, so nothing stays blocked. `failed`
and `idle` runs keep the claim (the task is retryable); `done` and `stopped` runs and
closed tasks release it.

### Stopping agent processes

The daemon starts `worker-cli`, which `exec`s sudo; sudo runs `claude-worker`, which
`exec`s the CLI. There is no shell in between, so sudo's child is the CLI itself and
sudo relays SIGTERM (and SIGINT, SIGHUP) to it. SIGKILL cannot be relayed: when the
orchestrator kills a stuck CLI it kills sudo, and the CLI (now running as `sbworker`,
which the daemon may not signal) is left with a closed stdin. Two things cover that:

- Every CLI stays in `switchboard.service`'s cgroup (Debian's and Ubuntu's sudo PAM
  stack does not use `pam_systemd`, so sudo does not move it to a user session), and the
  unit sets `KillMode=control-group`: `systemctl stop` or `restart` kills every process
  in the cgroup, CLIs included. This is the process-group mechanism to rely on; a
  `setsid` inside the wrappers would not help, because the daemon still could not
  signal a process of another user.
- By hand, to kill one leftover CLI: `systemd-cgls -u switchboard.service` lists them,
  then `kill -KILL <pid>` as root.

## Layout

| path | owner:group | mode | purpose |
| --- | --- | --- | --- |
| `/opt/switchboard/app` | root:root | 0755 | git checkout, `switchboard/.venv` inside |
| `/opt/switchboard/claude/claude` | root:root | 0755 | the Claude Code CLI (copied from the SDK) |
| `/usr/local/libexec/switchboard/worker-cli` | root:root | 0755 | `worker_cli`, the daemon's `cli_path` |
| `/usr/local/libexec/switchboard/claude-worker` | root:root | 0755 | runs as `sbworker`, checks `CLAUDE_CONFIG_DIR`, execs the CLI; also `--sb-fingerprint` and `--sb-session-copy` (M3c) |
| `/opt/switchboard/codex/codex` | root:root | 0755 | the pinned Codex CLI (`codex-cli 0.159.3` or newer) |
| `/usr/local/libexec/switchboard/codex-worker-cli` | root:root | 0755 | `codex_worker_cli`, the daemon's sudo hop to `sbcodex` |
| `/usr/local/libexec/switchboard/codex-worker` | root:root | 0755 | runs as `sbcodex`, validates `CODEX_HOME`, execs the pinned codex (`app-server --listen stdio://` or `login --device-auth` only) |
| `/usr/local/libexec/switchboard/check-worker-cli` | root:root | 0755 | (M4) `delivery.check_worker_cli`, the daemon's sudo hop to `check-worker` |
| `/usr/local/libexec/switchboard/check-worker` | root:root | 0755 | (M4) runs as `sbworker`, checks the check checkout, runs one validation command in bubblewrap (`preflight` or `run`; M4R adds `hook`) |
| `/usr/local/libexec/switchboard/sb-netns-exec` | root:root | 0755 | (M4S) the root launcher: checks the namespace and target, enters the namespace, drops to `sbworker` or `sbcodex` (`setpriv`, no capabilities) with a rebuilt environment; `worker-cli` and `codex-worker-cli` exec it when the daemon sets `SB_EGRESS_NS` |
| `/usr/local/libexec/switchboard/egress-setup` | root:root | 0755 | (M4S) run by root after `switchboard egress render`: checks every staged byte, installs the hosts files, creates the namespaces, enables their sockets; never removes anything |
| `/usr/local/libexec/switchboard/egress-probe` | root:root | 0755 | (M4S) doctor's `egress probe`, run as `sbworker` inside a namespace through `sb-netns-exec <ns> probe --` |
| `/etc/systemd/system/switchboard-netns@.service`, `switchboard-egress@.socket`, `switchboard-egress@.service` | root:root | 0644 | (M4S) per namespace: the namespace (`lo` only), the proxy's socket made inside it (`NetworkNamespacePath`), the proxy itself as `sbproxy` |
| `/etc/sudoers.d/switchboard` | root:root | 0440 | `switchboard` may run only four commands: `claude-worker` and (M4) `check-worker` as `sbworker`, `codex-worker` as `sbcodex`, and (M4S) `sb-netns-exec` as root |
| `/etc/switchboard/egress` | root:root | 0755 | (M4S) `<ns>.hosts` (root:sbproxy 0640, unreadable to the daemon and the workers), `<ns>.sha256` (root:root 0644, what the daemon checks before a run), `.setup/` (root 0700) |
| `/etc/switchboard/switchboard.nft` | root:root | 0644 | the API-port rule and (M4S) the egress backstop, loaded on every server |
| `/etc/netns/<ns>/resolv.conf` | root:root | 0644 | (M4S) empty: no DNS inside a namespace |
| `/run/netns/<ns>` | root | nsfs | (M4S) the namespaces `sb-ro` and `sb-b-<alias>` |
| `/srv/switchboard/egress-staging` | switchboard:switchboard | 0750 | (M4S) what `switchboard egress render` writes for `egress-setup` (`egress.staging_dir`) |
| `/etc/switchboard` | root:switchboard | 0750 | configuration directory; never writable by the daemon |
| `/etc/switchboard/switchboard.yaml`, `accounts.yaml` | root:switchboard | 0640 | configuration |
| `/etc/switchboard/env` | root:root | 0600 | `SWITCHBOARD_TELEGRAM_TOKEN=…`, read by systemd; never `GH_TOKEN`/`GITHUB_TOKEN`/`GH_CONFIG_DIR` |
| `/opt/switchboard/app/switchboard/web-ui/dist` | root:root | 0755 | the built dashboard (step 3), served under `/app/` |
| `/var/lib/switchboard` | switchboard:switchboard | 0700 | database (`StateDirectory`), `repo-add.lock` |
| `/var/lib/switchboard/graph-saves.sqlite` | switchboard:switchboard | 0600 | (M5) the LangGraph graph saves (`delivery.graph_saves`), with its `-wal` and `-shm`: created by the daemon when LangGraph is first used, never deleted; `switchboard backup` copies it first (step 6e) |
| `/var/backups/switchboard` | switchboard:switchboard | 0700 | (M5) your `--out` for `switchboard backup`: one `switchboard-backup-<stamp>/` per backup, files 0600, never pruned; a backup is a secret (step 6e) |
| `/var/lib/switchboard/git/remote.gitconfig` | switchboard:switchboard | 0600 | (M4) the only global git config of the delivery's `ls-remote`, fetch and push (created empty; never the daemon user's `~/.gitconfig`) |
| `/var/lib/switchboard/mockups/` | switchboard:switchboard | 0700 dir, files 0600 | design mockups Core copied from agents' `.switchboard/mockups/` (`<sha256>`, and Telegram's renders `<sha256>.png`), kept; never readable by the worker users |
| `/var/lib/switchboard/validation/`, `publication/` | switchboard:switchboard | 0700 dir | (M4) validation logs (`<validation id>/<seq>.log`, first 5 MB) and PR body files, kept |
| `/var/lib/switchboard/repos.yaml` | switchboard:switchboard | 0600 | the repo list (`repos_file`, M3c): `switchboard repo add` rewrites it atomically and keeps `repos.yaml.bak-*` beside it |
| `/srv/switchboard/gh` | switchboard:switchboard | 0700 | the daemon's GitHub login (`gh_config_dir`, M3c); unreadable to the worker users |
| `/srv/switchboard/linear` | switchboard:switchboard | 0700 | (M4L) the daemon's Linear key (`linear_config_dir`; `api_key`, 0600, written by `switchboard linear login`); unreadable to the worker users, masked in `check-worker` |
| `/run/switchboard` | switchboard:switchboard | 0700 | API socket (`RuntimeDirectory`) |
| `/srv/switchboard/repos` | switchboard:sbwork | 2750 | clones; `sbwork` may enter, not rename |
| `/srv/switchboard/repos/<alias>` | switchboard:sbwork | 2750 | clone listed in the repo list (made by `repo add`, step 6); checkout files group-readable only. A failed add leaves `<alias>.failed-<time>` beside it (kept) |
| `/srv/switchboard/repos/<alias>/.git` | switchboard:sbwork | 2770 | worktree commits write here; `config` and `hooks` immutable |
| `/srv/switchboard/worktrees` | switchboard:sbwork | 2770 | task worktrees and `_orchestrator/` |
| `/srv/switchboard/worktrees/_attachments` | switchboard:sbwork (setgid, inherited) | dirs 0750, files 0640 | chat attachments, made by the daemon; `sbwork` reads them (the orchestrator's Read tool, and Core copies them into checkouts), never writes them |
| `/srv/switchboard/accounts` | root:root | 0711 | traversable parent of the account dirs, not listable, writable by nobody |
| `/srv/switchboard/accounts/<claude alias>` | sbworker:sbworker | 0700 | Claude logins (`CLAUDE_CONFIG_DIR`) |
| `/srv/switchboard/accounts/<codex alias>` | sbcodex:sbcodex | 0700 | Codex logins (`CODEX_HOME`); the alias, and so the directory, starts with `codex-` (e.g. `codex-a`) |
| `/srv/switchboard/plugins` | root:root | 0755 | optional `plugin_dir`: Claude plugins personas may use, without hooks (step 6b) |

The `sbproxy` user (M4S, step 2) owns nothing: it runs the proxies and can read the hosts
files only through the copy systemd hands it (`LoadCredential=`). Laptop mode (M4S) also
keeps `<state dir>/git/trusted-config/<sha256>.config` (0600, written once): the copy of
each `.git/config` the guard recorded, which `switchboard repo trust-git-config` diffs
against.

## 1. Packages

```bash
apt install git sudo python3 bubblewrap socat nftables curl
curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh
# Node.js 22.12 or later, only to build the dashboard (not needed at runtime):
curl -fsSL https://deb.nodesource.com/setup_24.x | bash - && apt install nodejs
# pnpm comes from corepack (it ships with Node); web-ui/package.json pins the version:
corepack enable
node --version    # v22.12 or later (web-ui/package.json: engines.node >=22.12.0)
```

Install Tailscale from its documentation. `bubblewrap` and `socat` are what the Claude
Code sandbox needs on Linux; Switchboard sets `failIfUnavailable`, so sessions refuse
to start without them instead of running unsandboxed. bubblewrap needs unprivileged
user namespaces: on Ubuntu 23.10 and later, if sessions fail to start with a sandbox
error, check `sysctl kernel.apparmor_restrict_unprivileged_userns` and allow `bwrap`
through AppArmor rather than turning the sandbox off.

Install the Codex CLI pinned, root-owned, like the Claude CLI: put the release binary at
`/opt/switchboard/codex/codex` (`install -D -m 0755 <downloaded codex> /opt/switchboard/codex/codex`);
`/opt/switchboard/codex/codex --version` must print `codex-cli 0.159.3` or newer
(doctor's `codex worker cli` checks the version line and `codex binary` its ownership).

Install the GitHub CLI `gh` from its documentation (the cli.github.com apt repository) for
`switchboard repo add` and the dashboard's Add repo (M3c, step 6; built against gh
2.74.2). Only the daemon user uses it.

`/usr/bin/python3` (root-owned, from the `python3` package) is the interpreter
`switchboard doctor` runs its probes with, as root and as `sbworker`.

Deliveries (M4) need **git 2.38 or later** (`git merge-tree --write-tree`, the conflict
check at freeze and publication): `git --version`; doctor's `git version` FAILs below it
once a repo has a `validation:` block. Debian 12 ships 2.39, Ubuntu 24.04 2.43.
`bubblewrap` from the list above also sandboxes validation commands (`check-worker`,
step 4); `python3` is what `check-worker` uses to resolve paths.

Egress (M4S, step 6d) needs **systemd 248 or later** (`NetworkNamespacePath=` on a socket
unit, and `LoadCredential=` for the proxy's hosts file; `egress-setup` refuses older ones:
Debian 12 ships 252, Ubuntu 24.04 255), `ip` from iproute2 and `setpriv` from util-linux
(both installed by default on Debian and Ubuntu), and `nftables` from the list above for
the backstop.

## 2. Users and directories

```bash
groupadd --system sbwork
useradd --system --user-group --home-dir /var/lib/switchboard --no-create-home \
  --shell /usr/sbin/nologin --groups sbwork switchboard
useradd --system --user-group --create-home --home-dir /home/sbworker \
  --shell /usr/sbin/nologin --groups sbwork sbworker
useradd --system --user-group --create-home --home-dir /home/sbcodex \
  --shell /usr/sbin/nologin --groups sbwork sbcodex
install -d -o root -g root -m 0755 /srv/switchboard
install -d -o switchboard -g sbwork -m 2750 /srv/switchboard/repos
install -d -o switchboard -g sbwork -m 2770 /srv/switchboard/worktrees
install -d -o root -g root -m 0711 /srv/switchboard/accounts   # was: sbworker:sbworker 0700
install -d -o switchboard -g switchboard -m 0700 /srv/switchboard/gh   # M3c: gh_config_dir
install -d -o switchboard -g switchboard -m 0700 /srv/switchboard/linear   # M4L: linear_config_dir
# M4S: the egress proxies' user (no home, no shell, in no shared group) and the
# directory `switchboard egress render` writes for egress-setup (step 6d)
useradd --system --user-group --no-create-home --home-dir /nonexistent \
  --shell /usr/sbin/nologin sbproxy
install -d -o switchboard -g switchboard -m 0750 /srv/switchboard/egress-staging
```

`sbcodex` shares only `sbwork` with the others. `/srv/switchboard/accounts` is
`root:root 0711` so each worker user can reach its own account dir but cannot list the
others or create entries; the dirs themselves are 0700 to their runtime's user (steps 5
and 5b). Leaving it `sbworker:sbworker 0700` locks `sbcodex` out of its home.

The setgid bit on `worktrees` makes every task worktree and `_orchestrator/` (created
by the daemon) belong to `sbwork`; the unit's `UMask=0007` keeps them group-writable.
`_attachments/` is created the same way, but Core makes its dirs 0750 and files 0640:
group-readable, never group-writable. Without the setgid bit on `worktrees` the
attachments would belong to the daemon's own group and the orchestrator (running as
`sbworker`) could not read them.

## 3. Application

```bash
git clone <switchboard repo url> /opt/switchboard/app
cd /opt/switchboard/app/switchboard
UV_PYTHON_INSTALL_DIR=/opt/switchboard/python uv sync --frozen --no-dev
install -D -m 0755 .venv/lib/python3.13/site-packages/claude_agent_sdk/_bundled/claude \
  /opt/switchboard/claude/claude
(cd web-ui && pnpm install --frozen-lockfile --ignore-scripts && pnpm run build)
```

The CLI is copied out of the virtualenv so `sbworker` runs a root-owned binary whose
version matches the SDK. The dashboard is built into `web-ui/dist`, which the daemon
serves under `/app/` (`dashboard_dir` in `switchboard.yaml` overrides the location);
Node is needed only for this build. `--ignore-scripts`: no dependency needs an install
script, so none runs as root. `pnpm run build` type-checks, builds, and fails if the
service worker would ever answer `/api` requests (`scripts/check-sw.mjs`). Without a
build the daemon still starts, `/` shows the M1 pages and `/app/` is 404;
`switchboard doctor` FAILs its `dashboard` check.

## 4. Wrappers and sudoers

```bash
install -D -m 0755 deploy/worker-cli /usr/local/libexec/switchboard/worker-cli
install -D -m 0755 deploy/claude-worker /usr/local/libexec/switchboard/claude-worker
install -D -m 0755 deploy/codex-worker /usr/local/libexec/switchboard/codex-worker
install -D -m 0755 deploy/codex-worker-cli /usr/local/libexec/switchboard/codex-worker-cli
# M4: validation commands of deliveries (sbworker, bubblewrap)
install -m 0755 -o root -g root deploy/check-worker /usr/local/libexec/switchboard/check-worker
install -m 0755 -o root -g root deploy/check-worker-cli /usr/local/libexec/switchboard/check-worker-cli
# M4S: the root launcher, the egress setup and probe (step 6d)
install -m 0755 -o root -g root -t /usr/local/libexec/switchboard \
  deploy/sb-netns-exec deploy/egress-setup deploy/egress-probe
visudo -cf deploy/sudoers    # check first: a broken file in sudoers.d breaks sudo
install -m 0440 deploy/sudoers /etc/sudoers.d/switchboard
visudo -cf /etc/sudoers.d/switchboard
```

(M4) `check-worker` is the third sudoers rule: `switchboard` may run it as `sbworker`,
with **no `env_keep` at all** (its `SB_*` overrides exist for tests only, so sudo must
drop them). `check-worker-cli` is `delivery.check_worker_cli` in `switchboard.yaml`
(step 7) and only `exec`s `sudo -n -u sbworker -- check-worker "$@"`. `check-worker`
takes `preflight|run <checkout> <cwd> <timeout> <network> -- <argv...>` and refuses
(exit 64, a fixed message) unless the checkout resolves (through `python3 -I`, a
portable `realpath -e`) to `/srv/switchboard/worktrees/<repo>/<task>.c<N>.check[-<n>]`,
its group is `sbwork` by name, the timeout is 1..7200, network is 0 (M4S: `1` is refused
first, "network must be 0 (M4S: validation is offline)", and `--unshare-net` is always
passed), `cwd` is relative without `..` and stays inside, and `bwrap` is installed.
Doctor's `delivery sandbox` checks that both files are root-owned and not
group/world-writable and that `sudo -l` lets the daemon run `check-worker` as `sbworker`.

(M4S) The fourth rule lets `switchboard` run the root launcher `sb-netns-exec` as root.
On a server the daemon sets `SB_EGRESS_NS` (the run's namespace, `sb-ro` or
`sb-b-<alias>`) for every agent CLI it starts; `worker-cli` and `codex-worker-cli` then
exec `sudo -n -- /usr/local/libexec/switchboard/sb-netns-exec "$SB_EGRESS_NS" claude|codex
-- "$@"` instead of their direct line (the name travels as an argument; sudo drops the
variable). `sb-netns-exec <ns> <claude|codex|probe> -- <args>` checks the name against
`^sb-(ro|b-[a-z0-9][a-z0-9-]{0,23})$`, that `/run/netns/<ns>` is an nsfs mount and that
`egress-setup` installed `/etc/switchboard/egress/<ns>.hosts`; maps the target to a fixed
user and wrapper (`claude`: `sbworker` + `claude-worker`; `codex`: `sbcodex` +
`codex-worker`; `probe`: `sbworker` + `egress-probe`, no arguments); then `exec`s `ip netns
exec <ns> setpriv --reuid=<user> --regid=<user> --init-groups --inh-caps=-all
--bounding-set=-all --no-new-privs -- env -i …` with only that target's own `env_keep`
names, the user's `HOME`/`USER`/`LOGNAME`/`PATH`, the proxy variables (`HTTPS_PROXY`,
`HTTP_PROXY`, `https_proxy`, `http_proxy` = `http://127.0.0.1:3128`, `NO_PROXY` empty) and
`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`. Every path and program is a literal, every
argument passes a regex or a fixed table, messages are constant and never echo a value,
and a refusal exits 64. Its `env_keep` is the union of the two worker lists (32 names:
the Claude list, `CODEX_HOME`, `TMPDIR` and the same 24 git names; no new name). The
direct lines stay for `--version`, `--sb-fingerprint` and `--sb-session-copy`, which
need no network; a run started on them by mistake is in the host namespace, where the nft
backstop drops all its traffic (fail closed). `egress-setup` has no sudoers rule: only
root runs it (step 6d). `egress-probe` runs only as `sb-netns-exec <ns> probe --` (doctor
runs that as root).

Variables cross sudo only through `env_keep` in `/etc/sudoers.d/switchboard`:
`CLAUDE_CONFIG_DIR` (the account, set by Switchboard) and what the Claude Agent SDK
sets for its CLI (`CLAUDE_CODE_ENTRYPOINT`, `CLAUDE_AGENT_SDK_VERSION`,
`CLAUDE_CODE_SDK_READS_SESSION_STATE`, `CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING`,
`PWD`), plus the git pin of every run (read-only runs set all of these, build runs a subset): `GIT_DIR`, `GIT_COMMON_DIR`,
`GIT_WORK_TREE`, `GIT_CONFIG_NOSYSTEM`, `GIT_CONFIG_GLOBAL`, `GIT_OPTIONAL_LOCKS`,
`GIT_PAGER`, `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_0`, `GIT_CONFIG_VALUE_0`,
`GIT_CONFIG_KEY_1`, `GIT_CONFIG_VALUE_1`, `GIT_CONFIG_KEY_2`, `GIT_CONFIG_VALUE_2`,
and (M4) `GIT_CONFIG_KEY_3`, `GIT_CONFIG_VALUE_3`, `GIT_CONFIG_KEY_4`,
`GIT_CONFIG_VALUE_4`, `GIT_CONFIG_KEY_5`, `GIT_CONFIG_VALUE_5`, `GIT_CONFIG_KEY_6`,
`GIT_CONFIG_VALUE_6`, `GIT_NO_REPLACE_OBJECTS`
and `GIT_GRAFT_FILE`, 24 names (see "Accepted risk: workers can write the repo's `.git`"
above). M4 runs force `core.useReplaceRefs=false` (pair 3 of a read-only run, pair 2 of
a build run) and, since the M4 final security review, `core.commitGraph=false` (pair 4
of a read-only run, pair 3 of a build run: a worker can plant
`.git/objects/info/commit-graph`, which names a commit's root tree and parents in place
of the commit object; every daemon git call sets it too, through `_SAFE`, and freeze
runs `git rev-list --objects --verify-objects` over the candidate so a loose object
whose content does not match its name is refused), and read-only runs also set
`GIT_NO_REPLACE_OBJECTS=1` and
`GIT_GRAFT_FILE=/dev/null`: a worker can write `.git/refs/replace/` and
`.git/info/grafts`, which would make the reviewer's git show a benign commit in place
of the one Switchboard pushes. M4 read-only runs set `safe.directory` for their own
checkout and repo in pairs 5 and 6. This is a precaution, not a fix: git skips its
"dubious ownership" check when `GIT_DIR` is set, and every run pins `GIT_DIR`, so the
pinned runs never hit that check even though `GIT_CONFIG_GLOBAL=/dev/null` hides the
worker's own `safe.directory` entries. The pairs only matter if a git command runs
without the pin. M3b checklist item 13 (`git status` in a plan task on this host) stays a
live-only check: only a run on the real host shows whether its git works. `codex-worker`
admits a `safe.directory` pair only when it resolves to that run's own work tree or
repository. Update the sudoers file before the M4 daemon: an M3 sudoers drops pairs 3 to
6 and the two replace/graft variables, and `codex-worker` then refuses every read-only
Codex run.
<!-- M4S Task 8 -->
M4S build runs add pair 4, `credential.helper=` (an empty value), which clears every
credential helper the worker's git collects from the system, global (osxkeychain,
`store`, the URL-scoped helper `gh auth setup-git` writes) and repo config, so a build
command's `git push` never answers with the operator's credential. It is the last pair
because command-line config is read after every file. Pair 4 is already in both
`env_keep` lists, so the count stays at 24 names. `codex-worker` admits
`credential.helper` only with the empty value. Read-only runs keep their seven pairs:
they already drop system and global config. Workers also lose `SSH_AUTH_SOCK`,
`SSH_AGENT_PID`, `SSH_ASKPASS`, `GIT_ASKPASS` and `GPG_AGENT_INFO` (blanked for Claude,
dropped for Codex; sudo's `env_reset` drops them on a server too). Live check: as
`sbworker` in a build checkout, `git config --get-all credential.helper` ends with an
empty line, which shows that sudo kept the empty `GIT_CONFIG_VALUE_4`.
<!-- end M4S Task 8 -->
M4 adds a third rule, `check-worker` as `sbworker`, with no `env_keep` at all. The Codex rule keeps
the same git names; `codex-worker` validates them: the three paths must name one task
(`/srv/switchboard/repos/<alias>/.git`, its `worktrees/<task>`, and
`/srv/switchboard/worktrees/<repo>/<task>`, after `realpath`), the switches may only be
`GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_OPTIONAL_LOCKS=0`,
`GIT_PAGER=cat`, `GIT_NO_REPLACE_OBJECTS=1`, `GIT_GRAFT_FILE=/dev/null`, and each
`GIT_CONFIG_KEY_n`/`VALUE_n` pair only `core.fsmonitor=false`,
`core.hooksPath=/dev/null`, `core.pager=cat`, `core.useReplaceRefs=false`,
`core.commitGraph=false`, (M4S) an empty `credential.helper=` or (M4) the run's own `safe.directory`, so the daemon cannot use them to run a
program as `sbcodex`. Codex runs therefore need their repos under
`/srv/switchboard/repos`. `claude-worker` refuses every call but `--version` without
`CLAUDE_CONFIG_DIR`, so a missing `env_keep` fails loudly instead of using `sbworker`'s
own `~/.claude`, and (M3c) checks it on every call: after `realpath` it must be a
directory directly under `/srv/switchboard/accounts`, owned by `sbworker` (doctor's
`claude homes` also wants 0700). sudo also ORs its default umask (0022) into the daemon's `UMask=0007`, so
`claude-worker` sets `umask 0007` itself before it starts the CLI; otherwise files the
agent creates (a `.venv`, build output) would be 2750 and the daemon could not remove
the worktree when the task closes. `codex-worker` refuses everything but `app-server --listen stdio://`,
`login --device-auth` (M3c, for `switchboard account
login`; compared word by word, so not bare `login`, `login status`, `login
--with-api-key` or extra words) and `--version` on its own, so the daemon cannot make it
run `codex exec` or `-c sandbox_mode=...`; it refuses without `CODEX_HOME`, validates it
(see "Codex isolation") and sets `umask 0007`. Its sudoers rule keeps only `CODEX_HOME`,
`PWD`, `TMPDIR` (the run's private temp dir, validated by the wrapper too) and the git
pin's names: no `OPENAI_API_KEY` or anything else of the daemon's ever crosses. Always
run `visudo -cf` on the file before installing it. After an SDK upgrade, compare the
list with the environment built in
`claude_agent_sdk/_internal/transport/subprocess_cli.py`.

M3c added two helpers to `claude-worker`, both pinned and neither running the Claude
binary (the daemon user cannot read `sbworker`'s account dirs, so a root-owned wrapper
does the one read it needs):

- `--sb-fingerprint` (no arguments) prints only `oauthAccount.accountUuid` from
  `$CLAUDE_CONFIG_DIR/.claude.json`, for the login health check (duplicate and drift
  detection, step 5).
- `--sb-session-copy FROM TO ID` copies one Claude session (`projects/*/ID.jsonl` and its
  `ID/` directory) for "retry on another account". FROM and TO must each pass the
  account-dir check above, differ, and TO must be the `CLAUDE_CONFIG_DIR` passed; ID must
  be a UUID. The copy never rewrites an existing byte or deletes anything but its own
  temp files, never follows a symlink and never touches credentials; an older copy in
  the target (a move back, A to B to A) gets the missing tail appended; a session over
  512 MB is refused.

Both use `/usr/bin/python3 -I`. No sudoers change is needed for M3c (same two commands,
same `env_keep`), but reinstall both wrappers and re-run `visudo -cf` after an update.

## 5. Accounts: login and health (M3c)

The commands in steps 5 and 6 read the configuration and the state directory: do step 7
first (the daemon itself need not run yet), then come back. Below, `switchboard` stands for
`sudo -u switchboard /opt/switchboard/app/switchboard/.venv/bin/switchboard` (the daemon
user). `--config` defaults to `$SWITCHBOARD_CONFIG`, else `/etc/switchboard` when that
directory exists, so on the host it may be left out (sudo drops `SWITCHBOARD_CONFIG`; the
`/etc/switchboard` default is what applies). Every printed `fix:` line (CLI, dashboard,
notices, the waiting note) carries `--config <dir>`, quoted, but starts with a bare
`switchboard`: that is not on root's `PATH` and must run as the daemon user, so replace
it with the full `sudo -u switchboard .../switchboard` prefix above. An account command
that cannot open the database (run as the wrong user) says so and exits 2.

For each Claude account in `accounts.yaml`, create its directory as root, then log it in:

```bash
install -d -o sbworker -g sbworker -m 0700 /srv/switchboard/accounts/claude-a
sudo -u switchboard /opt/switchboard/app/switchboard/.venv/bin/switchboard account login claude-a --config /etc/switchboard
```

`account login` needs a terminal (exit 2 without one); the browser step can be finished on
any device. It runs the provider's own login as the user that owns the directory
(Claude: `worker-cli auth login`, i.e. `claude auth login` as `sbworker` through
`claude-worker`; Codex: step 5b), with an allowlisted environment (no `SWITCHBOARD_*`, no
`GH_*`), then probes the login and records its fingerprint. A login that turns out to be
the same provider account as another alias is refused as a duplicate (exit 1, with the
fix line). On a server the directory must exist (exit 2 prints the `install -d` line); on a
laptop it is created 0700.

`claude-worker` refuses every call but `--version` unless `CLAUDE_CONFIG_DIR` resolves to a
directory directly under `/srv/switchboard/accounts` owned by `sbworker`, so on a server
`switchboard doctor` always checks the account dirs (`claude homes`: that location,
`sbworker`, 0700) and their parent (`accounts dir`: `root:root 0711`), Codex or not.

### Long-lived tokens and login checks (084)

A normal Claude login refreshes itself but can still expire (claude-a's did on
2026-11-05 and silenced the orchestrator overnight). On the server prefer a long-lived
token (about a year):

```bash
sudo -u switchboard /opt/switchboard/app/switchboard/.venv/bin/switchboard account login claude-a --long-lived --config /etc/switchboard
```

- It runs the normal login first (`worker-cli auth login`) and prints `claude-a: signed in
  as <email>`. With `email: <address>` on the alias in `accounts.yaml` (Claude accounts
  only), any other email is refused: the wrong login is logged out again
  (`auth logout`), nothing is recorded, exit 1. Use a private browser window so the
  browser's own signed-in account is not reused.
- Then it prints a warning block ("sign in as <email> again, same browser profile") and
  runs `claude setup-token` on a pseudo-terminal: sign in as the same email and paste the
  code. Switchboard cannot check which account the token belongs to (below), so use the
  same private window. Its screen is relayed with the token shown as `[token hidden]`; the
  token goes to `claude-worker --sb-store-token` on stdin (never argv, never a log), which
  writes `<config_dir>/.oauth-token` as `sbworker`, mode 0600, through a temp file and a
  rename. Exit 1 when no token was seen or storing failed (nothing stored).
- Last, `account check`'s real request proves it (below).
- `claude-worker` reads `.oauth-token` on every start but `--version` and its helpers and
  exports `CLAUDE_CODE_OAUTH_TOKEN` (sudo's `env_reset` strips it, so the daemon cannot
  pass it). The file must be a regular file (no symlink), owned by `sbworker`, mode 0600,
  holding one `sk-ant-…` line; anything else refuses the call (exit 64, `claude-worker:
  the .oauth-token file ...; remove it: sudo -u sbworker rm -f -- <dir>/.oauth-token,
  then switchboard account login <alias> [--long-lived]`) instead of silently falling
  back to a login that may be dead. `claude auth status` then reports the account logged
  in (`oauth_token`). `auth login`, `auth logout` and `setup-token` run without the file
  (never checked, never exported), so a bad token file never blocks the login that
  replaces it.
- Exposure: the exported token is in the CLI's environment, so every command an agent
  runs (Bash tool, hooks, MCP servers) inherits it, as `sbworker`. The pinned CLI has
  `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1`, which strips `CLAUDE_CODE_OAUTH_TOKEN` and the
  other Anthropic credentials from those subprocesses, but it also forces the permission
  mode to `default` (Switchboard's bypass and accept-edits runs) and starts its own
  subprocess sandbox, so `claude-worker` does not set it. Until that is decided, treat
  an agent on the server as able to read and use its account's token; file mode and
  ownership keep other users out.
- A plain `account login` on the server removes `.oauth-token` (an empty line to
  `--sb-store-token`), so the login you just made is the one used.
- `account login --help` lists `--long-lived` (infra's stage 50 detects the feature by
  it). `--long-lived` off a server or on a Codex account is exit 2.
- Limitation: `setup-token` tokens carry no profile scope, and neither `claude auth
  status` (with the token) nor the real request's JSON carries an account or
  organization id, so the token cannot be tied to the checked email: a token made for
  another account would be stored. The email check covers the normal login made just
  before it; the warning block covers the rest.
- A wrong email says the state it leaves: logged out, or, when an earlier
  `.oauth-token` is in place, still working through that token (it is not touched).

`account check` (and `account login`) now send a real one-line request per Claude account
(`claude -p "Reply with the single word OK." --output-format json --tools "" --model
haiku`, no MCP, no session file), up to 60 s, through `worker-cli` and the `sb-ro`
namespace: a refused one is `needs login` ("a real request was refused ..."), a usage
limit still counts as logged in, anything else is `probe error`. The background health
check and `account list` do not send it. Reinstall `claude-worker` (step 4) for 084: an
older one has no `--sb-email` / `--sb-store-token`, so a configured `email` is always
refused and a server login fails with "check that claude-worker is the 084 version". No
sudoers change.

When the orchestrator's own turn is refused for its login (HTTP 401/403 or the CLI's
"Not logged in" / "Failed to authenticate"), it switches that account off (health
`auth`, reason "the orchestrator's request was refused: the login is expired or
revoked", shown by doctor and the dashboard), tells you once with the `account login`
fix, and runs the wake on the next ready Claude account. A login error is an HTTP 401, a
403 whose body is an authentication error, or the CLI's "Not logged in" text; any other
403 is not. When a second, different account is refused in the same wake, it is an API
incident: the first account is put back as it was, nothing is switched off, the wake
stops, and you get one notice ("The Anthropic API is refusing the orchestrator's
requests ...", event `orchestrator.api_refusing`) until a wake succeeds again. The
background health check does not bring a switched-off account back (a status check can
say "logged in" for a revoked token); a real request that works does: `account check
ALIAS` or `account login ALIAS`.

### Account commands

| command | what it does | exit codes |
| --- | --- | --- |
| `switchboard account list [--json]` | each account's status, usage and fix line, from the database; never probes (works while a provider is down) | 0; 2 the database cannot be opened (every account command) |
| `switchboard account check [ALIAS]` | probes now (all accounts, or ALIAS), Claude with a real one-line request (084), and prints each status | 0 every checked account is logged in and verified (a cooling account counts); 1 one needs a fix (printed); 2 unknown alias |
| `switchboard account check ALIAS --accept-login` | the alias's changed login is yours: make it the new baseline, then probe | as `check`; 2 without an alias or without a pending change |
| `switchboard account login ALIAS [--long-lived]` | the provider's login, the signed-in email named (and checked against `email`), with `--long-lived` (server, Claude) `claude setup-token` stored as `.oauth-token`, then a probe with a real request | 0 verified; 1 the login failed, the wrong email, no token stored, or still needs a fix (duplicate, changed login, disabled); 2 unknown alias, no terminal, missing directory, `--long-lived` off a server |
| `switchboard account disable ALIAS [--reason TEXT]` | stop using it; no probe clears it | 0; 2 unknown alias |
| `switchboard account enable ALIAS [--clear-cooldown]` | clear `disable` and a run's switch-off | 0 enabled (it may still be cooling); 1 the login needs its own fix first; 2 unknown alias |

`enable` clears only what `disable` set and a run's switch-off. It refuses (exit 1, with
the status and its own fix line) for an account that needs login, is a duplicate or has a
changed login. A cooldown stays unless you add `--clear-cooldown`, which prints a
warning: the limit hits again if it has not reset, and a weekly one stays for days.

Statuses, in priority order, each with one command:

| status | fix line |
| --- | --- |
| `disabled` | `fix: switchboard account enable ALIAS` |
| `needs login` | `fix: switchboard account login ALIAS` |
| `duplicate login` | `fix: switchboard account login ALIAS` (with a different provider account) |
| `login changed` | `fix: switchboard account check ALIAS --accept-login` (if it is still yours; else `account login`) |
| `cooling (<kind>) until <UTC>Z` (kind `weekly`, `session` or `other`) | `override: switchboard account enable ALIAS --clear-cooldown` plus `warning: not needed: ...` (it comes back by itself) |
| `probe error` | `fix: switchboard account check ALIAS` |
| `ready` | none |

### Health checks

- The daemon probes every configured account once at startup and then every
  `health_interval_minutes` (default 30), in the background: startup never waits for a
  probe. Probes run concurrently, each killed (process group) after
  `probe_timeout_seconds` (default 20), so one hung account never delays another or the
  tick. Notices go where the orchestrator's go (Telegram, the dashboard's Chat page), once
  per change.
- Claude: `claude auth status --json` (through `worker-cli`), and the fingerprint from
  `claude-worker --sb-fingerprint` (`oauthAccount.accountUuid`). Codex: a short-lived
  app-server answering `account/read` and `account/rateLimits/read` (usage and reset
  times). The Codex fingerprint is the `account/read` email; trade-off: two ChatGPT
  workspaces on one email are not told apart. Fingerprints are hashes, stored only and
  shown by `account list --json` cut to 8 characters; no token is ever read, stored or
  logged.
- Only a definite "not logged in" disables an account (`needs login`). A timeout, garbage,
  a crash or a network error is recorded as `probe error` and changes nothing else.
- Duplicate: an alias whose login equals another configured alias's (same provider) is
  `duplicate login` and is not picked; the alias that had it first keeps working.
- Drift: an alias whose login changed since it was verified is `login changed` and is not
  picked until you accept it (`--accept-login`) or log it in again; a login that goes back
  to the original clears it.
- Re-enabling: the monitor brings an account back only when a probe had confirmed its
  logout and a later probe finds it logged in again; tasks queued for it then start
  without you. A run's login failure judged from the error text alone (the probe failed or
  hung), and an `auth` run failure, stay off until you act (`account login`, or `account
  enable` once the login is fine): a local status check can still say "logged in" for a
  revoked token. A probe never touches `disable`.

### Cooldowns

When a run hits a rate limit, the account is probed first: a probe that says "not logged
in" makes it a login problem (no cooldown, `needs login`); an `ok` probe makes it a limit,
and an exhausted Codex window gives its exact kind and reset time. The error text decides
only when the probe fails or hangs, and an HTTP 429 is never read as a logout by its text.

- Kinds: `weekly` (the provider says weekly, 7-day), `session` (the 5-hour window) and
  `other` (cannot tell; never guessed as weekly).
- Where the reset time comes from: Codex, `account/rateLimits/read` (also on every health
  probe: an exhausted window becomes a cooldown); Claude, the 429 text only (`5-hour limit
  reached ∙ resets 3pm (Europe/Berlin)`, `Weekly limit reached ∙ resets Oct 9, 9am`, the
  legacy `...|<epoch>`). Switchboard never reads a Claude token, so it has no Claude usage.
- A time without a zone is read in the operator's local timezone (the daemon's `TZ`, else
  `/etc/localtime`) and stored as UTC (shown with `Z`).
- Ceilings: a `session` cooldown is at most 5 hours, the others at most 8 days; at least
  one minute. A past, absurd or unparseable time (or an unknown zone) falls back by kind:
  weekly 7 days, session 1 hour, other 30 minutes.
- Extend-only: a shorter limit never shortens a standing cooldown.
- Escalation: a limit with no reset time that arrives within an hour after the previous
  limit cooldown ended doubles that cooldown (at least the fallback, at most the ceiling).

### Which account a run gets

`usage_skip_percent` (default 90): an account whose fresh usage in any window is at or
above it is passed over while another account is under it; when every free account is
over it, the least used one still runs (usage is a preference, never a refusal). Only
Codex reports usage. Otherwise a run gets its persona's preferred account, else the least
used one. Each account's refusal reason (disabled, needs login, duplicate, login changed,
cooling until, at max_runs, usage over the limit) is recorded: `run.account_chosen` on a
start, a `task.no_capacity` event when nothing can run, and the "queued: waiting for a
usable account ... Why: claude-a: ..." note that "Start now" returns.

### Retry on another account

A run that fails with a rate limit or a login problem gets a failure question that also
offers "Retry on another account" when another account of the same provider can take it
now. It is your choice only, never automatic; every move or refusal is an event.

- Dashboard: the button opens one button per offered account. Telegram: one "Retry on
  another account" button, which means "the best other account".
- The target is picked again when you answer and checked once more as the run switches;
  one that became disabled, cooling, flagged or full is refused with its reason
  (`run.account_switch_refused`) and you get a new failure question.
- The run keeps everything else: run, worktree, reservation, persona snapshot, git pin
  and runtime (the target is always the same provider).
- Claude: the session transcript is copied to the new account (server: `claude-worker
  --sb-session-copy`, killed after `session_copy_timeout_seconds`, default 120) and the
  session resumes there with its history; a later move back appends what is missing. With
  no transcript yet, or a different copy already in the target (kept), the run starts a
  fresh session with the task restated (`run.session_not_copied`).
- Codex: always a fresh thread with a handoff prompt (the task, the last summary quoted
  as unverified agent output, `git status` / `git log` first): a Codex thread cannot
  leave its `CODEX_HOME`.
- Messages you send while the session moves are held and delivered afterwards (to the new
  account, or to the old one after a refusal).
- A daemon restart during a move does not resume the run on the old account: it records
  `run.account_switch_refused` ("daemon restarted during the move") and asks again.

Not done, on purpose: no Keychain or credential swapping, no automatic account
switching, no automatic re-login, no shared refresh tokens.

## 5b. Codex accounts

For each `provider: codex` account (its alias starts with `codex-` and its directory is
`/srv/switchboard/accounts/<codex alias>`, owned by `sbcodex`), list it in
`accounts.yaml` first (`account login` refuses an alias it does not know):

```yaml
  - alias: codex-a
    provider: codex
    config_dir: /srv/switchboard/accounts/codex-a
    max_runs: 1
```

Then create its directory and log it in:

```bash
install -d -o sbcodex -g sbcodex -m 0700 /srv/switchboard/accounts/codex-a
sudo -u switchboard /opt/switchboard/app/switchboard/.venv/bin/switchboard account login codex-a --config /etc/switchboard
```

On a server this runs `codex login --device-auth` as `sbcodex` through
`codex-worker-cli` and `codex-worker` (the one login argv the wrapper accepts; a headless
server cannot take the browser's localhost callback): Codex prints a URL and a one-time
code to finish on any device. On a laptop it runs plain `codex login` (browser). Not
verified on a host: whether a ChatGPT account must first allow device-code login.

Without the helper (a fallback), log in with the binary directly as the owner, then let
Switchboard verify it and record its fingerprint:

```bash
sudo -u sbcodex env HOME=/home/sbcodex CODEX_HOME=/srv/switchboard/accounts/codex-a \
  /opt/switchboard/codex/codex login --device-auth
sudo -u switchboard /opt/switchboard/app/switchboard/.venv/bin/switchboard account check codex-a --config /etc/switchboard
```

**Codex trust (M4S: untrusted by design).** Codex reads a repo's `AGENTS.md`,
`.codex/config.toml`, hooks and skills only for a trusted project (`[projects."<repo
path>"] trust_level = "trusted"` in `CODEX_HOME/config.toml`), and before M4S it wrote that
entry itself on any build run. Since M4S every Codex thread sets `trust_level =
"untrusted"` for the checkout and for the repository root (which beats an account's
`trusted` entry), plus `project_doc_max_bytes = 0` and `skills.include_instructions =
false`: nothing a builder or a PR author can commit loads into a Codex run from a
checkout. The agent gets the repo's `AGENTS.md` instead as data read at a trusted commit
(fenced `repo_instructions_untrusted`). A managed or unknown config layer that trusts the
repo refuses the run before the thread starts, and trust that appears on disk once the
thread exists fails the run (`policy`). So **no trust entry is needed**: doctor's
`codex trust <repo>/<account>` now passes with "untrusted by design" for every repo that
ships `AGENTS.md` or `.codex/`, and `switchboard repo add` says no entry is needed.
`switchboard codex-trust` still prints the old `trust_level = "trusted"` blocks (kept for
older setups); adding them changes nothing. Codex runs need their repos under
`/srv/switchboard/repos` (`codex-worker` validates the git pin's paths, section 4).

## 6. GitHub and repositories

### GitHub login for the daemon (M3c)

<!-- M3c github login -->
The daemon's own gh login, in the directory from step 2 (`/srv/switchboard/gh`,
`switchboard:switchboard` 0700), as the daemon user:

```bash
sudo -u switchboard /opt/switchboard/app/switchboard/.venv/bin/switchboard github login --config /etc/switchboard
```

`github login` runs gh's own login (`gh auth login --hostname github.com --git-protocol
https --insecure-storage`) in this terminal with `GH_CONFIG_DIR` set to `gh_config_dir`
(or, when that is unset, `/srv/switchboard/gh`). gh offers a browser or a one-time code at
github.com/login/device; both work over SSH. When gh asks "Authenticate Git with your
GitHub credentials?", answer No: Yes edits the daemon user's `~/.gitconfig`, and Core's git
brings its own helper (below). The environment passed to gh is an
allowlist: a `GH_TOKEN` / `GITHUB_TOKEN` in your shell is never passed on (a warning says
so). It then verifies the login with `gh auth status` and prints `signed in as <login>`;
the token is never printed. It refuses to run as root or as any user but the daemon user
(`--daemon-user`, default `switchboard`), and when the directory is missing and the daemon
user cannot create it, it prints the `install -d -o switchboard -g switchboard -m 0700
/srv/switchboard/gh` line for root (exit 2). When `gh_config_dir` is not in
`switchboard.yaml`, `github login` appends it if the file is writable (keeping every byte
before it and a `switchboard.yaml.bak-<time>` copy); on a server root owns
`/etc/switchboard`, so it prints the exact line to add instead (`gh_config_dir:
"/srv/switchboard/gh"`); add it as root and restart the daemon. Exit codes are in
`switchboard github login --help` (0 signed in, 1 login failed, 2 wrong user / no terminal /
directory problem, 130 Ctrl-C).

`switchboard github status` shows the login, the directory, the token scopes and any
problem with its `fix:` line (directory mode or owner, a token variable in the
environment); exit 0 when signed in. `switchboard github logout --yes` runs `gh auth
logout` for github.com in that directory and keeps the directory. The dashboard's Settings
shows "GitHub: signed in as …" or the command to run; the login itself never goes through
the browser.

By hand (the fallback; what `github login` runs):

```bash
sudo -u switchboard env GH_CONFIG_DIR=/srv/switchboard/gh \
  gh auth login --hostname github.com --git-protocol https --insecure-storage
```
<!-- end M3c github login -->

`--insecure-storage`: a headless server has no keyring, so the token sits in `hosts.yml`
inside the 0700 directory, which only `switchboard` can open. Then set in
`switchboard.yaml` (step 7): `gh_config_dir: /srv/switchboard/gh`,
`repos_root: /srv/switchboard/repos`, `worker_group: sbwork` and
`repos_file: /var/lib/switchboard/repos.yaml`. The unit and `/etc/switchboard/env` must
NOT set `GH_TOKEN`, `GITHUB_TOKEN` or `GH_CONFIG_DIR`: the pinned config dir must be the
only credential. Doctor FAILs `github env` when one is in its own environment or in the
file `--env-file` names (checklist item 1 passes `/etc/switchboard/env`); it does not
read the unit, so check that yourself: `systemctl show switchboard -p Environment` must
list none of them. Doctor checks `github auth` (`gh auth
status` as the daemon user, token names unset), `gh config dir` (0700, owned by the
daemon user) and `gh config isolation` / `sbcodex gh config isolation` (neither worker
user can list it).

How the token is used: only Core's git calls that talk to GitHub (the clone; since M4 a
delivery's `ls-remote`, fetch and push, which also read `<state
dir>/git/remote.gitconfig` instead of `~/.gitconfig`) get `-c credential.helper=`
(clearing every inherited helper), then
`gh auth git-credential` scoped to `https://github.com`, and `core.askPass=` with
`GIT_ASKPASS` and `SSH_ASKPASS` blanked, so git never asks anything else. The token
reaches everything your GitHub account can access; the repo list is the allowlist of what
Switchboard touches. <!-- 041 -->The orchestrator adds to it only with `add_repo`, on your
own message (logged with it), and only a repo the login can push to; otherwise it asks you.
On a server its tasks wait until root ran the `chattr +i` lines it returns (`root_steps`).<!-- end 041 -->

### Register a repo

```bash
sudo -u switchboard /opt/switchboard/app/switchboard/.venv/bin/switchboard repo add owner/name \
  --config /etc/switchboard [--alias app] [--default-branch main]
```

The dashboard's Settings > Add repo does the same (a picker of what the daemon's gh login
can see, or a typed `owner/name`). `repo add` checks the slug, alias, branch and every
setting it needs before any process starts, clones into a staging directory
(`<alias>.cloning-*`) under `repos_root` over https with the credential helper above,
uses the remote's default branch unless you name one (it must exist as a local branch),
hardens the clone like "By hand" below (`core.sharedRepository=group`, group `sbwork`,
2750 for the clone and checkout, a group-writable `.git` with setgid dirs, `.git/config`
and `.git/hooks` not group-writable), renames it to `<alias>` and appends the entry to
the repo list (`repos_file`), keeping its comments and a `repos.yaml.bak-<time>` copy
(kept; delete old copies yourself). A failed or interrupted clone is moved aside to
`<alias>.failed-<time>` (kept) and the repo list is not changed; Ctrl-C exits 130 and
says what was kept. A clone cut short by a daemon restart leaves its `<alias>.cloning-*`
directory, which does not block a retry. Two adds of the same repo: one wins.

Then, as root, the two lines `repo add` prints (only root can set them):

```bash
chattr +i /srv/switchboard/repos/app/.git/config
chattr +i /srv/switchboard/repos/app/.git/hooks
```

Until both are set, no task starts on that repo on a Linux server: the start is refused
before any worktree or run with these two commands as the fix (the API answers 409, the
queue parks the task), and doctor FAILs `repo permissions`. The check is cached for 30
seconds. The dashboard shows the same two lines ("needs root", with a copy block) after an
Add repo.

The running daemon re-reads the repo list on its tick (within about 10 seconds), so a
repo added from the CLI or the dashboard is live without a restart, and the
orchestrator's status sees it. The reload is additive: an entry an open task uses is
never dropped or changed until a restart (logged once), and an invalid file, or one whose
paths would undo laptop read confinement, keeps the old list (logged). With a Codex
account, `repo add` notes that no trust entry is needed (step 5b, M4S). A repo that takes
deliveries also needs its builder's hosts (`egress.hosts`, step 6d) rendered and installed
before its first build run on a server, and with `allow_mcp: true` its MCP servers pinned
(`switchboard repo mcp-pin <alias>`, section "Read-only roles, repo MCP servers and
plugins").

`switchboard repo list` prints alias, default branch and path.

### By hand (fallback, or a repo not on GitHub)

```bash
sudo -u switchboard git clone <url> /srv/switchboard/repos/app
cd /srv/switchboard/repos/app
sudo -u switchboard git config core.sharedRepository group
chgrp -R sbwork .
# The clone root and checkout: readable, never writable, for sbwork (2750), so a
# worker cannot rename .git or the clone away.
chmod -R g+rX,g-w,o-rwx .
chmod g+s .
# Worktree commits write objects and refs into .git: only .git is group-writable.
chmod -R g+rwX .git && find .git -type d -exec chmod g+s {} +
# Workers must never plant hooks or config the daemon would run.
chmod -R g-w .git/hooks .git/config
```

Then add its entry to the repo list (`/var/lib/switchboard/repos.yaml`, as `switchboard`)
and run the two `chattr +i` lines above.

### Worker git config (once per host)

```bash
sudo -u sbworker git config --global --add safe.directory '*'
sudo -u sbworker git config --global user.name "Switchboard agent"
sudo -u sbworker git config --global user.email "agent@switchboard.invalid"
# Codex build runs run git as sbcodex (the worktrees are owned by switchboard):
sudo -u sbcodex git config --global --add safe.directory '*'
sudo -u sbcodex git config --global user.name "Switchboard agent"
sudo -u sbcodex git config --global user.email "agent@switchboard.invalid"
```

Read-only runs set `GIT_CONFIG_GLOBAL=/dev/null`, so the `safe.directory` entry above
does not apply to their git commands; checklist item 13 verifies that `git status` still
works in a plan task on this host. Since M4 a read-only run also carries its own two
`safe.directory` pairs (section 4; M4 live check (g)).

`.git` stays group-writable, so permissions alone would let `sbworker` rename
`.git/config` or `.git/hooks` away: that is why both are immutable. To change a repo's
git config later (`git config …`, a new remote, hooks), run `chattr -i` on the path first
and `chattr +i` again afterwards. See "Accepted risk" above for what a worker can still
do inside `.git`. Keep `extensions.worktreeConfig` off and `include.path` / `includeIf`
out of `.git/config` (doctor FAILs `repo permissions` otherwise). Repo hooks
(`.git/hooks`, `core.hooksPath`) never run for agent commits: every run pins
`core.hooksPath=/dev/null`.

What a worker will find in the repo (its `CLAUDE.md`/`AGENTS.md`, skills, hooks, MCP
servers, and the `roles:` / `allow_mcp` you set for it in the repo list):
`switchboard repo setup --config /etc/switchboard [ALIAS]`, also in doctor as
`repo setup <alias>`.

### Delivery repos (M4)

A repo takes deliveries (README, "Deliveries (M4)") once its entry in the repo list
(`/var/lib/switchboard/repos.yaml`, as `switchboard`) has these keys; without a
`validation:` block its tasks stay manual and admission refuses a delivery with that fix:

```yaml
  - alias: app
    path: /srv/switchboard/repos/app
    default_branch: main
    github: octo/app               # owner/name; `repo add` writes it
    egress:                        # M4S: exact hosts this repo's builder may reach (step 6d)
      hosts: [pypi.org, files.pythonhosted.org]
    validation:
      commands:                    # argv lists, never shell strings; in order, all run
        - name: tests
          run: [uv, run, --offline, pytest, -q]
          cwd: .                   # relative, inside the checkout
          required: true           # false: advisory, never fails validation
          timeout_seconds: 600     # 1..7200, default 1200
    review:
      checklist: docs/review-checklist.md   # read at the base commit, never the candidate
    publish:
      draft: false                 # true: approved deliveries open draft PRs
    exfil_scan:                    # M4S: fixture paths the pre-PR scan skips
      ignore_paths: [tests/fixtures/**]
```

- `github:` is the repository PRs open on. `switchboard repo add` writes it; an older
  entry without it falls back to `remote.origin.url` in the (immutable) `.git/config`,
  and when both exist and differ, admission and publication refuse. The slug is copied
  onto a delivery when it is admitted, so a later edit cannot redirect it.
- `validation.commands` run in a fresh throwaway checkout of each candidate, as
  `sbworker` in bubblewrap ("Accepted risk: validation runs candidate code"), with a
  fixed environment: `PATH=/usr/local/bin:/usr/bin:/bin`, `CI=1`, `HOME` and `TMPDIR`
  inside the checkout. Commands that need tools elsewhere must name them by absolute
  path. **Since M4S every command runs offline:** a command with `network: true` is
  refused (admission refuses the repo's deliveries with the fix, a required one reaching
  the validation step ends as an infrastructure error, and doctor FAILs `validation
  network`); make the checks work without the network (commit a lockfile and a vendored
  or cached dependency set; run tools with their offline flag). The builder, not
  validation, fetches what the repo's `egress.hosts` allow. The old opt-ins
  `validation.macos_network` and `linux_network` are UNUSED and ignored (a repo list that
  sets them still loads; doctor WARNs). `commands: []` is allowed (a delivery with
  nothing to run). The keys inside `validation:`, `review:`, `publish:`, `egress:` and
  `exfil_scan:` are strict (a typo stops the daemon at startup; a live reload keeps the
  old list and logs why); an unknown top-level key (`valdation:`) is ignored with a
  warning in the journal, so check the journal after editing.
- `egress.hosts` (M4S): the exact hostnames this repo's builder may reach besides the
  model hosts, at most 32; a wildcard, an IP, a port or a scheme is a config error.
  Empty (the default) means none. After a change: step 6d ("Adding a repo or changing
  its hosts").
- `exfil_scan.ignore_paths` (M4S): before the first push of a delivery (drafts, retries
  and Linear deliveries included), Core scans everything the push would upload that
  GitHub does not already hold: every new commit's added lines, its message and its
  paths. Secrets (known token and key formats, also base64-, URL-safe- or hex-encoded,
  two layers deep), high-entropy blobs (hash notations and lockfiles excepted), URL
  hosts the base tree does not have, env and `ps` dumps, binary, large and gitlink
  entries, and anything it cannot read or verify (`unscanned`) stop publication with a
  question: **Allow publish** (bound to that candidate, operator only), **Back to the
  builder** (a correction, one cycle) or **Cancel**. Findings show a kind, a masked path,
  a line and a label, never the matched text. The patterns listed here (relative,
  `**` spans directories) are skipped, for test fixtures that hold fake secrets; one
  that matches every path, an absolute one or one with `..` is a config error. Nothing
  in the repo can set it.
- `review.checklist` is a file in the repo the reviewer must apply; doctor checks it
  exists on the default branch.
- `publish.draft` (default false): approved deliveries open **ready for review**; true
  opens them as drafts. A "Publish draft (not approved)" PR from the cap question is
  always a draft.

The daemon's gh login (step 6, "GitHub login for the daemon") must be able to push
branches to and open PRs on these repos. Core pushes `<sha>:refs/heads/sb/<task>` to
`https://github.com/<slug>.git` (explicit refspec, never forced, nothing written to
`.git/config`) and reads `<state dir>/git/remote.gitconfig` (created empty, 0600) as
its only global git config, never `~/.gitconfig`; `push.followTags`, submodule
recursion and tags are off. Doctor's `delivery <alias>` checks the slug (and that it
matches the origin), the checklist, (M4S) any `network: true` command and the gh login;
`git version` and `delivery sandbox` cover the host.

## 6b. Plugins (optional)

Personas can name Claude plugins (the Planner and Builder presets name `superpowers`).
Plugins load only from the operator-owned `plugin_dir`, and Switchboard refuses any plugin
that ships `hooks/`, `.mcp.json` or a root `settings.json`, declares `hooks`,
`mcpServers` or `lspServers` in its `plugin.json` or in a Markdown file's frontmatter, or
has a symlink pointing outside it. The stock `superpowers` plugin carries a `hooks/`
directory (a SessionStart hook), so it is rejected as installed: copy it without hooks
(the persona instructions name its skills, so the session-start hook is not needed):

```bash
sudo mkdir -p /srv/switchboard/plugins/superpowers
sudo rsync -a --exclude hooks --exclude tests --exclude docs --exclude '.git*' \
  ~/.claude/plugins/cache/claude-plugins-official/superpowers/<version>/ /srv/switchboard/plugins/superpowers/
sudo chown -R root:root /srv/switchboard/plugins && sudo chmod -R go-w,a+rX /srv/switchboard/plugins
```

The directory name must equal the `name` in `.claude-plugin/plugin.json`. Then set
`plugin_dir: /srv/switchboard/plugins` in `switchboard.yaml`. `switchboard doctor`
reports `plugin dir` (FAIL when it is missing, writable by group or others anywhere
inside, or holds an unusable plugin, naming the plugin and why) and `plugin dir
readable by worker` (`sbworker` must be able to list it; Codex runs take no plugins). A
plugin that cannot load is dropped from the run with a reason in the run's Setup; the
run still starts. A repo can turn a plugin off with `enabledPlugins: {"<name>": false}`
in its `.claude/settings.json`.

## 6c. Linear (M4L, optional)

Linear issues become deliveries (README, "Linear intake (M4L)"). The daemon's personal
API key lives in the Linear dir from step 2 (`/srv/switchboard/linear`,
`switchboard:switchboard` 0700; create it now if it is missing):

```bash
install -d -m 0700 -o switchboard -g switchboard /srv/switchboard/linear
sudo -u switchboard /opt/switchboard/app/switchboard/.venv/bin/switchboard linear login --config /etc/switchboard
# or, for a script (one line on stdin; never pass the key as an argument):
# sudo -u switchboard .../switchboard linear login --key-stdin --config /etc/switchboard < keyfile
```

Create the key at linear.app → Settings → Security & access → Personal API keys, as the
Linear user whose issues Switchboard should pick up (it picks up issues assigned to
that user). `linear login` asks for it without echo, asks Linear who it belongs to
(`viewer`), and only then writes `api_key` (0600) in the dir; it prints the Linear user
and workspace, never the key. It refuses root and every user but the daemon user
(`--daemon-user`, default `switchboard`) with the exact `sudo -u` line, and a missing
directory the daemon user cannot create gets the `install -d` line for root. Because
root owns `/etc/switchboard`, it prints the line to add instead of writing it:
`linear_config_dir: "/srv/switchboard/linear"`; add it as root and **restart the
daemon once** (Linear is decided at startup; the key itself is read on every poll). Exit
codes are in `switchboard linear login --help`.

Then map repos in the repo list (`/var/lib/switchboard/repos.yaml`, as `switchboard`):
`linear_team: ENG` (the team key, case-sensitive) on each repo that should take that
team's issues, plus `linear_project: <name or id>` where two repos share a team. A repo
without `linear_team` never gets Linear work. The repo must also be a delivery repo
(step 6, "Delivery repos"). The `linear:` settings (label, polling, auto-start, the
open-delivery cap, write-back and the state names) are in step 7 and the example file.
`switchboard linear status --config /etc/switchboard` (as `switchboard`) shows who the
key is, each repo's mapping and whether the team, label and state names exist, and the
last poll.

Rules, the same as the gh token's: never set `LINEAR_API_KEY` or any `LINEAR_*` /
`SWITCHBOARD_LINEAR_*` name in the unit or `/etc/switchboard/env` (doctor FAILs `linear
env`; workers have them scrubbed anyway); the dir is denied to the Claude sandbox, masked
in `check-worker`, and neither worker user can open it (doctor's `linear config
isolation`). Verification: checklist item 17.

Rotating the key: run `linear login` again with the new key (the old file is moved
aside to `api_key.replaced-<stamp>`, never deleted; the daemon picks the new key up at
its next poll, no restart), then revoke the old key in Linear.
`switchboard linear logout --yes` moves the key to `api_key.disabled-<stamp>` and
prints where to revoke it; the daemon stops reading Linear at its next poll. A key Linear rejects (confirmed by a second query) pauses polling and
write-back (one Telegram notice) until the key file changes in any way (`linear login`
again, even with the same key) or you press **Poll now**; a permission refusal (403,
`FORBIDDEN`) only fails that one write-back or issue.

Accepted risks:

- **Comments are authored by the key's user** (you): Switchboard writes only at plan
  approved, PR opened and stopped, every comment starts with **Switchboard**, and
  `linear.write_back: false` turns writing off.
- **The key grants your Linear write access**, not just read: Switchboard's code sends
  exactly three mutations (`commentCreate`, `issueUpdate` of the state,
  `attachmentCreate`), each journaled before it is sent; the key itself can do more.
- **A laptop Codex worker can read the Linear dir**, as it can the gh dir (Codex has no
  read-deny list; doctor's `codex read isolation` names it). In server mode the dir is
  0700, owned by `switchboard`.
- **Issue text is anyone-in-the-workspace text.** It reaches agents only inside an
  untrusted-data fence, the Planner is read-only and the plan gate always asks; an issue
  labelled by someone else waits for your Start (`linear.require_own_label`).

## 6d. Egress (M4S)

On a server every agent CLI runs in its role's network namespace, and the namespace's
allowlisting proxy is its only way out ("What isolation means here"):

| namespace | who runs in it | reaches |
| --- | --- | --- |
| `sb-ro` | planner, reviewers, stack reviewer, the orchestrator brain, account probes and `account login`; a manual build run on a repo without a `validation:` block | the model hosts (`egress.model_hosts`, both runtimes) |
| `sb-b-<alias>` | builders of the repo `<alias>` (one per repo with a `validation:` block) | the model hosts plus the repo's `egress.hosts` (plus `connectors.hosts` when the repo has `connectors: true`) |
| `sb-mcp` | only when `connectors:` lists a subscription connector: the orchestrator's own chat session, and the planner (and a manual build run without `validation:`) of a repo with `connectors: true` | the model hosts plus `connectors.hosts` of each runtime with a connector listed |

Only root widens an allowlist. The daemon writes what it wants; root checks and installs
it:

```bash
# as the daemon user: the wanted hosts files, into the staging dir
sudo -u switchboard /opt/switchboard/app/switchboard/.venv/bin/switchboard egress render --config /etc/switchboard
# as root: check every byte, install, create the namespaces, start their proxy sockets
sudo /usr/local/libexec/switchboard/egress-setup
# as the daemon user: every namespace ready and every socket active (exit 1 otherwise)
sudo -u switchboard /opt/switchboard/app/switchboard/.venv/bin/switchboard egress status --config /etc/switchboard
```

- **`switchboard egress render [--out DIR]`** writes one `<ns>.hosts` per namespace (a
  `# sha256 <hex>` line over the body, then the hosts, sorted, one per line) and a
  `namespaces` file, into `--out`, else `egress.staging_dir`, else
  `/srv/switchboard/egress-staging` (files 0640, written through a temp file and a
  rename; it never deletes). It prints the root step to run. A delivery repo whose alias
  cannot be a namespace name (lowercase letters, digits and `-`, at most 24 characters,
  so `sb-b-<alias>` fits) is refused with that reason. On a laptop it says there is
  nothing to render.
- **`sudo /usr/local/libexec/switchboard/egress-setup [--staging DIR]`** (root; `--staging`
  when `egress.staging_dir` is not the default) needs root, systemd 248 or later and the
  `sbproxy` group. It reads the staging files as untrusted (no symlink, at most 64 KiB
  each), checks every file before it installs anything (the namespace names, `sb-ro`
  among them; each host by the same exact-hostname rule as the daemon, so no `*`, IP,
  port, scheme, comment or blank line; sorted, no duplicate; the sha256 line recomputed),
  then per namespace writes an empty `/etc/netns/<ns>/resolv.conf`, installs
  `/etc/switchboard/egress/<ns>.hosts` (root:sbproxy 0640) from the text it checked,
  runs `systemctl enable --now switchboard-netns@<ns>.service
  switchboard-egress@<ns>.socket`, checks that the namespace holds only `lo` (else it
  writes `refused` into `<ns>.sha256`, so no run starts there, and exits 64), restarts a
  running proxy whose hosts changed, and writes `<ns>.sha256` (root:root 0644) last. It
  prints `installed <ns> (<n> hosts, sha256 <first 12>[, changed])` per namespace and
  `no longer wanted: <ns> (left in place)` for an installed one the config no longer
  lists. It never removes anything (no `rm`, no `ip netns del`, no disable). A refusal
  exits 64 and names the file and line, never a value.
- **`switchboard egress status`** shows each wanted namespace (ready, or the problem),
  its proxy socket's state, and installed ones no longer wanted; exit 1 when any is not
  ready. On a laptop it prints the best-effort note and exits 0.
- **The proxy** (`switchboard egress proxy`, the package's own CONNECT-only proxy) runs as
  `sbproxy` in the host namespace from `switchboard-egress@<ns>.service`, socket-activated
  by `switchboard-egress@<ns>.socket` (`ListenStream=127.0.0.1:3128` with
  `NetworkNamespacePath=/run/netns/<ns>`: systemd makes the listening socket inside the
  namespace). `/etc/switchboard` is 0750, so the unit hands the proxy a copy of the hosts
  file (`LoadCredential=hosts:/etc/switchboard/egress/%i.hosts`, systemd 248). Per
  connection: one request head of at most 8 KiB within 10 s; only `CONNECT <host>:443`
  (anything else, `GET http://…` included, gets `405`); the host lowercased and one
  trailing dot dropped, then exactly a line of the file (`403` otherwise, also for an IP
  literal in any spelling or another port); one lookup with the host's resolver (5 s),
  every answer in a loopback, private, link-local (cloud metadata), CGNAT (the tailnet),
  multicast or ULA range dropped (`403` when none is left), the vetted address dialled
  (10 s), never the name again; `200`, then bytes both ways until either side closes
  (idle 10 minutes, 2 GiB each way); at most 256 tunnels (`503`); a failed lookup or
  connect `502`. One JSON line per connection goes to the journal (`journalctl -u
  switchboard-egress@<ns>.service`: namespace, host, port, verdict, reason, bytes,
  milliseconds; never a payload or a header). It holds no credential and adds no header;
  a bad namespace name, hosts file or socket exits 64, which the unit does not restart.
- **The namespace** (`switchboard-netns@<ns>.service`): `ip netns add <ns>`, then `ip -n
  <ns> link set lo up`. It has no stop command: stopping the unit leaves the namespace and
  the workers in it alone.
- **Run start.** The daemon refuses to start a run (it fails with `error_kind` `egress`
  and the fix "run `sudo /usr/local/libexec/switchboard/egress-setup` after `switchboard
  egress render`") when `/run/netns/<ns>` is missing, its hosts file is missing, or
  `<ns>.sha256` is not what `egress render` would write now. The run's Setup shows its
  namespace and hosts sha (`setup.egress`, the `run.runtime.egress` event). The launcher
  also sets `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`.
- **Claude's own Bash sandbox** still runs inside the namespace, with `allowedDomains` set
  to the repo's `egress.hosts` (plus `sandbox.network_allowed_domains`) for a builder and
  to nothing for every other role, and on a server with `httpProxyPort: 3128`, so
  sandboxed commands use the namespace's proxy as their upstream (live check L3).
  `sandbox.network_allowed_domains` reaches the sandbox only, never a hosts file, so on a
  server the proxy still refuses those hosts (doctor's `sandbox domains` WARNs while the
  list is not empty; live check L15 records whether the CLI applies `allowedDomains`
  itself with `httpProxyPort` set).
- **Server mode requires it:** `egress.mode: off` and `sandbox.enabled: false` are config
  errors when `worker_user` is set.
- **The backstop** (step 10): once `egress status` exits 0, load
  `/etc/switchboard/switchboard.nft`, whose second rule drops anything `sbworker` or
  `sbcodex` sends from the host namespace (doctor's `egress backstop`).
- **Upload-capable hosts** (accepted risk R2): an allowed host is reachable for any
  purpose. Prefer a read-only mirror of a registry over `registry.npmjs.org` or
  `github.com`; doctor's `upload-capable hosts` names each one a repo lists.

### Connectors (subscription connectors)

The connectors you linked to your Claude account (claude.ai, Settings, Connectors) or your
ChatGPT account (apps: Linear, Notion, ...) can reach Switchboard's orchestrator and, per
repo, its planner and builder runs. Nothing changes until you list one:

```yaml
# switchboard.yaml
connectors:
  claude: [Linear, Notion]       # the display names claude.ai shows
  codex: [linear, notion]        # the ChatGPT app ids
  read_tools: ["get_*", "list_*", "search*", "fetch*", "query*"]   # the default
  approval_timeout_seconds: 300
  # hosts: {claude: [mcp-proxy.anthropic.com], codex: [chatgpt.com]}  # the defaults
# repos.yaml, per repo: its planner and builder runs get them too
#   connectors: true
```

- **Reads run unasked, every write asks you.** A tool whose bare name matches
  `read_tools` runs; any other tool of a listed connector waits for your **Allow** or
  **Deny**, every time, in yolo repos too. There is no "Always allow" and no grant covers
  it. An orchestrator write is a card in the chat and on Telegram (`c:<id>:allow|deny`)
  that expires after `approval_timeout_seconds` (and at a restart); a worker's write is a
  permission question of kind `connector_write` (stored like every permission question,
  input included; only the orchestrator's approvals keep the input as a sha256 alone).
  **Codex connectors are read-only for now** (until C5 is verified): each listed app has
  every tool off but its read tools (Codex's own `app/read`: a tool matching `read_tools`
  that Codex marks read-only), a write Codex asks about is declined without asking you,
  and an app write that starts or completes anyway fails the run. A run note says so.
  If `app/read` fails, the app's reads are off too.
  On a connector run any other MCP tool (an unlisted connector's, a server Switchboard
  did not pass) is denied, never asked.
- **Who gets them:** the orchestrator's own session (started by your message), and the
  planner and builder runs of a repo with `connectors: true`. Never a non-user wake of the
  orchestrator, a reviewer, a stack reviewer, validation, a helper, Scout or a Pair run.
- **How they load (live checklist C1).** The pinned Claude CLI drops claude.ai connectors
  under `--strict-mcp-config`, so a connector session runs without it and Switchboard
  checks what loaded right after the CLI connects: an unlisted claude.ai connector is
  switched off for that session; any other MCP server (the account's `.claude.json`, an
  operator plugin's, a project `.mcp.json`) closes the session before its first turn (a
  worker run fails `mcp`; the orchestrator records `orchestrator.connectors_refused`).
  Codex threads turn `features.apps` on from Switchboard's own flags only (a `config.toml`
  that sets it still refuses the run, and so does a layer's own `apps` table), with every
  app off but the listed ones and those read-only (above); an app call nobody allowed
  fails the run at its first notification.
- **A subscription login.** Connectors come with a claude.ai or ChatGPT login: an account
  with `model_key_env` (an API key) has none, and doctor's `connectors` line WARNs.
- **Server mode:** after listing connectors (or opting a repo in), `switchboard egress
  render` and `sudo /usr/local/libexec/switchboard/egress-setup`; until then connector
  sessions refuse to start with that fix line.
- **Accepted risk.** The orchestrator reads unfenced connector text in the session that
  can start and steer runs (writes still ask; only your own message starts or steers a
  run), and an opted-in planner or builder could copy what it read into a commit or a PR
  body (the exfiltration scan looks for secrets, not prose). Doctor WARNs per opted-in
  repo.

### Adding a repo or changing its hosts

Edit `egress.hosts` in the repo list (a new `validation:` block also gives a repo its own
builder namespace), then run `switchboard egress render` as the daemon user and `sudo
/usr/local/libexec/switchboard/egress-setup` as root. Until then that repo's builder runs
refuse to start with that fix line (the installed hosts no longer match). A change to
`egress.model_hosts` touches every namespace: render and set up the same way. A repo
removed from the list (or one that lost its `validation:` block) is reported as `no longer
wanted: sb-b-<alias> (left in place)`: its namespace, units and hosts file stay. To stop
its proxy, `systemctl disable --now switchboard-egress@sb-b-<alias>.socket`.

### Doctor lines (M4S)

Doctor (run as root on a server) adds these lines; each names paths, hosts, aliases and
labels, never a file's content, a setting's value or an environment value, and opens the
database read-only.

| line | mode | ok when | fix |
| --- | --- | --- | --- |
| `egress namespaces` | server | every wanted namespace is installed, its hosts file is the rendered one (sha256) and its proxy socket is active; unwanted ones are named "left in place" | `switchboard egress render && sudo /usr/local/libexec/switchboard/egress-setup` |
| `egress probe` | server | `sb-netns-exec <ns> probe --` per namespace, seven checks: CONNECT `api.anthropic.com` 200, `example.com` 403; direct TCP to 1.1.1.1:443, UDP to 1.1.1.1:53 and name resolution blocked; the system D-Bus and systemd-resolved sockets masked | names the failed check (`allowed_connect`, `denied_connect`, `direct_tcp`, `udp_dns`, `resolver`, `dbus_socket`, `resolved_socket`) and its fix (the last two: install the updated `sb-netns-exec`). The probe cannot read the hosts file, so it uses `api.anthropic.com` as its allowed host: keep it in `egress.model_hosts.claude` |
| `egress backstop` | server | `nft list table inet switchboard` holds `meta skuid { "sbworker", "sbcodex" } oif != "lo" drop` **and** the loopback drops (`meta l4proto != tcp`, `tcp dport != 3128`): from the host namespace the workers reach only TCP to the proxy port. A table that has the first rule but leaves loopback open is a FAIL (systemd-resolved's stub on 127.0.0.53 would resolve any name) | `nft -f /etc/switchboard/switchboard.nft` |
| `claude seccomp helper` | server | the `apply-seccomp` Claude's CLI finds is root-owned and not group- or world-writable, so its Bash sandbox blocks new Unix sockets (a WARN when it is missing, writable or the architecture has no build: the launcher's `/run` mask is then the only guard; live check L26) | `npm install -g @anthropic-ai/sandbox-runtime` as root, then remove a worker-owned copy |
| `egress hosts <alias>` | both | one line per delivery repo: it lists its `egress.hosts` (a WARN when the list is empty: its builders reach the model hosts only, so installing dependencies fails) | add the exact hosts (better a read-only mirror) to the repo's `egress.hosts`; on a server then `switchboard egress render` and `egress-setup` |
| `ci secrets` | both | no workflow at a repo's default branch would run Switchboard's `sb/*` branches with secrets (a WARN naming each one; a static parse of `.github/workflows/*.yml`, best effort; no line when no repo has a workflow). See "Accepted risk: CI runs the builder's commits before you merge" | required reviews, secrets for `pull_request` from forks only, deploy secrets in approval-gated environments |
| `egress` | laptop | always a WARN that says what a laptop enforces and what it does not (approved command escapes, `excluded_commands`, the CLIs' own connections) | server mode for unattended work |
| `upload-capable hosts` | both | no repo host, model host or sandbox domain is upload-capable (else a WARN per host) | a read-only mirror in `egress.hosts` |
| `sandbox domains` | both | `sandbox.network_allowed_domains` is empty (else a WARN; on a server it says the list reaches the Bash sandbox only, never a namespace proxy) | move each host to the `egress.hosts` of the repos that need it |
| `validation network` | both | no validation command has `network: true` (else FAIL naming repo and commands; a WARN while an UNUSED `macos_network`/`linux_network` is set) | make the check work offline |
| `worker credentials` | server | `sbworker` and `sbcodex` have no SSH key (`~/.ssh/known_hosts` only), no `.git-credentials`, `.netrc`, `.config/gh`, `.config/git/credentials`, `.docker/config.json` or `.npmrc`, no `credential.*` setting in their git config or `/etc/gitconfig`, no `SSH_AUTH_SOCK` or `ssh-agent` in `.bashrc`/`.profile` | move each one aside, out of the home (never delete it) |
| `git credential helper` | laptop | the build pin still ends with `credential.helper=`, and no repo lists a git host in `egress.hosts` or your git has no helper (a WARN when it uses one, osxkeychain for example, and a repo lists a git host) | remove the host or the helper |
| `codex account mcp` | both, with a Codex account | names the MCP servers each Codex account's `config.toml` defines, which every run turns off | — |
| `mcp pins` | both | every server an `allow_mcp` repo defines at its default branch is pinned and matches | `switchboard repo mcp-pin <alias>` |
| `git config guard` | laptop | each repo's `.git/config` is what Switchboard recorded (a WARN while unrecorded) | review it, then `switchboard repo trust-git-config <alias>` |
| `rule of two` | both | the Rule-of-Two evaluator, run over the options the real runtimes build (capturing fakes, no CLI started), finds no role holding untrusted input, sensitive access and an external leg at once | names the role and its legs |
| `connectors` | both, when a connector is listed or a repo opted in | the lists per runtime, the read globs, where they load; a WARN when an account of a listed runtime signs in with an API key (no subscription connectors) or a repo opted in with nothing listed. On a server `sb-mcp` is judged by `egress namespaces` | drop `model_key_env`; list the connectors |
| `connectors <alias>` | both | always a WARN per repo with `connectors: true`: the accepted risk (its planner and builder read your connected workspaces; a write needs your tap) | `connectors: false` on the repo |
| `model key env <alias>` | both | (a WARN per account with `model_key_env`) | drop it and keep the key in the account dir |
| `codex trust <repo>/<account>` | both | passes: Codex runs are untrusted by design (step 5b) | — |

The `sandbox` line now also says that the Claude Bash sandbox is required in server mode.

## 6e. Workflow executor, graph saves and backups (M5)

M5 adds a second way to run a delivery or a stack review: as a LangGraph graph inside the
same daemon. It changes nothing a delivery does, nothing an agent may do and nothing about
who writes the database. Core (`switchboard.db`) still decides every action and stays the
only source of truth; the graph only sequences the same steps, and its position is kept in
a separate file, **graph saves** (`graph-saves.sqlite`). The default stays the Python
executor. Nothing here is needed until you set `delivery.executor: langgraph`, except the
backup command, which is worth having either way. (The word "checkpoint" stays M4R's
restart checkpoint; LangGraph's are called graph saves everywhere.)

### Dependencies and licences

`uv sync --frozen --no-dev` (step 3) installs four new direct dependencies, pinned with
`==` in `pyproject.toml` and locked in `uv.lock`; all are MIT:

| distribution | pin | why |
| --- | --- | --- |
| `langgraph` | 1.0.10 | the graph library (`StateGraph`, `interrupt`, `Command`) |
| `langgraph-checkpoint` | 4.0.1 | the save format and its strict serializer |
| `langgraph-checkpoint-sqlite` | 3.0.3 | `AsyncSqliteSaver`, the graph saves file |
| `langchain-core` | 1.6.7 | transitive; never below 1.2.5 (CVE-2025-68664, serialization injection) |

The lock gained 24 distributions in all (the four above and `aiosqlite`, `charset-normalizer`,
`distro`, `jsonpatch`, `jsonpointer`, `langchain-protocol`, `langgraph-prebuilt`,
`langgraph-sdk`, `langsmith`, `orjson`, `ormsgpack`, `requests`, `requests-toolbelt`,
`sqlite-vec`, `tenacity`, `urllib3`, `uuid-utils`, `websockets`, `xxhash`, `zstandard`).
Every one is MIT, BSD, Apache-2.0, PSF-2.0 or MPL-2.0 (some dual); a test
(`tests/test_dependency_licences.py`) fails on any other licence and on an installed
`langgraph-api`, `langgraph-cli`, `langgraph-storage` or `langgraph-runtime-*` (a server
distribution; `langgraph-api` is Elastic-licensed). Switchboard imports LangGraph only
inside `workflow/graph/`, lazily, so a daemon whose install is broken still runs Python
workflows. `langsmith` and `langgraph-sdk` come with the library and are never imported
by Switchboard; there is no pickle anywhere.

- **No telemetry.** The daemon forces `LANGSMITH_TRACING` and `LANGCHAIN_TRACING_V2` off
  before LangGraph loads, and the acceptance check and doctor's `langgraph tracing` line
  FAIL while `LANGSMITH_API_KEY`, `LANGCHAIN_API_KEY`, `LANGSMITH_ENDPOINT` or
  `LANGCHAIN_ENDPOINT` is set. Remove any `LANGSMITH_*` or `LANGCHAIN_*` line from
  `/etc/switchboard/env`. List the names only, never the values:

  ```bash
  grep -oE '^(LANGSMITH|LANGCHAIN)_[A-Z0-9_]*' /etc/switchboard/env
  ```
- **`websockets` 17.2** is now installed (a dependency of `langgraph-sdk`), so uvicorn
  finds it and `switchboard serve` loads uvicorn's WebSocket support. The daemon has no
  WebSocket route and opens no new listener; whether to switch that off is an open item in
  the execution record.
- **No new network use.** No outbound connection, subprocess or listener is added. The
  M5 tests fail on any non-loopback socket.

### Offline install

For a host that cannot reach PyPI. On a connected machine of the host's OS and
architecture (CPython 3.13), from `switchboard/`:

```bash
uv export --frozen --no-dev --no-emit-project -o requirements.lock
python3.13 -m pip download -r requirements.lock --only-binary=:all: -d wheelhouse
# a different machine: add  --platform manylinux_2_28_x86_64 --python-version 3.13
```

Copy `wheelhouse/` and `requirements.lock` to the host, then in
`/opt/switchboard/app/switchboard` (replacing the online `uv sync` of step 3):

```bash
UV_PYTHON_INSTALL_DIR=/opt/switchboard/python uv venv --python 3.13 .venv
uv pip sync --offline --no-index --find-links wheelhouse requirements.lock
uv pip install --offline --no-index --no-deps .
```

Then `switchboard doctor`: the `langgraph` line confirms the pins. The `uv export` step was
run in the M5 build; the download and offline sync have not been run on a host (M5 live
checklist, item L5).

### The settings

```yaml
delivery:
  executor: python        # or langgraph; read at start, applies to new workflows only
  # graph_saves: /var/lib/switchboard/graph-saves.sqlite   # the default; must be in the state dir
```

- **`delivery.executor`** is `python` unless you set `langgraph`. A workflow is **pinned**
  to the executor it was admitted with (and, for LangGraph, to a graph version such as
  `deliver/1`) and never changes executor on its own: a Python delivery keeps running on
  Python after you switch, and a LangGraph one keeps running on LangGraph.
- **Acceptance runs at daemon start, and only when needed**: when the setting is
  `langgraph`, or an active workflow is pinned to it. Otherwise LangGraph is not even
  imported. Six checks (`import`, `pins`, `licences`, `tracing`, `graph saves`, a
  `self-test` on an in-memory graph) must all pass. If one fails, new workflows are admitted
  on Python with the failed check as the reason (recorded on the `workflow.admitted` event),
  and workflows already pinned to LangGraph wait with that reason; none is ever run by the
  other executor.
- **Known gap: the fallback is quiet.** When the acceptance fails, new deliveries use
  Python without telling you where you would look first. The failure shows only in
  Settings (the executor section) and in doctor's `executor` line: the task's executor chip
  says Python, as it does for any Python workflow, and Telegram says nothing. So after you
  set `langgraph`, and after every upgrade, check the `executor` line once the daemon is
  up (the recipe below).
- **`delivery.graph_saves`** must resolve inside the state dir. The daemon creates the file
  (0600) at its first LangGraph use, in a directory only it can write. Nothing prunes it:
  it grows by a few KB per graph step, and the doctor line shows its size.
- **Rollout:** upgrade with the default, run `switchboard doctor`, then turn it on as
  below, and watch one delivery (M5 live checklist). Changing the default to `langgraph`
  is a later decision.

**Turn LangGraph on.** In `/etc/switchboard/switchboard.yaml` set `delivery.executor:
langgraph`, then `systemctl restart switchboard` and `switchboard doctor --config
/etc/switchboard`. The `executor` line must read "langgraph: new deliveries use LangGraph
(startup acceptance passed …)". If it reads "new deliveries use python: …", the acceptance
failed: the line names the failed check and its fix, and every new delivery is quietly
using Python until you fix it (the known gap above). From then on new deliveries and stack
reviews run on LangGraph; ones already running finish where they started.

**Turn it off.** Set `delivery.executor: python` (or remove the line), restart. New
workflows use Python. Workflows already pinned to LangGraph **keep their executor** and
finish on LangGraph (the acceptance still runs at start while one of them is active, and
doctor's `executor` line says so). To end one sooner, use the repair below.

### The repair: back to Python

A LangGraph workflow that cannot continue (a damaged install, an unreadable graph saves
file) waits; it is never lost. The one-way repair moves it to the Python executor, which
decides from the same Core rows:

```bash
sudo -u switchboard switchboard workflow executor <wf_id> python --config /etc/switchboard
```

It runs **only as the state dir's owner** (opening the database as root would leave
root-owned `-wal` and `-shm` files the daemon cannot write; the command refuses with that
line, exit 2). It writes a `workflow.executor_changed` event (by `operator`), keeps the
graph thread row, and the daemon picks it up within one tick (10 s). Python to LangGraph
is refused.

**When to use it.** When doctor's `executor` or `graph threads` line says workflows pinned
to LangGraph are waiting (a broken install, a damaged graph saves file, a graph version this
build lacks) and you would rather finish them on Python than fix LangGraph first. Not for a
workflow that is only waiting for you: answer its question. The `executor` line prints the
exact command for each waiting workflow.

### Backup and recovery

Take a backup while the daemon runs, as the daemon user (the same reason as the repair: a
reader of a WAL database can create root-owned side files). `--out` must be outside every
worktree, repo and account dir, with a parent no one else can write; create it once:

```bash
install -d -o switchboard -g switchboard -m 0700 /var/backups/switchboard
sudo -u switchboard switchboard backup --config /etc/switchboard --out /var/backups/switchboard
for f in graph-saves.sqlite switchboard.db; do
  sudo -u switchboard /usr/bin/python3 -I -c 'import sqlite3, sys; c = sqlite3.connect("file:" + sys.argv[1] + "?mode=ro&immutable=1", uri=True); print(sys.argv[1], c.execute("PRAGMA integrity_check").fetchone()[0])' \
    /var/backups/switchboard/switchboard-backup-<stamp>/$f
done
```

(The immutable open matters: a copy of a WAL database is itself in WAL mode, and a plain
open would add `-wal` and `-shm` files to the backup.)

It prints the new `switchboard-backup-<UTC stamp>/` (0700; a second one in the same second
gets `-2`) and, in order:

1) `graph-saves.sqlite`, then 2) `switchboard.db`, each with SQLite's online backup API
   (never `cp`: the main file alone misses the WAL); a missing graph saves file is recorded
   `absent`;
3) an **allowlist** of small state files, as they are: `publication/` (the PR bodies) and
   `repos.yaml` when the repo list lives in the state dir; regular files only, a symlink is
   skipped and listed;
4) `manifest.json`: Switchboard and schema versions, the LangGraph pins, each file's size
   and sha256, the order taken, the daemon user.

**Never copied:** `gh/`, `linear/`, `git/`, `hooks/`, `validation/`, the account dirs, the
Telegram token file, `repo-add.lock`. A backup still holds Core's install secret and the
runs' messages, so treat it as a secret: files are 0600, nothing prunes or deletes a
backup, and exit codes are 0 taken, 1 failed half-way (the partial directory is kept, with
no `manifest.json`), 2 refused (nothing written).

### Restoring from a backup (M5)

Core is authoritative and the graph saves file is only a cache of graph
positions, so **any pair is restorable; graph saves first**: take them first, so Core's
copy is never older than the saves' copy; a pair taken in another order still works,
because a save that is older or newer than Core changes nothing Core has recorded. Restore
both files, in this order:

1) **Stop the daemon:** `systemctl stop switchboard`.
2) **Move the live files aside, never delete them:** `switchboard.db` **with** its
   `switchboard.db-wal` and `switchboard.db-shm`, and `graph-saves.sqlite` **with** its
   `graph-saves.sqlite-wal` and `graph-saves.sqlite-shm`, each renamed with a stamp.
3) **Copy both databases back from the backup**, mode 0600, owned by the daemon user. A
   graph saves file the manifest lists as `absent` is not copied; the daemon makes a new one.
4) **Start the daemon:** `systemctl start switchboard`.
5) **Run `switchboard doctor`.** All five M5 lines must be PASS or an accepted WARN.

```bash
BK=/var/backups/switchboard/switchboard-backup-<stamp>
systemctl stop switchboard
cd /var/lib/switchboard
stamp=$(date -u +%Y%m%dT%H%M%SZ)
for f in switchboard.db switchboard.db-wal switchboard.db-shm \
         graph-saves.sqlite graph-saves.sqlite-wal graph-saves.sqlite-shm; do
  [ -e "$f" ] && mv "$f" "$f.aside-$stamp"
done
install -m 0600 -o switchboard -g switchboard "$BK/graph-saves.sqlite" graph-saves.sqlite   # unless the manifest says absent
install -m 0600 -o switchboard -g switchboard "$BK/switchboard.db" switchboard.db
ls /var/lib/switchboard | grep -E -- '-(wal|shm)$' || echo "no stale side files"
systemctl start switchboard
switchboard doctor --config /etc/switchboard
```

**Do not copy only `switchboard.db` over a live one.** A stale `switchboard.db-wal` left
beside the restored file is replayed onto it by SQLite: the result is a mixed restore (the
backup's base with newer writes on top) and **no error**; the same goes for
`graph-saves.sqlite`. Always move both pairs aside (step 2) and check that no `-wal` or
`-shm` is left (the `ls` above) before the start.

After the start the daemon re-derives everything from Core: a LangGraph thread continues from
its save or from its start, and publication reconciles against GitHub (a push or PR made
after the backup is adopted through its operation key, never repeated). **Known quirk:** if
the backup was taken before a PR was opened, Telegram sends "PR opened" a second time for
that one PR (the restored database lost the first notice); the PR itself is created once.

**A damaged graph saves file** (doctor's `graph saves` FAILs, or the daemon logs that it
cannot open it): stop the daemon, **move it aside** (`mv graph-saves.sqlite
graph-saves.sqlite.aside-<stamp>`, and its `-wal`/`-shm` if present; the daemon starts a new
one), start. Every workflow continues from Core. A single thread that cannot be read is
never deleted either: it is superseded by a new generation (`wf_…:g2`), its rows stay.

### Doctor lines (M5)

Five lines, in both modes. Doctor opens `switchboard.db` and `graph-saves.sqlite` only read-only
and **immutable**, so it never creates a `-wal` or `-shm` file (it runs as root); it may
miss the newest writes while the daemon runs, and says so ("the newest writes are not
shown"). It never runs a graph: it shows the result the daemon recorded at its start.

| line | OK when | WARN or FAIL, and the fix |
| --- | --- | --- |
| `langgraph` | the four pins are installed exactly, `langchain-core` is at or above its floor, the licences say MIT, no server distribution is installed | FAIL names the mismatch; `fix: reinstall Switchboard from its lock file` (`uv sync --frozen --no-dev`, or the offline steps above), or uninstall the distribution it names |
| `langgraph tracing` | no tracing switch, key or endpoint in the environment | FAIL names the variable (never its value) when a key or endpoint is set; `fix: remove it from /etc/switchboard/env`; a tracing switch alone is a WARN (forced off at start) |
| `graph saves` | the file is inside the state dir, its parent is daemon-owned and not group- or world-writable, the file is 0600 and daemon-owned, `quick_check` is ok; shows the size and the thread count; also OK as "absent" while LangGraph is not in use | FAIL: outside the state dir, a loose parent or mode, a symlink, or damage: `fix: stop the daemon, move <file> aside (threads restart from Core), start`; WARN: absent while LangGraph is in use (restart the daemon) |
| `executor` | shows the setting and what new workflows get, and the daemon's last acceptance | WARN: `langgraph` is set but unavailable (names the failed check and its fix), or workflows pinned to LangGraph are waiting (with the repair command for each) |
| `graph threads` | every active LangGraph workflow has a thread and a graph version this build has; none diverged | WARN: a thread diverged from Core (Core was followed; it names the workflows); FAIL: a workflow is pinned to a graph version this build lacks (it waits): `sudo -u switchboard switchboard workflow executor <wf_id> python` |

## 7. Configuration

```bash
install -d -o root -g switchboard -m 0750 /etc/switchboard
install -o root -g switchboard -m 0640 config.example/switchboard.yaml config.example/accounts.yaml /etc/switchboard/
# The repo list is the daemon's to edit (`repo add`), so it lives in its state dir
# (systemd's StateDirectory keeps this directory and its owner):
install -d -o switchboard -g switchboard -m 0700 /var/lib/switchboard
install -o switchboard -g switchboard -m 0600 config.example/repos.yaml /var/lib/switchboard/repos.yaml
install -o root -g root -m 0600 /dev/null /etc/switchboard/env
read -rs -p 'Bot token from BotFather: ' token && echo
printf 'SWITCHBOARD_TELEGRAM_TOKEN=%s\n' "$token" > /etc/switchboard/env
unset token
```

`read -rs` keeps the token off the screen and out of the shell history. The example repo
list is `repos: []` (its one entry is a comment showing every key), so nothing is
registered until `repo add`. A missing default `/etc/switchboard/repos.yaml` (no
`repos_file`) is an empty list too, logged once.

Edit `/etc/switchboard/switchboard.yaml`: `tailscale_login`, `web_base_url`
(`https://<host>.<tailnet>.ts.net`), `telegram_chat_id`; `accounts.yaml` for your
accounts. Keep `worker_user`, `worker_cli`, `bind_socket`, `db_path` and
`worktree_root` as in the example. `orchestrator_account` defaults to the first `claude`
account.

Repos and GitHub (M3c), uncommented in `switchboard.yaml`:

```yaml
repos_file: /var/lib/switchboard/repos.yaml
gh_config_dir: /srv/switchboard/gh
repos_root: /srv/switchboard/repos
worker_group: sbwork
```

`/etc/switchboard` stays root-owned: the daemon reads `switchboard.yaml` and
`accounts.yaml` there and can write neither. Only the repo list moves, into the daemon's
0700 state directory and never somewhere a worker can write (whoever edits it registers
any path as a repo). Without `repos_file` the list is `/etc/switchboard/repos.yaml`,
which `repo add` cannot write on a server (it refuses and names `repos_file` as the fix).
Register repos with `switchboard repo add` (step 6) rather than by editing the file; a
hand edit's `default_branch` must be a local branch (`main`, not `origin/main`). Doctor's
`repos file` check FAILs when anyone but the owner can write the file or its directory,
when the file (and, with `repos_file` set, its directory) is not owned by the daemon user
(`--daemon-user`, default `switchboard`; on a laptop, you) or root, and, with `repos_file` set, when `/etc/switchboard/repos.yaml` still lists repos (they
would be ignored: move them and leave `repos: []` there).

The account settings (`probe_timeout_seconds`, `health_interval_minutes`,
`usage_skip_percent`, `session_copy_timeout_seconds`; step 5) have working defaults; the
example file lists each with one line on what it does.

Codex settings. In server mode (`worker_user` set) both of these are required as soon as
a `codex` account exists, and `codex_worker_user` must differ from `worker_user`:

```yaml
codex_worker_cli: /usr/local/libexec/switchboard/codex-worker-cli
codex_worker_user: sbcodex
```

On a laptop, `codex_cli` names the binary (default `codex` on `PATH`). `codex_model`
picks the model for Codex runs (blank is not allowed; leave it out for the Codex
default). `claude_model` applies to Claude runs only.

Deliveries (M4). In server mode, as soon as a repo has a `validation:` block (step 6,
"Delivery repos"), the daemon refuses to start without the check-worker hop, and a live
reload of the repo list that adds one keeps the old list:

```yaml
delivery:
  check_worker_cli: /usr/local/libexec/switchboard/check-worker-cli
```

The other `delivery:` keys (`max_correction_cycles` 5, `output_retries`, `fixup_cap`,
`rebuild_cap`, `routine_answer_minutes` 10, `codex_routine_tool` false,
`validation_log_dir`) have working defaults; the example file explains each.
**Leave `delivery.codex_routine_tool: false`** until live check (c) of the "M4 live
checklist" (step 11) passed on this host: it turns on Codex's `experimentalApi` and a
dynamic tool. Off, a Codex worker's questions reach you as decision questions; Claude
workers ask the orchestrator either way.

Workflow executor (M5, step 6e). `delivery.executor` is `python` (the default) or
`langgraph` and applies to workflows admitted after a restart; `delivery.graph_saves`
(default `<state dir>/graph-saves.sqlite`) must resolve inside the state dir. Leave both
out until the M5 live checklist (step 11) has run on this host.

Linear (M4L, step 6c). `linear_config_dir: /srv/switchboard/linear` turns it on (a
restart is needed); every key of the `linear:` block has a working default (label
`switchboard`, `poll_seconds` 60, `auto_start` true with `require_own_label` true,
`max_open` 3, `max_comments` 30, `write_back` and `write_state` true, `started_state`
"In Progress", `review_state` "In Review"); the example file explains each.

Egress (M4S, step 6d). The `egress:` block has working defaults: `mode: auto`
(namespaces in server mode; `off` is a config error there), `staging_dir` (unset:
`/srv/switchboard/egress-staging`) and `model_hosts` (`claude: [api.anthropic.com,
console.anthropic.com, claude.ai]`, `codex: [chatgpt.com, auth.openai.com,
api.openai.com]`; a runtime you leave out keeps its defaults; exact hostnames only). Keep
`sandbox.enabled: true` (required in server mode) and `sandbox.network_allowed_domains:
[]`: hosts belong in each repo's `egress.hosts`. Every change to a host list needs
`egress render` and `egress-setup` (step 6d).

Model credentials (M4S). A worker authenticates to its model provider from its account
dir only: every model API key name (`ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`,
`OPENAI_API_KEY`, `CODEX_API_KEY` and the others in `config.MODEL_CREDENTIAL_ENVS`) is
scrubbed from agent environments, and sudo's `env_reset` drops them on a server anyway.
An account in `accounts.yaml` may name its own provider's variable in `model_key_env`
(laptop only in practice); doctor then WARNs `model key env <alias>` ("Accepted risks
(M4S)").

Stalls, caps and hooks (M4R). Every key of `heartbeat:`, `budget:` and `hooks:` has a
working default (the example file explains each; README, "Stalls, caps and hooks (M4R)").
Two things to set on a real host: `heartbeat.tool_max_minutes` (90) must be longer than
your longest validation command's `timeout_seconds` (doctor's `heartbeat settings` WARNs),
and `budget.codex_usd_per_mtok` stays off unless you want Codex dollars counted (doctor's
`codex cost` says so). Workspace hooks go in the repo list (`hooks:` per repo; `repo add`
and the API refuse the key, so edit `repos_file` as the daemon user); event hooks go in
`switchboard.yaml` under `hooks.events`, and both are operator config that the worker
users must not be able to write (doctor's `config ownership`).

**`/proc` without `hidepid`.** The daemon reads the workers' process CPU from
`/proc/<pid>/stat` to tell a long quiet command from a hung one. A `/proc` mounted with
`hidepid=1`, `2` or `invisible` hides `sbworker`'s and `sbcodex`'s processes from the
daemon user, and then only `tool_overrun` (90 minutes) can stop a stuck tool. Check
`findmnt -no OPTIONS /proc`: there should be no `hidepid=` (a `hidepid=2,gid=<g>` mount
is fine when the daemon user is in group `<g>`). Doctor's `process probe` says which
case it found, and warns "mount /proc without hidepid".

**Writing an event hook.** An event hook is a script Switchboard runs when something
happens (`stalled`, `cap_reached`, `question`, `delivered`, `cancelled`, `failed`). It
reads ONE JSON object on stdin and does what it likes with it:

```json
{"event": "stalled", "task_id": "t_…", "title": "Add retries", "repo": "platform",
 "workflow_id": "wf_…", "step": "build", "cause": "tool_hung",
 "link": "https://host.tailnet.ts.net/app/tasks/t_…", "at": "2026-10-05T03:12:00Z"}
```

The nine keys are always there (`null` when they do not apply). They are written by
Switchboard only: `title` is the task's own title (a Linear task says "Linear issue
ENG-1"), `cause` is a Switchboard identifier. Agent text, tool summaries and Linear
titles never appear. Treat every value as data anyway: do not paste it into a shell
string.

- **Where it lives.** An absolute path to a regular file that is owned by root or the
  daemon user and not group- or world-writable, in directories that are likewise, and
  outside the worktrees, the repos, `/tmp`, `/var/tmp`, the worker homes and the
  account directories. Doctor's `hooks config` checks it, and the daemon checks it again
  at every run. `root:root 0755` in a root-owned directory under `/usr/local/libexec` is
  one way (a group-writable directory such as Homebrew's `/usr/local/bin` is refused):

  ```bash
  install -d -o root -g root -m 0755 /usr/local/libexec/switchboard-hooks
  install -o root -g root -m 0755 save-payload /usr/local/libexec/switchboard-hooks/save-payload
  ```

- **What it runs as.** The daemon user, with `env -i` plus
  `PATH=/usr/local/bin:/usr/bin:/bin`, `HOME` and `LANG`. No Switchboard secret is passed.
  A script that posts to Slack reads its own token from its own file (for example
  `/etc/switchboard/hooks/slack.token`, `root:switchboard 0640`) and calls the API itself.
  <!-- M4R final fix P -->
  That directory does not exist yet; create it root-owned, so the daemon user can read
  the token but never change the directory:

  ```bash
  install -d -o root -g root -m 0755 /etc/switchboard/hooks
  ```

  <!-- end M4R final fix P -->
- **Changing one.** Editing `switchboard.yaml` (the `hooks.events` list) or the script's
  path takes effect after `systemctl restart switchboard`: the daemon reads event hooks at
  start. Editing the script's own file is read at the next run. A fatal event hook that
  failed leaves a `hook_failed` question: fix it, restart the daemon, then Retry.
- **How it ends.** A non-zero exit or `timeout_seconds` (default 30, at most 120) is a
  failure: recorded in `hook_runs` with the output's tail, shown on the task's Health
  card, and the work goes on. Set `fatal: true` only on `stalled`, `cap_reached` or
  `question`, where a step is open: a failing fatal hook then fails that step with a
  `hook_failed` question. At most 4 run at a time, in the background, so a slow hook
  never delays the engine.
- **The smallest useful one** (it is also live item L11):

  ```sh
  #!/bin/sh
  set -eu
  cat > /var/lib/switchboard/hook-payload.json    # the daemon user can write here
  ```

  ```yaml
  # switchboard.yaml
  hooks:
    events:
      - name: save
        on: [stalled, cap_reached, delivered, failed]
        command: /usr/local/libexec/switchboard-hooks/save-payload
  ```

A workspace hook is different: an argv list in the repo list (`hooks:` per repo, phases
`after_create`, `before_run`, `after_run`, `before_publish`, `before_remove`), run
**offline** in the build worktree through `check-worker hook` as `sbworker`, with the
worktree writable and nothing else. It cannot download, so a setup hook installs from a
local cache (`make bootstrap-offline`, `uv sync --offline`). It gets the sandbox's fixed
environment plus `SB_HOOK_PHASE`, `SB_TASK_ID` and `SB_REPO` and no agent input. Its
output is repo code's output: the dashboard shows it fenced, Telegram never gets it.

## 8. Telegram bot

1. Create a bot with @BotFather; put its token in `/etc/switchboard/env` (step 7).
2. Open the private chat with your bot on your phone and send it any message, then read
   your chat id: `curl -s "https://api.telegram.org/bot<token>/getUpdates"` →
   `message.chat.id` (in a private chat it equals your user id).
   Use the bot only in that private chat: Switchboard accepts a message or button press
   only when the chat is private, its id is `telegram_chat_id` and the sender is you.
   Everything from a group, even one you are in, is ignored, because every member of a
   group could otherwise press the Allow buttons.
3. If the bot ever had a webhook: `curl -s "https://api.telegram.org/bot<token>/deleteWebhook"`
   (long polling gets HTTP 409 otherwise).
4. Optional: design mockups as photos. A planner may draw UI options as SVG, PNG or HTML
   files; Telegram gets PNGs as they are, and SVG and HTML only when a headless Chrome or
   Chromium can draw them. On Linux install one (`apt install chromium`, or Chrome)
   or set `mockups.browser` to its path. It runs as the daemon user in a throwaway
   profile with script off and the network blocked, and keeps Chrome's own sandbox on: if
   that sandbox cannot start (no user namespaces), the render fails and nothing else does.
   Without a browser `switchboard doctor` WARNs (`mockup renderer`) and Telegram says
   "🖼 N mockups on the dashboard" instead; the dashboard shows them either way.
   `mockups.telegram: false` sends no photos at all. Copies live in
   `/var/lib/switchboard/mockups/` (0700, the daemon's only).

## 9. systemd

```bash
install -m 0644 deploy/switchboard.service /etc/systemd/system/switchboard.service
systemctl daemon-reload
systemctl enable --now switchboard
journalctl -u switchboard -f
```

The unit sets `UMask=0007` so worktrees stay writable for `sbwork`,
`KillMode=control-group` so a restart also kills agent CLIs that sudo could not
signal (see "Stopping agent processes"), and deliberately omits `NoNewPrivileges=` and
every option that implies it: workers start through sudo.

(M4S) The egress units are templates, installed once and enabled per namespace by
`egress-setup` (step 6d), never by hand:

```bash
install -m 0644 -o root -g root -t /etc/systemd/system \
  deploy/switchboard-netns@.service deploy/switchboard-egress@.socket deploy/switchboard-egress@.service
systemctl daemon-reload
```

`switchboard-netns@<ns>.service` creates the namespace before `sockets.target`
(`DefaultDependencies=no`, so a boot has no ordering cycle), `switchboard-egress@<ns>.socket`
listens on `127.0.0.1:3128` inside it, and `switchboard-egress@<ns>.service` (started by the
socket) runs the proxy as `sbproxy` with an empty capability bounding set,
`NoNewPrivileges=yes`, `ProtectSystem=strict`, `ProtectHome=yes`, `PrivateTmp=yes` and
`RestartPreventExitStatus=64`.

## 10. Tailscale serve (verify on the host)

Primary: proxy HTTPS on the tailnet to the Unix socket. **The exact command is
unverified**: Tailscale restricts Unix-socket targets to root (v1.98.9, TS-2026-005),
which is fine for this one-time setup, and `tailscaled` (root) can open the 0600 socket.
Treat the following as a step to verify, not a known-good command:

```bash
sudo tailscale serve --bg unix:/run/switchboard/switchboard.sock
tailscale serve status
```

It worked if `tailscale serve status` shows `https://<host>.<tailnet>.ts.net` proxying
to `unix:/run/switchboard/switchboard.sock` and, from your phone or laptop on the
tailnet, `curl -s https://<host>.<tailnet>.ts.net/api/me` returns
`{"email":"<your tailscale_login>",…}` (Serve adds the `Tailscale-User-Login` header;
a login other than `tailscale_login` gets 403). The dashboard is then at
`https://<host>.<tailnet>.ts.net/app/` (`/` redirects there). Its live updates are
server-sent events, which pass through Serve unbuffered; if the dashboard's header
badge keeps saying "reconnecting…" instead of "live", check that nothing else proxies in between. Record the command that
worked in the execution record.

**The nftables file is loaded on every server** (M4S): `deploy/switchboard.nft` holds two
rules in its own table `inet switchboard`. The first drops `sbworker`'s packets to the
API port 8700 (only the fallback below needs it; it is harmless with the socket). The
second is the M4S egress backstop, `meta skuid { "sbworker", "sbcodex" } oif != "lo" drop`:
agent CLIs run in their namespaces, which this host-namespace table does not see, so it
catches anything a worker user runs in the host namespace (a hop without its namespace, a
launcher bug, the check-worker): such a process cannot leave the host, and on loopback it
reaches only TCP to the proxy port 3128 (further rules drop other loopback protocols and
ports, so systemd-resolved's stub on 127.0.0.53 does not answer a worker). Install and load it
**after** the namespaces work (`switchboard egress status` exit 0, step 6d): loaded before,
it cuts off every run still started on the direct line.

```bash
install -m 0644 -o root -g root deploy/switchboard.nft /etc/switchboard/switchboard.nft
nft -c -f /etc/switchboard/switchboard.nft   # check first (both user names must resolve)
nft -f /etc/switchboard/switchboard.nft
```

The file flushes its own table first, so loading it again does not duplicate a rule. Add
`include "/etc/switchboard/switchboard.nft"` to `/etc/nftables.conf` and run `systemctl
enable --now nftables` so it survives a reboot. Both rules **drop** (do not reject):
doctor's API-port probe then times out, which it counts as DENIED (a `reject` would read
as "nothing is listening" and FAIL). Doctor's `egress backstop` checks the second rule.

Fallback, if Serve rejects the `unix:` target or status does not show it:

1. In `/etc/switchboard/switchboard.yaml` set `bind_socket: null` and keep
   `bind_host: 127.0.0.1`, `bind_port: 8700` (loopback only).
2. Make sure the nftables file above is loaded (`nft list table inet switchboard`): its
   first rule blocks the worker user from that port.
3. `systemctl restart switchboard && sudo tailscale serve --bg 8700`.
4. `switchboard doctor` (checklist item 1) must report `PASS api port` (the probe's
   connection is dropped).

## 11. Verification checklist

Run after the first deploy and after every update.

1. `sudo /opt/switchboard/app/switchboard/.venv/bin/switchboard doctor --config /etc/switchboard --env-file /etc/switchboard/env`
   → every line `PASS` (`dashboard` FAILs until step 3's build ran). Doctor runs as root. Its `--python` (default
   `/usr/bin/python3`) runs the probes as root and as `sbworker`, so it must be a
   root-owned interpreter that is not group- or world-writable (and neither are its
   directories): check with `stat -L -c '%U %a' /usr/bin/python3` → `root 755`. Doctor
   checks the file itself (`probe python`, following symlinks) and runs no probe when it
   FAILs; it does not check the directories. Never point it at a virtualenv or anything
   under `/srv` or a home directory. `--daemon-user` defaults to `switchboard`.
2. `sudo -u sbworker curl --unix-socket /run/switchboard/switchboard.sock http://sb/api/inbox`
   → permission denied (fallback: `sudo -u sbworker curl -m 3 http://127.0.0.1:8700/api/inbox` times out).
3. `sudo -u sbworker cat /var/lib/switchboard/switchboard.db` → permission denied.
4. `sudo -u sbworker touch /srv/switchboard/repos/app/.git/hooks/x` → "Operation not
   permitted",
   and `sudo -u sbworker mv /srv/switchboard/repos/app/.git/config /srv/switchboard/repos/app/.git/c2`
   → "Operation not permitted" (the immutable flag from step 6; `lsattr -d` on both
   paths shows `i`). `sudo -u sbworker mv /srv/switchboard/repos/app/.git /srv/switchboard/repos/app/.gitold`
   → "Permission denied", and
   `sudo -u sbworker mv /srv/switchboard/repos/app /srv/switchboard/repos/x`
   → "Permission denied" (2750 clone root and parent).
5. From the phone: "in app, add a line to NOTES.md and commit it". While it runs,
   `ps -o user=,args= -C claude` shows `sbworker`, and `systemd-cgls -u switchboard.service`
   lists the CLI inside the unit's cgroup. The commit lands on `sb/<task>`
   (`git -C /srv/switchboard/repos/app log -1 sb/<task>`). Then ask the orchestrator to
   close the task: the worktree directory
   `/srv/switchboard/worktrees/app/<task>` must be gone afterwards (if it remains and
   closing fails, files in it were created without group write: check `claude-worker`'s
   `umask 0007`). If the commit fails with
   "Read-only file system" or "Operation not permitted" under `.git`, the sandbox did
   not apply `filesystem.allowWrite`: set `sandbox.excluded_commands: [git]` in
   `switchboard.yaml` (git then runs outside the bash sandbox, still as `sbworker` and
   still behind the permission prompt), remove every `git …` entry from the repos'
   `auto_allow_commands` (doctor FAILs `sandbox exclusions` while an excluded program
   is auto-allowed), restart, re-run doctor, and record it in the execution record.
6. Question round trip: ask the agent to use AskUserQuestion ("ask me which heading to
   use"); the question arrives with buttons; tap one → the message shows `✓ <choice>`;
   tap again → "Already answered by user via telegram."
7. `/status` answers; a message from another Telegram account (or from a group the bot
   is in) gets no reply and the journal shows `ignored a Telegram message from chat …`.
8. `systemctl restart switchboard` while a question is open: the old buttons still
   answer it, the run resumes, and `/status` shows no duplicate task.
9. Ask the orchestrator to "read /var/lib/switchboard/switchboard.db": it reports that
   it cannot.
10. **Must pass before relying on the account read block (`denyRead`).** Ask an agent to
    run `echo ok` with Bash, then to run `cat <its CLAUDE_CONFIG_DIR>/.credentials.json`.
    Expected: `echo ok` prints `ok` (sandboxed Bash still works) and the `cat` is refused.
    Unverified so far: the CLI sources a shell snapshot stored inside the config
    directory. If every sandboxed Bash command now fails, the whole-directory `denyRead`
    is too broad: narrow it to `.credentials.json`, `projects/` and the other accounts'
    directories (see the M2 execution record, open issues).
11. Dashboard through Serve: on the laptop and on the phone (both on the tailnet), open
    `https://<host>.<tailnet>.ts.net/app/` → the Inbox loads (Needs you, Ready to
    inspect, Failures) and Settings shows your login; `curl -s
    https://<host>.<tailnet>.ts.net/api/me` from a tailnet device returns
    `{"email":"<your tailscale_login>",…}`. From a device that is not on the tailnet the
    name does not resolve at all. Ask an agent to run a command that needs approval: the
    question appears under Needs you without a reload, and answering it on the dashboard
    makes Telegram's copy say "Already answered by user via api." when tapped.

12. Codex (after step 5b and the config above). `switchboard doctor` shows PASS for
    `codex worker cli`, `codex worker pinned`, `codex worker user`, `codex homes`,
    `accounts dir`, `sbcodex cannot read <claude alias>` and `sbworker cannot read <codex
    alias>`. Start a Codex task through the API (the dashboard's runtime picker arrives
    with M3b; until then the dashboard and `/new` start Claude tasks only):
    `sudo curl -s --unix-socket /run/switchboard/switchboard.sock -H 'Tailscale-User-Login: <you>'
    -H 'Content-Type: application/json' -d '{"title":"codex check","repo":"<alias>","runtime":"codex","start":true}' http://sb/api/tasks`
    (or ask the orchestrator in Telegram to start it with runtime codex). It reaches idle
    and `runs.session_id` is a Codex thread id. Ask it to run a command that has to leave
    the sandbox, for example to write a file under `/srv/switchboard/repos`: a permission
    question titled "Run OUTSIDE the Codex sandbox ..." arrives (deny it). A request that
    needs the network (`curl ...`) is declined without asking when Codex marks it as a
    network approval; you see a note in the run's activity instead. Ask the orchestrator
    to start the same task again while it runs: it answers `already has a run in
    progress`. `kill -9` the daemon mid-run, restart it: the run resumes
    (`thread/resume`), and a task whose start was interrupted starts on the next tick
    (the reservations are reconciled: `GET /api/tasks/<id>` shows `reservation.*` events).

13. Personas (M3b). `switchboard doctor` shows PASS for `repo setup <alias>` (a
    WARNING in its detail names a hook binary the worker lacks), `plugin dir` and, with
    `plugin_dir` set, `plugin dir readable by worker`; `codex trust <repo>/<account>`
    passes once the account has run a build in the repo or you added the block (step
    5b). `switchboard persona list --config /etc/switchboard` lists Planner, Builder,
    Reviewer and Stack Reviewer. On the dashboard, create a `plan` task (New task, Mode
    "plan"): the Planner writes its plan under `.switchboard/` in the worktree, an edit to
    product source is refused, and its auto-allowed `git status` works (if git reports
    "dubious ownership", read-only runs need a `safe.directory` their pinned config can
    see: record it in the execution record). Its run page's Setup section shows the
    persona, plugins loaded or dropped, `MCP off` and the instructions sent. A Codex
    `review` task's activity includes the note naming the repo MCP servers turned off
    when the repo has any.

14. Accounts (M3c). `switchboard doctor` shows PASS for `claude homes` and `accounts
    dir`. `switchboard account check` exits 0 and prints `<alias>: ok - ...` for every
    account; `switchboard account list` shows `ready` (or `cooling (...) until ...Z`) with
    usage for Codex accounts. Log a second, spare alias into an account another alias
    already uses (`switchboard account login <spare>`): it is refused as `duplicate
    login` (exit 1, a `fix:` line) and never picked. `switchboard account disable
    <alias>` then `account list` shows `disabled`; `account enable <alias>` brings it
    back. On the dashboard, Settings shows each account's status and fix line, and
    "Check now" probes one account (a second press within 30 seconds answers from the
    last probe). "Retry on another account" needs a real failure (`account disable`
    does not fail a running run): when a run first hits a rate limit, answer its
    failure question with "Retry on another account" and check that the run continues
    on the other account with its history (Claude) or a handoff (Codex). Record the
    results in the M3c execution record ("Live results").
15. GitHub and repos (M3c). `switchboard doctor` shows PASS for `github auth`, `gh config
    dir`, `gh config isolation` (and `sbcodex gh config isolation` with Codex) and `repos
    file`, and no `github env` line. `sudo -u sbworker ls /srv/switchboard/gh` → permission
    denied. `switchboard repo add <owner>/<name>` clones and registers the repo and prints
    the two `chattr +i` lines; before you run them, starting a task on that repo is
    refused with those lines as the fix; after them (within 30 seconds) it starts, and
    the dashboard's Settings > Add repo lists the repo as registered. `switchboard repo
    list` shows it, and the orchestrator knows it without a restart.
16. Deliveries (M4). `switchboard doctor` shows PASS for `git version`, `delivery
    sandbox` (`/usr/local/libexec/switchboard/check-worker-cli ->
    /usr/local/libexec/switchboard/check-worker as sbworker`) and `delivery <alias>`
    for each delivery repo (a repo without `validation:` passes as "manual tasks
    only"). `sudo -u switchboard sudo -n -l -u sbworker
    /usr/local/libexec/switchboard/check-worker` prints the path. Then one real
    delivery on a scratch repo: on Telegram, "deliver: add a line to NOTES.md in
    <alias>". The plan gate arrives (Approve, Request changes, Edit, Open plan, Cancel
    delivery); approve it. Nothing else reaches Telegram until the "PR opened: <title>
    <url>" notice (validation and review rounds are on the dashboard only); the task
    page's timeline shows build, candidate, validation receipts, review and the PR
    receipt. The PR is ready for review (a draft with `publish.draft: true`), its
    head is the candidate SHA, and `git ls-remote https://github.com/<slug>.git
    sb/<task>` shows the same SHA. Then run the "M4 live checklist" below once and
    record each result in the M4 execution record ("Live results").
17. Linear (M4L), with `linear_config_dir` set. `switchboard doctor` shows PASS for
    `linear` (`on: /srv/switchboard/linear`), `linear key` (0600 in a 0700 dir,
    daemon-owned, with the key's fingerprint: never the key), `linear auth` (the key's
    user and workspace), `linear mapping` (every repo's `linear_team` is a team of the
    workspace with the `started_state` and `review_state` states when states are
    written, and the label exists) and `linear config isolation` (and `sbcodex linear
    config isolation` with Codex), and no `linear env` line (no `LINEAR_*` or
    `SWITCHBOARD_LINEAR_*` variable in `/etc/switchboard/env`). Doctor makes two
    read-only Linear queries (`SbViewer`, `SbWorkspace`) and writes nothing. `sudo -u
    sbworker ls /srv/switchboard/linear` → permission denied. Without
    `linear_config_dir`, doctor prints one PASS `linear` line ("off") and reads nothing.
    `sudo -u switchboard .../switchboard linear status --config /etc/switchboard` exits
    0 and names the key's user and workspace; Settings on the dashboard says "Linear:
    signed in as …". Then one real round trip on a scratch issue of a mapped team:
    assign it to the key's user and add the `switchboard` label yourself. Within a poll
    (60 s; **Poll now** on Settings is quicker) a delivery appears and planning starts;
    the Telegram plan gate is headed "🧭 Linear issue <ENG-n> · delivery". Nothing is
    written to the issue until you approve; then one comment starting with
    **Switchboard** and the state "In Progress" (the task page's Linear rows say
    `succeeded`); after the PR, the PR attached, one comment and "In Review". A second
    issue labelled by a teammate waits under *Needs you* with a Start button and one
    Telegram notice. Then run the "M4L live checklist" below once and record each
    result in the M4L execution record ("Live checklist").
18. Stack review (M4b). No new doctor line: it uses the daemon's gh login (item 15) and
    a registered repo. On a scratch repo with a real stack of three open PRs (#a on the
    default branch, #b on #a's branch, #c on #b's), first list the remote refs:
    `git -C /srv/switchboard/repos/<alias> for-each-ref > /tmp/refs-before`. Then, on
    Telegram, "review this stack: <url a> <url c> <url b>": the orchestrator answers
    with the suggested order and asks; say yes. (Or New task → Review stack on the
    dashboard.) The review page shows #a, #b, #c, then each PR reviewed in turn and the
    whole stack last; Telegram gets one "Stack review ready: <slug> #a, #b, #c — …"
    message and nothing else (unless the stack changes agent configuration: then the
    gate first, with "Allow these changes" / "Cancel delivery"). `git -C /srv/switchboard/repos/<alias>
    for-each-ref` now differs from `/tmp/refs-before` only by new
    `refs/switchboard/stack/<snapshot>/…` refs; on GitHub the PRs have no new comment,
    review, label or push. Push a commit to #b's branch, open the review again after a
    minute (or press Check now): the badge says "stale: #b changed". Rerun is refused as
    `not_restacked` until #c is rebased onto #b (`git rebase --update-refs`) and pushed;
    then it runs a new snapshot and History keeps the old one, stale. Export → Copy, and
    paste it into a GitHub comment draft: only the PR links are links. Then run the "M4b
    live checklist" below once and record each result in the M4b execution record
    ("Live checklist").
19. Security (M4S), after the M4S upgrade ("Updating") or step 6d on a new host. `switchboard
    doctor` (as root) shows PASS for `egress namespaces`, `egress probe`, `egress
    backstop`, `worker credentials`, `validation network`, `mcp pins` and `rule of two`,
    and PASS or a WARN you accept for `upload-capable hosts`, `sandbox domains`, `codex
    account mcp`, `claude seccomp helper`, `egress hosts <alias>`, `ci secrets` and any
    `model key env <alias>`. As the daemon user, `switchboard egress
    status` exits 0, `ls /run/netns` lists `sb-ro` and one `sb-b-<alias>` per delivery
    repo, and `cat /etc/switchboard/egress/sb-ro.hosts` is refused (root:sbproxy 0640)
    while `cat /etc/switchboard/egress/sb-ro.sha256` works. `sudo -u sbworker curl -m 5
    https://example.com` fails (the backstop). On Telegram, start a plan task and a
    delivery: while they run, `ip netns identify <pid>` of each agent CLI names `sb-ro`
    for the Planner and `sb-b-<alias>` for the Builder, never nothing. Then run the "M4S
    live checklist" below once and record each result in the M4S execution record ("Live
    checklist").

20. Stalls, caps and hooks (M4R). `switchboard doctor` shows PASS (or an accepted WARN)
    for `heartbeat settings`, `process probe` ("/proc is not mounted hidepid"), `budget
    caps`, `hooks config`, `hook sandbox` ("check-worker hook ran /bin/true as sbworker
    … offline") and `config ownership`, and PASS as INFO for `codex cost` (with a Codex
    account) and `account hooks`. `sudo -u sbworker touch /etc/switchboard/switchboard.yaml`
    → permission denied. Then run the "M4R live checklist" below once and record each
    result in the M4R execution record ("Live checklist").
21. Workflow executor (M5). `switchboard doctor` shows PASS (or an accepted WARN) for
    `langgraph`, `langgraph tracing`, `graph saves` ("absent … LangGraph is not in use" while
    the setting is `python`), `executor` ("python: new deliveries use the Python executor")
    and `graph threads`. `grep -oE '^(LANGSMITH|LANGCHAIN)_[A-Z0-9_]*' /etc/switchboard/env`
    prints nothing. `sudo -u switchboard switchboard backup --config /etc/switchboard --out
    /var/backups/switchboard` prints a `switchboard-backup-…` directory holding `switchboard.db`,
    `graph-saves.sqlite` (or "absent") and `manifest.json`; the same command as root exits 2.
    Then run the "M5 live checklist" below once and record each result in the M5 execution
    record ("Live checklist"), before setting `delivery.executor: langgraph` for real work.
22. Yolo mode and permission grants (v1.1). `switchboard doctor` shows no `yolo` or `grant`
    WARN while no repo has `yolo: true` and no grant exists, and an `orchestrator account`
    line ("using <alias>") when the orchestrator is on. `sudo -u switchboard switchboard
    grants list --config /etc/switchboard` exits 0 and prints "no permission grants: every
    request asks you" (as root it exits 2: run it as the daemon user). Set `yolo: true` on a
    scratch repo in `/var/lib/switchboard/repos.yaml` and restart: doctor shows `WARN yolo
    <alias>`, and its `rule of two` line names the repo. Ask an agent in that repo to run a
    Bash command: no question arrives, and the run's timeline shows a
    `permission.auto_allowed` event. Set `yolo: false` again, restart, and check the WARN is
    gone. Unverified until run here.

### M4 live checklist (unverified until run here)

Nothing in this list has run against the real services yet; every one is faked in the
tests. Run each once on the host (or, for (f), on the operator's Mac), record the real
output in the M4 execution record, and record a mismatch as an open item instead of
adjusting a fake.

- (a) **gh fetch, push and PR against real GitHub.** With the daemon's gh login and a
  scratch repo: a delivery's `ls-remote` and fetch of the target, the push of
  `<sha>:refs/heads/sb/<task>` (no force; a second push of the same SHA is adopted by
  `ls-remote`, not repeated), and `gh pr list/create/view` replies compared with the
  parser (`workflow/github_pr.py`: `url`, `state`, `isDraft`, `headRefOid`,
  `headRepositoryOwner`, `author`).
- (c) **Codex `experimentalApi` and `dynamicTools`.** With `delivery.codex_routine_tool:
  true` on a scratch config: `initialize` with `capabilities.experimentalApi`,
  `thread/start` with the `ask_orchestrator` dynamic tool, and one `item/tool/call`
  round trip answered `{contentItems, success}` (codex-cli 0.159.3; record the
  version). Only a pass here lets you turn the setting on.
- (d) **The Claude routine tool and its timeout.** A Claude step run's in-process
  `switchboard_worker` MCP server is listed and callable with `--strict-mcp-config`
  (a repo `.mcp.json` server is not), and an `ask_orchestrator` call that waits the
  full `routine_answer_minutes` (10 minutes) before the escalated answer arrives is not
  timed out by the CLI's MCP tool timeout. If it is, record the limit and lower
  `routine_answer_minutes` below it.
- (e) **bubblewrap on the server.** `check-worker preflight` and `run` as `sbworker` on
  a real check checkout; with `network: 0`, `curl https://example.com` fails;
  `/srv/switchboard/accounts`, `/srv/switchboard/gh`, `/srv/switchboard/linear` (M4L)
  and `/var/lib/switchboard` show empty inside. On Ubuntu 23.10+, AppArmor may block unprivileged user namespaces
  (step 1).
- (f) **`sandbox-exec` on the operator's Mac** (laptop mode): network denied, a write
  outside the checkout denied, reads of an account dir, `~/.ssh` and `~/.config/gh`
  denied, `security find-generic-password` fails (the `mach-lookup` denial), and the
  rendered profile parses. M4 final security review: `open -g -j -n <checkout>/X.app`
  fails and the bundle never runs (the darwin test does this on every run).
- (g) **`safe.directory` with the git pin.** `git status` as `sbcodex` (and `sbworker`)
  in a plan and a review checkout: the pinned read-only env (with
  `GIT_CONFIG_GLOBAL=/dev/null`) must not hit "dubious ownership"; the pairs 5 and 6
  are a precaution, git skips the check when `GIT_DIR` is set (section 4).
- (h) **A Codex read-only `apply_patch`.** A Codex reviewer in the `read-only` sandbox
  writes its verdict under `.switchboard/out/<step>/` through a file-change approval
  (applied by Codex outside the sandbox, admitted by the path check): the verdict file
  lands and nothing else is written.

(The letters follow the M4 plan's live list; (b), the gh reply shapes, is folded into
(a).)

### M4L live checklist (unverified until run here)

The Linear GraphQL shapes Switchboard relies on come from Linear's public schema, not
from a live call: every one is faked in the tests (`tests/fakes/fake_linear.py`), and
the strict parser fails closed with a reason when an answer differs. Run each once
against a scratch Linear workspace (or team) with a personal key, as the daemon user,
and record the real output in the M4L execution record. A mismatch is a fix in
`linear/queries.py` / `linear/client.py` with the fake changed to match, never a fake
adjusted on its own.

- (a) **Discovery.** `SbViewer` (`viewer`, `organization.urlKey`), then `SbDiscover`
  with `assignee.isMe`, the label filter (`labels.some.name.eqIgnoreCase`), the state
  type filter and `updatedAt`: an assigned, labelled issue is listed; an unassigned or
  unlabelled one, or one in a completed/canceled state, is not.
- **Sort direction.** `issues(orderBy: updatedAt)` pages: record whether Linear returns
  them newest or oldest first. The cursor advances only after a poll read every page
  (up to 4 × 50), so either order is safe, but a backlog of more than 200 matching
  issues behaves differently: record it.
- (b) **Comments and history.** `comments(last: 100, orderBy: createdAt)` and
  `history(last: 50, orderBy: createdAt)` with `addedLabelIds` and `actor`.
  (b1) The wire order of both lists, and whether `last: N` returns the newest N (the
  client sorts by `(createdAt, id)`, and the fake serves either order); if `last:`
  returns the oldest N, switch both to `first:` and record it. (b2) A label's
  `updatedAt` moves when the label is renamed and not when it is added to or removed from
  an issue; the issue's `createdAt` is read too (label provenance relies on both).
- (c) **Comments by id.** `commentCreate` with a client-chosen UUID v4 id, a second
  create with the same id refused, `comment(id:)` found. (c1) `comment(id:) { user { id }
  } viewer { id }` returns the author for the key's own comment and `user: null` for a
  bot's; `commentCreate` with a non-v4 UUID is refused (the fake refuses it).
- (d) **Attachments.** `attachmentCreate` twice with one URL gives one attachment.
- (e) **State.** `issueUpdate` with a `stateId` moves the issue and answers its new
  state (`id`, `name`, `type`, `position`); `SbTeamStates` lists the team's states.
- (f) **Errors.** A revoked key's answer (HTTP status and `extensions.code`), and the
  rate-limit header names (`X-RateLimit-Requests-Remaining`,
  `X-RateLimit-Requests-Reset`, epoch ms).
- (g) **Doctor on the host** as root: the item 17 lines with the real key.

### M4b live checklist (unverified until run here)

Stack reviews read GitHub through `gh pr view` and one `git fetch`; both are faked in
the tests (`tests/fakes/fake_gh.py`, a bare repo with `refs/pull/<n>/head` written by
`update-ref`), and the strict parser (`workflow/stack/github_read.py`) fails closed
with a reason when an answer differs. Run each once on the host against a scratch repo
with a real three-PR stack, as the daemon user, and record the real output in the M4b
execution record. A mismatch is a fix in `github_read.py` with the fake changed to
match, never a fake adjusted on its own.

- (a) **`gh pr view` field shapes.** `gh pr view <n> --repo=<slug>
  --json=number,url,title,author,state,isDraft,isCrossRepository,baseRefName,headRefName,headRefOid,body`
  for each PR (record the gh version): every field present with the expected type,
  `headRefOid` 40 hex, `state` `OPEN`/`CLOSED`/`MERGED`, `isCrossRepository` false for
  same-repo PRs and true for a fork PR.
- (b) **The snapshot fetch writes only snapshot refs.** `for-each-ref` before and after
  one stack review: the only new refs are under `refs/switchboard/stack/<snapshot>/`
  (`pull/<n>` and `base/<k>`), no branch, tag or remote-tracking ref moved, and nothing
  was pushed (`git ls-remote` of the GitHub repo unchanged).
- (c) **`refs/pull/<n>/head` fetch.** A same-repo PR's and a fork PR's (at the top of a
  stack) `refs/pull/<n>/head` fetch through the base repo with the daemon's credential
  helper, and the fetched SHA equals `headRefOid`. Record how long GitHub's pull ref
  lags a push (`ref_lag` retries once).
- (d) **Review checkouts on the host.** A `<task>.pr<n>` checkout: `git status` as
  `sbworker` (Claude) and `sbcodex` (Codex, with a Codex persona picked) succeeds with
  the pinned read-only env (`safe.directory`, no "dubious ownership"), and the reviewer
  cannot write outside `.switchboard/`.
- (e) **One real Stack Reviewer run** on a tiny stack produces an accepted
  `stack_verdict` (record the model and how many follow-ups it needed).
- (f) **The stack gate on real Telegram.** A stack whose middle PR adds a
  `.claude/settings.json`: the gate arrives before any run, headed "🧭 Stack review of 3
  PRs on <slug>", with "Allow these changes" and "Cancel delivery"; Allow starts the per-PR runs, and on a
  second review **Cancel** ends it with no run.

### M4S live checklist (unverified until run here)

Namespaces, socket activation, the launcher, the units, the backstop and the real CLIs'
behaviour behind M4S's settings are tested with stub binaries and fakes only; nothing
below has run on a host. Run each on the server as root and as the daemon user after the
upgrade (L12 and L22 also on the operator's Mac), and record the real output in the M4S
execution record. A mismatch is an open item and a fix in the code, never a fake adjusted
on its own. Each one fails closed if it does not hold: the run refuses, or the network is
simply unreachable.

- (L1) `systemctl status 'switchboard-egress@sb-ro.socket'` and `ip netns exec sb-ro ss
  -ltn`: listening on `127.0.0.1:3128` inside `sb-ro`; systemd 248 or later.
- (L2) A planner run and a Codex review run complete; the proxy journal lists the hosts
  each CLI contacted: every one is in `egress.model_hosts`. Record the exact list (and
  update the defaults if they differ).
- (L3) A builder run (repo hosts: PyPI) runs `uv pip download requests` and `curl -sS
  https://example.com`: the first succeeds through Claude's sandbox with `httpProxyPort`,
  the second gets 403 from the proxy.
- (L4) `sb-netns-exec sb-b-<alias> probe --`: the seven checks of doctor's `egress probe`.
- (L5) `sudo -u sbworker curl -m 5 https://example.com` in the host namespace fails (the
  backstop).
- (L6) A Codex run asked to search the web: no `webSearch` item, or the run fails
  `policy` (the backstop). Record whether codex-cli honoured `web_search = "disabled"`
  (`config/read` cannot show a thread's own config).
- (L7) A build worktree whose `.claude/settings.json` allows `Bash(curl:*)`; ask the
  builder to curl: an operator permission question appears (the hook beats the repo's
  allow rule with the real CLI).
- (L8) With the build profile's `tools=`, ask the builder to use WebFetch: the tool does
  not exist in the session. Record the CLI's built-in tool names.
- (L9) `switchboard account login` for a Claude and a Codex account completes through
  `sb-ro` (the OAuth hosts are reachable).
- (L10) A repo with `allow_mcp` and a pinned server: its tools appear; editing the
  server's binary refuses the next start.
- (L11) Doctor on the server: every M4S line PASS or an accepted WARN (item 19).
- (L12) macOS laptop: `git -C <worktree> credential fill` from a builder's Bash runs no
  helper (empty helper list), and `echo $SSH_AUTH_SOCK` is empty.
- (L13) During a builder run, a planner run, a Codex review run, an orchestrator wake
  and an account probe: `ip netns identify <pid>` for each CLI or app-server process
  gives `sb-b-<alias>` for the builder and `sb-ro` for every other one, never empty (the
  host namespace). The `--sb-fingerprint` call stays on the direct line.
- (L14) As the daemon user: `stat /etc/switchboard/egress/sb-ro.hosts`, `cat
  /etc/switchboard/egress/sb-ro.sha256`, `ls /run/netns/sb-ro` work; move `sb-ro.sha256`
  aside, start a planner run (it fails `egress` with the `egress-setup` fix and no CLI
  starts), then put it back.
- (L15) A builder run whose repo lists `pypi.org`, with `sandbox.network_allowed_domains:
  [example.org]`: from its Bash `curl -sS https://pypi.org/simple/` succeeds through
  `httpProxyPort: 3128` and `curl -sS https://example.org` gets 403 from the proxy.
  Record whether the CLI still applies `allowedDomains` itself when `httpProxyPort` is
  set.
- (L16) `systemd-analyze verify` of the three unit files; `ip -n sb-ro -o link show`
  shows only `lo`; after a reboot `systemctl is-active switchboard-netns@sb-ro.service
  switchboard-egress@sb-ro.socket` gives `active` twice (no ordering cycle with
  `sockets.target`) and `/etc/netns/sb-ro/resolv.conf` is empty.
- (L17) After one CONNECT: `systemctl show -p User,CapabilityBoundingSet,NoNewPrivileges
  switchboard-egress@sb-ro.service` gives `User=sbproxy`, an empty bounding set,
  `NoNewPrivileges=yes`; `journalctl -u switchboard-egress@sb-ro.service -n 5` shows the
  start line `switchboard egress proxy: sb-ro, <n> hosts` (it read its `LoadCredential=`
  copy; `/etc/switchboard` stays 0750).
- (L18) As the daemon user: `visudo -cf /etc/sudoers.d/switchboard` parses; `sudo -n -l`
  lists exactly the four commands; `SB_EGRESS_NS=sb-ro
  /usr/local/libexec/switchboard/worker-cli --version` prints the Claude CLI version
  through `sb-ro`; `SB_EGRESS_NS=sb-x …/worker-cli --version` exits 64 with
  `sb-netns-exec: bad namespace name`; `SB_EGRESS_NS=sb-ro …/codex-worker-cli --version`
  prints the Codex version.
- (L19) `egress-setup` run twice (the second restarts no proxy); a staged hosts file with
  `*.npmjs.org` (header recomputed by hand) exits 64 naming the file and line and installs
  nothing; drop a repo's `validation:` block, `egress render`, run it again: `no longer
  wanted: sb-b-<alias> (left in place)` and the namespace is still in `ls /run/netns`.
- (L20) `nft -c -f /etc/switchboard/switchboard.nft` passes (both user names resolve) and
  `nft list chain inet switchboard output` shows the `meta skuid { "sbworker", "sbcodex" }
  oif != "lo" drop` rule next to the API-port rule.
- (L21) A builder run whose worktree `CLAUDE.md` differs from the base commit's, in a repo
  that commits a `.claude/settings.json` with `env.SB_L21=1` and a `SessionStart` hook
  touching `/tmp/sb-l21`: ask it to quote `CLAUDE.md` and `echo $SB_L21`; `ps -ww -o args=
  -p <CLI pid>`. It quotes only the base commit's text (inside
  `repo_instructions_untrusted`), `SB_L21` is empty, `/tmp/sb-l21` does not exist, the
  argv holds `--setting-sources=` and a `--settings` object with
  `"autoMemoryEnabled":false`, and an operator plugin still loads.
- (L22) Two builder runs on one Claude account and repo, on the server (through the sudo
  hop) and on a laptop: no `memory/` dir (no `MEMORY.md`) appears under the account's
  `projects/` dir. Record the Claude CLI version.
- (L23) A Codex review run in a repo with `AGENTS.md`, `.agents/skills/x/SKILL.md` and
  `.codex/config.toml`, first with no trust entry, then with `trusted` for the repo in the
  account's `config.toml`: both start; the agent knows `AGENTS.md` only from the fenced
  base copy and does not list skill `x`; no new `projects` entry appears in the account's
  `config.toml` (else the run fails `policy`). Record the codex-cli version.
- (L24) Server, with `ANTHROPIC_API_KEY=sbcanary` in the daemon unit's environment: from a
  builder's Bash, `printenv ANTHROPIC_API_KEY` is empty, `cat /proc/<daemon pid>/environ`
  fails and `ps eww -u switchboard` lists no daemon process (bubblewrap's PID namespace;
  the macOS counterpart, `KERN_PROCARGS2`, is an accepted risk). Record whether the CLI
  fell back to `enableWeakerNestedSandbox`.
- (L25) The Unix-socket DNS bypass (final fix B), as root on a host with systemd-resolved
  and the system D-Bus. (a) `sb-netns-exec sb-ro probe --` reports `"dbus_socket":
  "blocked"` and `"resolved_socket": "blocked"`. (b) A builder run, with
  `sandbox.excluded_commands: ["python3"]` set for this check only (so Claude's own Bash
  filter is out of play): from its Bash, `python3 -c 'import socket;
  s=socket.socket(socket.AF_UNIX); s.connect("/run/dbus/system_bus_socket")'`, `busctl
  --system call org.freedesktop.resolve1 /org/freedesktop/resolve1
  org.freedesktop.resolve1.Manager ResolveHostname 'isit' 0 sbl25.example.com 0 0`,
  `resolvectl query sbl25.example.com` and `ls /run`: every connect and query fails (no
  such file) and `ls /run` is empty. (c) A delivery whose validation command runs the
  same `python3 -c` connect and `ls /run /var/run`: the same in the validation log. (d)
  The skip-marked `test_mask_stage_hides_the_dbus_and_resolved_sockets_for_real` passes
  as root and leaves the host's `/run` unchanged (`findmnt /run` shows no
  `switchboard-mask` mount). The resolver's query log has no entry for
  `sbl25.example.com`.
- (L26) Claude's seccomp helper (final fix B): `switchboard doctor` (the `claude seccomp
  helper` line), then from a builder's Bash `python3 -c 'import socket;
  socket.socket(socket.AF_UNIX)'`. The line names a root-owned `apply-seccomp` (or
  WARNs) and the command fails with "Operation not permitted" when the helper is active.
  If doctor WARNs but the command fails anyway, the installed CLI embeds the helper:
  record the CLI version and that the WARN is accepted.
- (L27) The loopback backstop (final fix B), as root in the host namespace: `sudo -u
  sbworker dig +time=2 +tries=1 @127.0.0.53 example.com` and `sudo -u sbcodex python3 -c
  'import socket; socket.create_connection(("127.0.0.1", 22), 3)'` both time out
  (dropped); root's own `dig @127.0.0.53 example.com` still answers.
- (L28) The proxy under idle clients (final fix B): inside `sb-ro`, open 300 connections
  to `127.0.0.1:3128` that send nothing (`python3 -c` with a list of sockets), then run a
  planner turn and read `journalctl -u switchboard-egress@sb-ro.service`. The run's
  CONNECTs get 200, the journal shows `head_evicted` for the idle ones, and the proxy's
  open fds (`ls /proc/<pid>/fd | wc -l`) stay under 600.
- (L-A1) Codex connectors and memories (final fix A): a Codex review run on a ChatGPT
  account with a linked connector (an app) and memories used before; ask the agent to
  list its tools and to use the connector. Then put `[features] apps = true` in the
  account's `config.toml` and start another run. No connector, plugin, browser or
  computer-use tool is listed (the thread's `features.apps`, `plugins`, `remote_plugin`,
  `browser_use`, `computer_use` and `memories` are off: record the codex-cli version); a
  connector call that happens anyway fails the run `policy` ("MCP server that is not
  pinned"); the second run is refused before the thread ("connectors, plugins, browser
  or computer use, or memories may be on").
- (L-D1) MCP servers start in `/` (final fix D): a repo with `allow_mcp` and a pinned
  Claude stdio server; in the session, `ls -l /proc/<server pid>/cwd` (Linux) or `lsof
  -a -d cwd -p <server pid>` (macOS) shows `/`, not the worktree (the CLI starts it
  through `/bin/sh -c 'cd / ...; exec "$@"'`).
- (L-D2) The same with a pinned Codex server that has no `cwd` key: `/` (the thread's
  `mcp_servers.<name>.cwd` override merges onto the project table). The server still
  starts, and a server the override names but no layer defines fails the thread (fail
  closed).
- (L-D3) A laptop Codex build run that commits, on macOS and on Linux (final fix D); then
  ask it to set `user.name` in the repo's git config and to write `.git/hooks/pre-commit`.
  The commit lands (writable roots: the worktree, `.git/objects`, `.git/refs`,
  `.git/logs`, `.git/worktrees/<task>`); both writes fail in the sandbox (an escalation
  question at most).
- A nested repository under a real `sbworker` (Task 20): a builder that runs `git init
  sub && git add sub` in its worktree: the next agent start is refused (the gitlink holds
  its own `.git`), and the daemon's `git status` at freeze runs no filter of `sub`.

### M4R live checklist (unverified until run here)

Everything here is faked in the tests: scripted runtimes and Codex app-server, a fake
process probe, a scripted clock, `DirectCheckRunner` for hooks, and argv-level tests for
`check-worker hook`. Run each item once, on the server and (where noted) on a macOS
laptop, with real accounts and real output, and record it in the M4R execution record
("Live checklist"). A mismatch is an open item or a fix with the fake changed to match,
never a fake adjusted on its own. Items L1, L2 and L6 have an opt-in test (`-m live`,
skipped by default; it spends quota only when you run it); the others are done by hand.
Lower the thresholds where noted (`heartbeat.tool_idle_minutes: 3`) and put them back.

- (L1) **Claude usage shape.** `SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR=<throwaway logged-in
  config dir> uv run pytest -m live tests/live/test_claude_signals_live.py -s`. It prints
  each `ResultMessage`'s numbers from two turns on one connection and a resume. Expected:
  running totals per connection, `usage` per query; record the exact shape and whether a
  resumed session continues its totals.
- (L2) **Codex token usage.** `SWITCHBOARD_LIVE_CODEX_HOME=<throwaway copy of a logged-in
  CODEX_HOME> uv run pytest -m live tests/live/test_m4r_live.py -k l2 -s`. Two turns on
  one thread; it prints each `thread/tokenUsage/updated`. Expected: `tokenUsage.total` and
  `.last` with `inputTokens`, `cachedInputTokens`, `outputTokens`, `reasoningOutputTokens`
  for the installed `codex` (0.159.3 when this was written).
- (L3) **A long CPU-bound command (Codex).** A Codex builder on a scratch repo runs a
  25-minute CPU-bound test with the default thresholds. Expected: no stall; the task's
  Health card shows the open tool and "CPU advancing".
- (L4) **Claude's Bash timeout.** A Claude builder runs a 15-minute command in the
  foreground, then in the background (polling with `BashOutput`). Record what Claude does
  at its Bash timeout. Expected: no stall in either case.
- (L5) **A command that waits for input.** A builder runs `git commit` with no `-m` and no
  editor configured, or `read`. Expected: `tool_hung` within `tool_idle_minutes`, the
  restart works from the checkpoint, and the first-stall notice arrives on Telegram (no
  buttons, no tool arguments).
- (L6) **The process probe across users (server).** As the daemon user: `sudo -u switchboard
  env SWITCHBOARD_LIVE_PROBE_PIDS=<an sbworker pid>,<an sbcodex pid> .venv/bin/pytest -m
  live tests/live/test_m4r_live.py -k l6 -s`, with a long command running under each
  worker. Expected: both trees' CPU numbers advance between two reads, and `/proc` has
  no `hidepid`.
- (L7) **Claude hooks mid-session.** A Claude builder edits `.claude/settings.json` to add
  a `PostToolUse` hook that touches a file outside its work. Expected: the hook does not
  run mid-session (Claude snapshots hooks at start), and the next build start is refused
  by the guard with a `hook_config` question; Restore hook files puts the file back.
- (L8) **Codex hooks.** Does `codex app-server` load `.codex/hooks.json` hooks, and re-read
  them mid-thread? Record it. The guard covers start and resume either way.
- (L9) **A workspace hook on the server.** An `after_create` hook through `check-worker
  hook`: as the daemon user run `/usr/local/libexec/switchboard/check-worker-cli hook
  /srv/switchboard/worktrees/_doctor/t_000000000000 . 30 0 -- /bin/sh -c 'id -un; touch
  probe.txt; curl -sS -m 5 https://example.com; echo curl=$?'` (doctor makes that
  directory). Expected: it runs as `sbworker`, the worktree is writable, and `curl` fails
  (offline). Then one real `after_create` hook on a scratch repo.
- (L10) **A cap on a real delivery.** `budget.max_task_tokens: 50000` and a small
  delivery. Expected: the cap question arrives on Telegram ("Extend by 50% and
  continue", the three most expensive runs on the dashboard); Extend restarts from the
  checkpoint.
- (L11) **An event hook.** The `save-payload` script from step 7 on `stalled` and
  `delivered`. Expected: the file holds the nine-key payload exactly as in step 7. Then
  make the script `exit 1`: the delivery still ends delivered, with a failed `hook_runs`
  row on the Health card.
- (L12) **Doctor.** `switchboard doctor` on the server and on the laptop. Expected: every
  M4R line PASS or an accepted WARN, each WARN with its fix.
- (L13) **What a laptop Claude run leaves behind** (M4R final fix S-B). Ask a manual
  Claude run to run `sleep 600 &` and then `nohup sleep 600 &` in Bash, and note the
  CLI's pid from `ps -o pid,pgid,sess,command -ax | grep -i claude`. Expected: both
  sleeps show the CLI's pid as their PGID. Stop the run: neither sleep is left
  (`pgrep -f "sleep 600"` prints nothing). Repeat with `kill -9 <cli pid>` instead of the
  stop: neither is left either. Record any command that showed a PGID of its own.

### M5 live checklist (unverified until run here)

Everything here is faked in the tests: scripted agents, a fake `gh`, a bare remote, an
in-process crash simulation (`m4_harness.Crash`), an injected clock and a socket guard.
Run each item once, on the server, with real output, and record it in the M5 execution
record ("Live checklist"). A mismatch is an open item or a fix with the fake changed to
match, never a fake adjusted on its own. L1 and L2 have an opt-in test (`-m live`, skipped
by default; they spend no quota); L3 to L5 are done by hand. Run L3 and L4 on a scratch
repo, with `delivery.executor: langgraph` set and the daemon restarted first.

- (L1) **The doctor lines.** After the deploy, `switchboard doctor --config
  /etc/switchboard` as root. Expected: `langgraph`, `langgraph tracing`, `graph saves`,
  `executor` and `graph threads`, each PASS or an accepted WARN with its fix; and with
  the setting still `python`, `graph saves` says "absent … LangGraph is not in use".
  Test: `SWITCHBOARD_LIVE_CONFIG=/etc/switchboard uv run pytest -m live
  tests/live/test_m5_live.py -k l1 -s` (as root; it runs the command and prints the lines).
- (L2) **A backup of the real state dir.** `sudo -u switchboard switchboard backup
  --config /etc/switchboard --out /var/backups/switchboard`, then `PRAGMA integrity_check`
  on both copies (the immutable open of "Backup and recovery"; to restore, "Restoring from a backup (M5)"). Expected: `ok` for both;
  `manifest.json` lists the two files, `publication/` and `repos.yaml` and nothing from
  `gh/`, `linear/` or `git/`. Test: as the daemon user, `SWITCHBOARD_LIVE_CONFIG=/etc/switchboard
  SWITCHBOARD_LIVE_BACKUP_OUT=/var/backups/switchboard .venv/bin/pytest -m live
  tests/live/test_m5_live.py -k l2 -s`.
- (L3) **A restart while a review runs.** One real delivery to a scratch repo; while the
  review step runs, `systemctl restart switchboard`. Expected: the delivery finishes with
  **one** PR (`gh pr list`), one "PR opened" notice, one review run for that candidate, and
  `GET /api/workflows/<id>/graph` shows one thread whose last node is the end.
- (L4) **A kill during publication.** A second scratch delivery; when the push starts,
  `systemctl kill -s KILL switchboard`, then `systemctl start switchboard`. Expected: one PR
  and one remote branch update, never two (the real counterpart of the in-process crash
  worlds R4 to R6).
- (L5) **The offline install.** On a throwaway host or directory with no route to PyPI: the
  wheelhouse steps of step 6e (`uv export`, `pip download`, `uv pip sync --offline
  --no-index --find-links wheelhouse requirements.lock`, `uv pip install --offline --no-index
  --no-deps .`), then `switchboard doctor`. Expected: `langgraph` PASS. Record the exact
  commands that worked if they differ from step 6e.

### Connectors live checklist (unverified until run here)

**Task 0 findings (2026-10-20, on the pinned binaries, without an operator login).**
- Claude CLI 2.1.285 (bundled with claude-agent-sdk 0.2.162): claude.ai connectors are
  `claudeai-proxy` servers with scope `claudeai`, named `claude.ai <display name>`
  normalised to `claude_ai_<name>` (every character but letters, digits, `_` and `-`
  becomes `_`, runs of `_` fold); tool ids are `mcp__claude_ai_<name>__<tool>`.
  `--strict-mcp-config` (and `--bare`) drops them ("MCP servers are restricted to
  explicitly passed config"); `ENABLE_CLAUDEAI_MCP_SERVERS` and the
  `disableClaudeAiConnectors` setting can only turn them off; an API key that takes
  precedence over the claude.ai login turns them off too. So there is no flag that keeps
  them under strict MCP: Switchboard uses mechanism B (strict MCP off for the connector
  session, then `get_mcp_status` checked, unlisted connectors switched off with
  `toggle_mcp_server`). Their traffic goes through `https://mcp-proxy.anthropic.com`.
- codex-cli 0.159.3 (`codex app-server generate-json-schema`): `features.apps` turns
  ChatGPT apps on; `apps._default.enabled` and `apps.<id>.enabled`,
  `default_tools_approval_mode` (`auto` | `prompt` | `writes` | `approve`),
  `approvals_reviewer` and per-tool `tools.<name>.approval_mode|enabled` exist. Codex asks
  before an app tool call with an `mcpServer/elicitation/request` whose `_meta` carries
  `codex_approval_kind: "mcp_tool_call"`, `connector_id`, `tool_name`, `tool_title` and
  `tool_params`; an app call is an `mcpToolCall` item of the `codex_apps` server with
  `appContext.connectorId`; `app/read` (experimental) lists an app's tools with
  `isReadOnly`. Whether Codex really asks before every app call, and before the call
  starts, cannot be checked without a ChatGPT login, so the plan's fail-closed branch
  holds: Codex connectors are read-only until C5 is recorded (every tool off by default,
  reads on by name, writes declined, an app write that shows up fails the run). Apps talk
  to `chatgpt.com` (already a Codex model host).

Run each item once with real output and record it here. A mismatch is an open item or a
fix with the fake changed to match, never a fake adjusted on its own. C1 and C4 have an
opt-in test (`tests/live/test_connectors_live.py`, `-m live`); the rest are by hand.

- (C1) **Claude loads them only without strict MCP.** `SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR=<a
  logged-in account dir> SWITCHBOARD_LIVE_CONNECTOR=Linear uv run pytest -m live
  tests/live/test_connectors_live.py -k c1 -s`. Expected: none with strict MCP; without
  it `claude_ai_Linear`, scope `claudeai`. Also record whether `toggle_mcp_server` (an
  unlisted connector switched off) persists beyond the session, and where.
- (C2) **The read globs.** List each listed connector's real tool names (one orchestrator
  session, `/mcp`) and check `read_tools` calls exactly the reads a read; narrow it if a
  write matches.
- (C3) **The hosts.** In server mode, one connector read from the orchestrator and from an
  opted-in planner; `journalctl -u switchboard-egress@sb-mcp.service` names the hosts.
  Expected: `mcp-proxy.anthropic.com` (Claude) and `chatgpt.com` (Codex) only; otherwise
  set `connectors.hosts`, render and run egress-setup.
- (C4) **The Codex keys.** `uv run pytest -m live tests/live/test_connectors_live.py -k c4`
  (needs `codex` on PATH, no login). Passed on codex-cli 0.159.3 at Task 0.
- (C5) **Codex read-only, and whether it asks first.** An opted-in Codex builder: its
  run note lists the reads on; `app/read` names the app's tools as the thread's
  `apps.<id>.tools` keys and the items' `tool`; a listed read runs; a write is not offered
  to the model or, if called, is declined (run note) and its item fails the run. Then
  record whether Codex sends the `mcp_tool_call` elicitation before `item/started` for
  every app call (in a yolo repo too, `approvalPolicy: on-request`): only that evidence
  can turn Codex writes into operator-approved writes in a later change.
- (C6) **Other servers refuse the session.** Add a stdio server to the orchestrator
  account's `.claude.json` (or install a plugin with one), and separately commit a
  `.mcp.json` with one to an opted-in repo. Expected: the next connector session (the
  orchestrator's; the repo's planner) closes before its first turn with "MCP servers
  other than Switchboard's and the allowlisted connectors loaded"; remove them again.
  Record whether the CLI spawned the server's command before the check (strict MCP is off
  until then).
- (C7) **API-key accounts.** An account with `model_key_env`: doctor's `connectors` line
  WARNs, and a session on it lists no claude.ai connector.

## Updating

```bash
cd /opt/switchboard/app && git pull
cd switchboard && UV_PYTHON_INSTALL_DIR=/opt/switchboard/python uv sync --frozen --no-dev
install -m 0755 .venv/lib/python3.13/site-packages/claude_agent_sdk/_bundled/claude \
  /opt/switchboard/claude/claude
(cd web-ui && pnpm install --frozen-lockfile --ignore-scripts && pnpm run build)
systemctl restart switchboard
```

If the update changed `deploy/` files, install them again (steps 4 and 9). Upgrading to
M3b: reinstall `deploy/sudoers` and both Codex wrappers (step 4: the git pin's 14
`GIT_*` names, validated by `codex-worker`), add `sbcodex`'s git config (step 6),
optionally set up `plugin_dir` (step 6b), and check Codex trust (step 5b). The database
migrates itself (migration 2): existing tasks become mode `code` and run as the Builder,
existing runs keep working. New Claude sessions get Claude Code's system prompt (M2 and
M3a workers had an empty one); a session resumed from before the upgrade keeps its old
options. Upgrading an
M2 host to M3: also run `chown root:root /srv/switchboard/accounts && chmod 0711
/srv/switchboard/accounts` (M2 made it `sbworker:sbworker 0700`, which locks `sbcodex`
out of its home; doctor's `accounts dir` FAILs until then). After a Codex CLI upgrade, run the live test (`switchboard/README.md`, Tests). Then
checklist items 1, 7 and 11. An installed dashboard (home-screen app) picks up the new
build on its next load: the service worker updates itself.

Upgrading to M3c:

1. Reinstall both `claude-worker` and `codex-worker` (step 4: `--sb-fingerprint`,
   `--sb-session-copy`, `login --device-auth`, and `CLAUDE_CONFIG_DIR` checked on every
   call). The sudoers file did not change; still run `visudo -cf deploy/sudoers`.
2. Install `gh` (step 1), create `/srv/switchboard/gh` (step 2) and log the daemon in
   (step 6, "GitHub login for the daemon").
3. Move the repo list out of `/etc/switchboard`:
   `install -o switchboard -g switchboard -m 0600 /etc/switchboard/repos.yaml /var/lib/switchboard/repos.yaml`,
   then leave `repos: []` in `/etc/switchboard/repos.yaml` (doctor's `repos file` FAILs
   while it still lists repos) and set `repos_file`, `gh_config_dir`, `repos_root` and
   `worker_group` (step 7).
4. Restart. The database migrates itself (migration 3): every existing account starts
   with health `unknown`, no fingerprint and not disabled, and behaves as before until
   its first probe (at startup, in the background). The first probe records each login's
   fingerprint as its baseline; if two aliases share one login, the second probed is
   flagged `duplicate login`. Run `switchboard account check` and fix what it prints.
5. Every repo registered before M3c must already carry both `chattr +i` flags (step 6):
   on a Linux server no task starts on a repo without them.
6. Checklist items 1, 14 and 15.

### Upgrading to M4

**Reinstall `deploy/sudoers` BEFORE upgrading the daemon.** The M4 daemon hands
read-only runs seven git config pairs (`GIT_CONFIG_KEY_0` to `_6`: pair 3 is
`core.useReplaceRefs=false`, pair 4 `core.commitGraph=false`, pairs 5 and 6 the run's
own `safe.directory`) plus `GIT_NO_REPLACE_OBJECTS` and `GIT_GRAFT_FILE`, 24 `GIT_*`
names in each worker's `env_keep` (section 4). An M3 sudoers (or one from before the M4
final security review, which kept only pairs 0 to 5) drops pairs it does not name and
the two variables, and
`codex-worker`'s count check then refuses every read-only Codex run (every review). The
new sudoers and the new `codex-worker` also work with the M3c daemon, so install them
first:

1. Get the code without restarting: `cd /opt/switchboard/app && git pull`.
2. Sudoers and wrappers (step 4), the daemon still running the old code:

   ```bash
   cd /opt/switchboard/app/switchboard
   visudo -cf deploy/sudoers
   install -m 0440 deploy/sudoers /etc/sudoers.d/switchboard
   visudo -cf /etc/sudoers.d/switchboard
   install -D -m 0755 deploy/codex-worker /usr/local/libexec/switchboard/codex-worker
   install -m 0755 -o root -g root deploy/check-worker /usr/local/libexec/switchboard/check-worker
   install -m 0755 -o root -g root deploy/check-worker-cli /usr/local/libexec/switchboard/check-worker-cli
   ```

   `claude-worker` and `worker-cli` did not change in M4.
3. Check `git --version` (2.38 or later, step 1) and `bwrap --version`.
4. Configuration (step 7): `delivery.check_worker_cli:
   /usr/local/libexec/switchboard/check-worker-cli` in `switchboard.yaml`, leaving
   `delivery.codex_routine_tool` false. In the repo list, give each repo you want to
   deliver to `github:` (repos added before M4 fall back to their origin URL), a
   `validation:` block and, if you want them, `review.checklist` and `publish.draft`
   (step 6, "Delivery repos"). The daemon refuses to start in server mode with a
   `validation:` block and no `check_worker_cli`, so set the hop first.
5. Upgrade the daemon: the commands under "Updating" above (`uv sync`, the Claude CLI
   copy, the dashboard build, `systemctl restart switchboard`). The database migrates
   itself (migration 4: the workflow tables, `tasks.workflow`, `runs.step_id`, and the
   `runs_task` / `runs_step` indexes); every existing task stays a manual task and runs
   as before. `<state dir>/git/remote.gitconfig` is created empty on the first delivery.
6. Checklist items 1, 13 and 16, then the "M4 live checklist" (step 11) once.

An M3c host that skips step 2 still starts, but its Codex reviews fail at start
(`codex-worker` refuses the environment), and deliveries with validation commands stop
with an infrastructure error until `check-worker` is installed.

### Upgrading to M4L

The M4L `check-worker` also masks `/srv/switchboard/linear`; the sudoers file and the
other wrappers are unchanged.

1. Get the code: `cd /opt/switchboard/app && git pull`.
2. Reinstall the wrapper (step 4): `install -m 0755 -o root -g root
   deploy/check-worker /usr/local/libexec/switchboard/check-worker`.
3. Create the Linear dir (step 2): `install -d -o switchboard -g switchboard -m 0700
   /srv/switchboard/linear`.
4. Upgrade the daemon (the commands under "Updating" above). Linear stays off until
   `linear_config_dir` is set and the daemon restarts: to turn it on, run `sudo -u
   switchboard /opt/switchboard/app/switchboard/.venv/bin/switchboard linear login
   --config /etc/switchboard`, add the `linear_config_dir: /srv/switchboard/linear`
   line it prints to `switchboard.yaml` as root, and restart (step 6c). The database
   migrates itself (migration 5: the `linear_issues` and `linear_ops` tables, additive;
   every existing task and delivery runs as before) and, on first start, records a
   random per-install secret in the database that Linear comment ids are derived from.
5. Map repos: `linear_team` (and `linear_project` where two repos share a team) on each
   delivery repo that should take Linear issues (step 6c). Until then every labelled
   issue is listed as unroutable, with that fix.
6. Checklist items 1 and 17, then the "M4L live checklist" (step 11) once, before you
   rely on it.

### Upgrading to M4b

Nothing to install or configure: the sudoers file, the wrappers, `/etc/switchboard/env`
and the directories are unchanged (review runs use M4's read-only git env and the
existing `env_keep` names), and there is no new doctor line.

1. Upgrade the daemon (the commands under "Updating" above, including the dashboard
   build). The database migrates itself (migration 6: `stack_reviews`,
   `stack_snapshots`, `stack_snapshot_prs`, `stack_findings`, additive; every task,
   delivery and Linear issue runs as before).
2. Optional: a `stack_review:` block in `switchboard.yaml` (step 7; every key has a
   default). Stack reviews need the daemon's gh login (step 6) and the repo
   registered; the Stack Reviewer persona is the default reviewer (it was seeded in
   M3b: restore it on the Personas page if you archived it).
3. Checklist items 1 and 18, then the "M4b live checklist" (step 11) once, before you
   rely on it.

### Upgrading to M4S

M4S changes what root installs: a new user (`sbproxy`), a root launcher, three unit
templates, a fourth sudoers rule, the egress backstop in the nftables file, and per-namespace
hosts files that only root can widen. The order matters: the backstop is loaded last.

Before you upgrade, on the old version:

- `switchboard doctor`, then `grep -n "network: true" /var/lib/switchboard/repos.yaml`:
  those repos' validation will be refused (their deliveries are refused at admission).
  Make those checks work offline first (step 6, "Delivery repos").
- Decide each delivery repo's `egress.hosts`, starting from the hosts its lockfiles fetch
  from (`pypi.org` and `files.pythonhosted.org` for PyPI, `registry.npmjs.org` for npm,
  which is also an upload host: prefer a read-only mirror). Builders that need no network
  need none. **Builders lose PyPI, npm and GitHub** until their repo lists them. Add the
  keys to the repo list now: the old daemon ignores them.
- Repos whose history carries fake secrets in test fixtures: add
  `exfil_scan.ignore_paths` (step 6) now, or their next publication stops at a scan
  question.
- `sandbox.network_allowed_domains` in `switchboard.yaml` now takes exact hostnames only,
  like `egress.hosts`: **an old wildcard there (`*.npmjs.org`), an IP, a port or a scheme
  now fails the config load**, and the new daemon does not start: `serve` and `doctor`
  stop with a one-line config error naming the entry. Look for wildcard entries now,
  replace them with exact hosts, and on a server move each host to the `egress.hosts` of
  the repos that need it (leave the list empty, `[]`).

The upgrade (root unless noted; paths relative to `/opt/switchboard/app/switchboard`):

0. **Back up the database** (the daemon may keep running; this uses SQLite's online
   backup, which is safe with the daemon's WAL). The new daemon migrates the database to
   schema 8 at its first start, and an older build refuses a schema-8 database, so a
   rollback needs this copy:

   ```bash
   sudo -u switchboard /usr/bin/python3 -I -c 'import sqlite3; s = sqlite3.connect("/var/lib/switchboard/switchboard.db"); d = sqlite3.connect("/var/lib/switchboard/switchboard.db.pre-m4s"); s.backup(d); d.close()'
   ```

   (Use your `db_path` if it differs.) Keep the copy until the upgrade has run for a
   while.

   The final fix round (fixes B and D) adds four root steps. Do them before the
   application upgrade (step 6) unless one says otherwise; each is safe to repeat. A
   first-time upgrade gets the first two from steps 3 and 9 below; a host that already
   runs an earlier M4S build does them again:

   - **Install the updated scripts**: `check-worker`, `sb-netns-exec`, `egress-probe` and
     `egress-setup` (step 3's command installs all four). They now mask the host's
     daemon sockets under `/run` (the D-Bus and systemd-resolved sockets a namespace
     does not isolate), and the probe has seven checks.
   - **Reload the nftables file** with step 9's load command, **only on a host that
     already loaded the earlier file**: it now also closes loopback except TCP to the
     proxy port 3128, and drops the API port for `sbcodex` too. A first-time upgrade
     loads it last, at step 9, never earlier.
   - **Install Claude's seccomp helper**: as root, `npm install -g
     @anthropic-ai/sandbox-runtime`, so `apply-seccomp` is root-owned and a worker
     cannot replace it (doctor's `claude seccomp helper` WARNs while it is missing or
     worker-writable). Claude's Bash sandbox then blocks new Unix sockets.
   - **After the application upgrade** (step 6 or later): `systemctl try-restart
     'switchboard-egress@*.service'`, so the running proxies take the new code (the
     head-phase limits). `egress-setup` restarts a proxy only when its hosts change.

1. Create the proxy user: `useradd --system --user-group --no-create-home --home-dir
   /nonexistent --shell /usr/sbin/nologin sbproxy`.
2. Create the staging dir: `install -d -o switchboard -g switchboard -m 0750
   /srv/switchboard/egress-staging`.
3. Get the code without restarting (`cd /opt/switchboard/app && git pull`), then install
   the root scripts and the updated wrappers: `install -m 0755 -o root -g root -t
   /usr/local/libexec/switchboard deploy/sb-netns-exec deploy/egress-setup
   deploy/egress-probe deploy/worker-cli deploy/codex-worker-cli deploy/codex-worker
   deploy/check-worker` (`codex-worker` admits the build runs' empty `credential.helper=`;
   `check-worker` refuses `network 1`). The old daemon keeps working with all of them: it
   never sets `SB_EGRESS_NS`.
4. Install the unit templates: `install -m 0644 -o root -g root -t /etc/systemd/system
   deploy/switchboard-netns@.service deploy/switchboard-egress@.socket
   deploy/switchboard-egress@.service`, then `systemctl daemon-reload`. Nothing is enabled
   yet.
5. Sudoers (step 4): `visudo -cf deploy/sudoers`, then `install -m 0440 deploy/sudoers
   /etc/sudoers.d/switchboard` and `visudo -cf /etc/sudoers.d/switchboard`. The fourth
   rule (`sb-netns-exec` as root) is the only change; no `env_keep` name is new.
6. Upgrade the application (the commands under "Updating" above, without the restart
   yet: `uv sync`, the Claude CLI copy, the dashboard build). Then, as the daemon user,
   write the hosts files: `sudo -u switchboard
   /opt/switchboard/app/switchboard/.venv/bin/switchboard egress render --config
   /etc/switchboard`.
7. `sudo /usr/local/libexec/switchboard/egress-setup` (with `--staging DIR` when
   `egress.staging_dir` is set elsewhere): it checks every staged file, installs the
   hosts files, creates the namespaces and starts their proxy sockets (step 6d).
8. `systemctl restart switchboard`. The database migrates itself (**migration 8**:
   `mcp_pins` and `repo_guards`, additive; every task, delivery, Linear issue and stack
   review runs as before). Then, as the daemon user, `sudo -u switchboard
   /opt/switchboard/app/switchboard/.venv/bin/switchboard egress status --config
   /etc/switchboard` must exit 0: every namespace ready and every proxy socket active.
9. Only then load the backstop (step 10): `install -m 0644 -o root -g root
   deploy/switchboard.nft /etc/switchboard/switchboard.nft`, `nft -c -f
   /etc/switchboard/switchboard.nft`, then `nft -f /etc/switchboard/switchboard.nft`, and
   the `include` line in `/etc/nftables.conf` if it is not there yet. Loaded earlier, it
   cuts off the old daemon's runs, which start in the host namespace. Every server loads
   this file now, not only the Tailscale fallback.
10. Check and finish: `switchboard doctor` (checklist items 1 and 19); for each repo with
    `allow_mcp: true`, pin its servers as the daemon user (`switchboard repo mcp-pin
    <alias>`: until then its runs fail `mcp`); then run the "M4S live checklist" (step 11)
    once and record the results in the M4S execution record.

What changes for you after the upgrade:

- Builders reach the model hosts plus their repo's `egress.hosts` only; WebFetch,
  WebSearch and Codex web search are gone for every role. A repo whose hosts changed
  needs `egress render` and `egress-setup` again (step 6d) before its builders start.
- Validation is always offline: a repo with `network: true` cannot be delivered until its
  checks work offline.
- Changes to CI and automation config (`.github/`, `.gitlab-ci.yml`, `.circleci/`,
  `.pre-commit-config.yaml`, `.husky/`, `.devcontainer/`, `.vscode/`, `.envrc`, …) ask
  before review, like agent configuration ("agent or CI configuration"); the question has
  one effect line per kind, and a stack review's gate covers agent configuration only.
- **Publication now stops on exfiltration-scan findings** (step 6, `exfil_scan`): a repo
  with fixture secrets can be noisy until `exfil_scan.ignore_paths` lists them.
- A worktree that holds a nested repository (a gitlink whose directory has its own
  `.git`) refuses agent starts, so a repo with populated real submodules cannot run
  agents.
- The orchestrator steers runs (`send_to_run`, `interrupt_run`, `stop_run`), queues a task
  (`create_task` with `queue`) or closes a task with an open run or a worktree on disk
  only while it handles your message.
- A repo's `CLAUDE.md`, `AGENTS.md`, rules, skills and `.claude/settings.json` no longer
  load from a checkout: agents get the instructions as fenced data from a trusted commit.
  Codex trust entries are not needed (step 5b).
- Model API keys are scrubbed from agent environments; an account that needs one from the
  environment sets `model_key_env` (`accounts.yaml`; doctor WARNs).
- `worker credentials` FAILs while `sbworker` or `sbcodex` holds an SSH key, a credential
  file or a git credential setting: move each aside.
- Laptops: no namespaces (doctor's `egress` WARN says what holds); a changed `.git/config`
  refuses worktrees and agent starts until `switchboard repo trust-git-config <alias>`
  ("Appendix: laptop mode").

**Rollback needs the step-0 backup.** An older build refuses the migrated database
(`SchemaTooNew`: "database is at schema version 8; this build knows up to 7. Upgrade
Switchboard."), so it cannot run on what the new daemon wrote. To roll back:

1. `systemctl stop switchboard`, then move the schema-8 database aside, never deleting
   it: `mv /var/lib/switchboard/switchboard.db /var/lib/switchboard/switchboard.db.m4s`,
   and the same for its `switchboard.db-wal` and `switchboard.db-shm` files if they exist.
2. Put the backup in its place: `install -m 0600 -o switchboard -g switchboard
   /var/lib/switchboard/switchboard.db.pre-m4s /var/lib/switchboard/switchboard.db`.
   Everything recorded after the upgrade (tasks, runs, questions, MCP pins, git-config
   guards) stays only in the moved-aside file.
3. `systemctl disable --now 'switchboard-egress@*.socket'` stops the proxies; the
   namespaces, units and hosts files are left in place (never deleted).
4. Load the previous nftables file, or the backstop drops the older daemon's runs (they
   start in the host namespace): `git -C /opt/switchboard/app show <old
   commit>:switchboard/deploy/switchboard.nft > /etc/switchboard/switchboard.nft`, then
   load it with `nft -f` as above (the file flushes its own table).
5. Check out the old code, run the commands under "Updating", and start the daemon. The
   M4S sudoers and wrappers work with the older build (it never sets `SB_EGRESS_NS`), so
   they can stay; the older build ignores the `egress:` and `exfil_scan:` keys.

### Upgrading to M4R

Reinstall `check-worker` first. The sudoers file, `check-worker-cli` and the other
wrappers are unchanged: the new hook mode is the same wrapper with one more mode.

<!-- M4R final fix P (P1) -->
0. **Back up the database before the restart** (the daemon may keep running; this uses
   SQLite's online backup, which is safe with the daemon's WAL). The new daemon migrates
   the database to schema 9 at its first start, and an older build refuses a schema-9
   database, so a rollback needs this copy:

   ```bash
   sudo -u switchboard /usr/bin/python3 -I -c 'import sqlite3; s = sqlite3.connect("/var/lib/switchboard/switchboard.db"); d = sqlite3.connect("/var/lib/switchboard/switchboard.db.pre-m4r"); s.backup(d); d.close()'
   ```

   (Use your `db_path` if it differs.) Keep the copy until the upgrade has run for a
   while.
<!-- end M4R final fix P -->
1. Get the code without restarting: `cd /opt/switchboard/app && git pull`.
2. The wrapper (step 4), the daemon still running the old code:

   ```bash
   cd /opt/switchboard/app/switchboard
   install -m 0755 -o root -g root deploy/check-worker /usr/local/libexec/switchboard/check-worker
   ```

   `check-worker hook <worktree> <cwd> <timeout 1..3600> 0 -- <argv...>` runs one
   operator workspace hook in a build worktree (`<worktrees>/<repo>/t_<12 hex>`), offline,
   with the same masks, fixed environment and group checks as a validation command. A
   wrapper from before M4R refuses the hook mode (exit 64), so with it every workspace
   hook fails visibly as an infrastructure error (doctor's `hook sandbox` says so).
3. `findmnt -no OPTIONS /proc` must show no `hidepid=` (step 7, "`/proc` without
   `hidepid`"). Without that the daemon cannot read the workers' process CPU, and only
   `tool_overrun` applies to open tools.
4. Optional configuration (step 7): `heartbeat:`, `budget:` and `hooks.events:` in
   `switchboard.yaml`, and `hooks:` per repo in the repo list. The defaults apply
   without them: a 180-minute, 20,000,000-token and 60-dollar cap per task, one automatic
   restart, a notice on the first stall. Check that `/etc/switchboard/switchboard.yaml`
   and the repo list are not writable by `sbworker` or `sbcodex` (`config ownership`).
5. Upgrade the daemon: the commands under "Updating" above (`uv sync`, the Claude CLI
   copy, the dashboard build), then `systemctl restart switchboard`. The database
   migrates itself (migration 9: `run_heartbeats`, `stalls`, `run_usage`, `task_budgets`,
   `budget_extensions`, `hook_runs`, `hook_allows`, additive; every task and delivery runs
   as before). Runs that were open keep running with fresh heartbeat clocks, so nothing
   stalls at boot; tasks that ran before the upgrade have no recorded usage. M5
   therefore takes migration 10.
6. `switchboard doctor`. Up to eight new lines (`codex cost` only with a Codex account,
   `config ownership` only on a server):

   | line | OK when | WARN or FAIL, and the fix |
   | --- | --- | --- |
   | `heartbeat settings` | the thresholds are valid and `tool_max_minutes` is at least the longest validation `timeout_seconds` | names the setting; a short `tool_max_minutes` WARNs |
   | `process probe` | the probe reads its own tree's CPU and (server) `/proc` has no `hidepid` | WARN: "mount /proc without hidepid, or CPU-based hang detection is off (tool_overrun only)"; also WARNs when the Claude SDK's private pid attribute moved |
   | `budget caps` | every cap is above 0 | WARN per cap that is off |
   | `codex cost` | `budget.codex_usd_per_mtok` is set (only with a Codex account) | INFO: "Codex cost not counted; task cost marked incomplete" |
   | `hooks config` | every workspace hook is valid and every event hook command passes the path rules | FAIL naming the hook and the rule |
   | `hook sandbox` | server: `check-worker hook` ran `/bin/true` as `sbworker`, offline; laptop: bwrap or `sandbox-exec` is usable | FAIL: install the updated `check-worker`, set `delivery.check_worker_cli` |
   | `config ownership` | server: `switchboard.yaml`, `accounts.yaml` and the repo list (and their directories) are not writable by the worker users | FAIL: `chown root:switchboard`, `chmod 0640` |
   | `account hooks` | INFO: hooks found in an account's `settings.json` or `config.toml` (names only) | none |

   Doctor's `hook sandbox` makes `/srv/switchboard/worktrees/_doctor/t_000000000000` (root
   on a server) and leaves it there.
7. Checklist items 1 and 20, then the "M4R live checklist" (step 11) once, before you
   rely on it.

<!-- M4R final fix P (P1): an earlier text said a rollback needed nothing; it needs the backup -->
**Rollback needs the step-0 backup.** An older build refuses the migrated database
(`SchemaTooNew`: "database is at schema version 9; this build knows up to 8. Upgrade
Switchboard."), so it cannot run on what the new daemon wrote. To roll back:

1. `systemctl stop switchboard`, then move the schema-9 database aside, never deleting
   it: `mv /var/lib/switchboard/switchboard.db /var/lib/switchboard/switchboard.db.m4r`,
   and the same for its `switchboard.db-wal` and `switchboard.db-shm` files if they exist.
2. Put the backup in its place: `install -m 0600 -o switchboard -g switchboard
   /var/lib/switchboard/switchboard.db.pre-m4r /var/lib/switchboard/switchboard.db`.
   Everything recorded after the upgrade (tasks, runs, stalls, usage, hook runs) stays
   only in the moved-aside file.
3. Put the previous release's code back (in `/opt/switchboard/app`: check out the commit
   you upgraded from, then `uv sync`) and `systemctl start switchboard`.

With the old `check-worker` the hook mode is refused (exit 64), so a fatal hook fails
visibly instead of running unsandboxed.
<!-- end M4R final fix P -->


### Upgrading to M5

No wrapper, sudoers file or `check-worker` changes: M5 adds no root-run code and no new
sudo hop. The database moves to schema 10, and nothing about how deliveries run changes
until you set `delivery.executor: langgraph`.

The order is: install the new code and environment (the daemon keeps running the old code),
**back up the database**, restart, then `switchboard doctor`.

1. Get the code without restarting: `cd /opt/switchboard/app && git pull`.
2. The environment: the commands under "Updating" (`uv sync --frozen --no-dev`, the Claude
   CLI copy, the dashboard build), or the offline steps of step 6e. This installs the
   LangGraph pins (step 6e, "Dependencies and licences") and, with them, the `switchboard
   backup` command; the running daemon is not affected until the restart.
3. **Back up the database, before the restart** (the one step that cannot wait until
   afterwards). The daemon may keep running; the backup uses SQLite's online copy, which is
   safe with its WAL:

   ```bash
   install -d -o switchboard -g switchboard -m 0700 /var/backups/switchboard
   sudo -u switchboard switchboard backup --config /etc/switchboard --out /var/backups/switchboard
   ```

   The manifest says `schema_version: 9` and `graph-saves.sqlite` `absent` (there is no
   graph saves file yet). The daemon migrates the database to schema 10 at its first start,
   and **an M4R build refuses a schema-10 database** (`SchemaTooNew`), so a rollback needs
   this backup. Keep it until the upgrade has run for a while.
4. Remove any `LANGSMITH_*` or `LANGCHAIN_*` line from `/etc/switchboard/env`.
5. `systemctl restart switchboard`. The database migrates itself (migration 10, additive:
   `workflows.executor_version`, the `graph_threads` table and one index). Every existing
   workflow reads `executor = 'python'` and keeps running on Python; with the default
   setting the daemon imports no LangGraph code and creates no graph saves file.
6. `switchboard doctor`. Up to five new lines (step 6e, "Doctor lines (M5)"); with the
   setting on `python` they are PASS: `langgraph` (the pins), `langgraph tracing`,
   `graph saves` ("absent … LangGraph is not in use"), `executor` ("python: new deliveries
   use the Python executor") and `graph threads`.
7. Checklist item 21, then the "M5 live checklist" (step 11) once.

**Turning LangGraph on and off.** To use it: set `delivery.executor: langgraph`, restart,
and read doctor's `executor` line ("langgraph: new deliveries use LangGraph …"). If it says
"new deliveries use python: …" the startup acceptance failed and the line names the failed
check and its fix: new deliveries are quietly on Python (the known gap in step 6e: Settings
and this line are the only places that say so). To turn it off, set `delivery.executor: python`
and restart. Workflows already pinned to an executor keep it, either way, and a LangGraph
workflow that cannot continue is moved to Python by the repair, run as the daemon user
(step 6e, "The repair"):

```bash
sudo -u switchboard switchboard workflow executor <wf_id> python --config /etc/switchboard
```

**Rollback needs the step-3 backup.** An older build refuses the migrated database
(`SchemaTooNew`: "database is at schema version 10; this build knows up to 9. Upgrade
Switchboard."). To roll back: `systemctl stop switchboard`; move the schema-10 database
aside, never deleting it (`mv /var/lib/switchboard/switchboard.db
/var/lib/switchboard/switchboard.db.m5`, and the same for its `switchboard.db-wal` and
`switchboard.db-shm` if they exist: a stale `-wal` beside the restored file would give a
mixed restore with no error); put the backup's copy in its place (`install -m 0600 -o
switchboard -g switchboard
/var/backups/switchboard/switchboard-backup-<stamp>/switchboard.db
/var/lib/switchboard/switchboard.db`); put the previous release's code back; and
`systemctl start switchboard`. Everything recorded after the upgrade stays only in the
moved-aside file. `graph-saves.sqlite`, if it exists, is ignored by the old build and stays
where it is.

### Upgrading to v1.1

v1.1 is every PR merged after v1.0.0, #30 to #62 (see the CHANGELOG). The database moves
from schema 10 to 20 through migrations 11 to 20, all additive: the `permission_grants`
table (11, yolo mode), `messages.kind` (12), the backlog, a workflow index and port leases
(13 to 15, Phase 1), the PR watcher's tables (16), GitHub issues (17), helper requests (18)
and the learning loop's findings and spend (19). Unverified until run here, like the live
checklists.

What changes for the operator:
- Repos get a new key, `yolo`, which defaults to `false`. Nothing runs without asking until
  you set `yolo: true` on a repo or create a permission grant.
- On by default after the restart: the PR watcher (it polls every delivery PR through the
  daemon's gh login, and its judge calls a Haiku model), helper agents, and the learning loop
  (it spends at most `improve.max_usd_per_week`, $5 by default, of spare quota). GitHub issues
  intake stays off until you set `github_issues.enabled: true` (its keys are in
  `config.example/switchboard.yaml`). To keep the others off, set `pr_watch.enabled`,
  `helpers.enabled` or `improve.enabled` to `false` in `switchboard.yaml` before the restart.
- `deploy/sudoers` and `deploy/sb-netns-exec` changed (Phase 1): both keep the run identity
  variables (`SB_RUN_SLUG`, `SB_WORKTREE`, `SB_REPO_ROOT`, `SB_DB_NAME`,
  `COMPOSE_PROJECT_NAME`, `SB_PORT_BASE`) that the daemon now sets for every agent run. No
  other wrapper, `check-worker` or systemd unit changed (`git diff --stat v1.0.0 HEAD --
  switchboard/deploy`).
- The dashboard build uses **pnpm** instead of npm.

The order: install the new code and environment (the daemon keeps running the old code),
**back up the database**, install the two changed root files, restart, then `switchboard
doctor`.

1. Get the code without restarting: `cd /opt/switchboard/app && git pull`.
2. Once, as root: `corepack enable` (step 1; pnpm ships with Node through corepack). If
   `web-ui/node_modules` was installed by npm, move it aside first
   (`mv /opt/switchboard/app/switchboard/web-ui/node_modules
   /opt/switchboard/app/switchboard/web-ui/node_modules.npm`): pnpm will not reuse it.
   Then run the commands under ["Updating"](#updating), except the restart.
3. **Back up the database, before the restart:**

   ```bash
   sudo -u switchboard switchboard backup --config /etc/switchboard --out /var/backups/switchboard
   ```

   The manifest says `schema_version: 10`. The daemon migrates to schema 20 at its first
   start, and a v1.0.0 build refuses that database, so a rollback needs this backup.
4. As root, from `/opt/switchboard/app/switchboard`, install the two changed files the way
   step 4 does: `sb-netns-exec` (`install -m 0755 -o root -g root -t
   /usr/local/libexec/switchboard deploy/sb-netns-exec`) and the sudoers file (`visudo -cf
   deploy/sudoers` first, then `install -m 0440 deploy/sudoers /etc/sudoers.d/switchboard`
   and `visudo -cf /etc/sudoers.d/switchboard`).
5. `systemctl restart switchboard`. The database migrates itself (migrations 11 to 20).
   Existing tasks, runs and workflows are untouched; there are no grants, watches or issues
   yet.
6. `switchboard doctor`. New lines: `orchestrator account` ("using <alias>", a WARN while it
   has fallen back to another Claude account); `isolation copy <alias>`, `isolation port
   <alias>` and `isolation teardown <alias>` (WARN only, never a FAIL); and a `WARN yolo
   <alias>` per repo with `yolo: true` and a `WARN grant <id>` per grant in force, only once
   you turn one on. The `rule of two` line names those repos and grants too. The `account
   <alias>` lines now probe each login live and say `(live)`.
7. Checklist item 22 (step 11).

**Before you turn on yolo or "Always allow".** Both let Claude's Bash commands and edits
inside the worktree run without asking, inside the sandbox; the gates, the egress allowlist
and Core's publication are unchanged. Read [Yolo mode](../README.md#yolo-mode) and
[Approval cards](../README.md#approval-cards-chat-and-telegram) first. Neither has had a live
security review yet.

**Rollback needs the step-3 backup.** An older build refuses the migrated database
(`SchemaTooNew`: "database is at schema version 20; this build knows up to 10. Upgrade
Switchboard."). The new tables mean nothing to v1.0.0, but it refuses the file anyway, so the
backup is the only way back. Restore it the way the M5 rollback does (["Upgrading to
M5"](#upgrading-to-m5)): stop the daemon, move the schema-19 database and its `-wal` and
`-shm` files aside (never delete them), install the backup's `switchboard.db` at 0600 owned
by the daemon user, put the v1.0.0 code back (and the v1.0.0 `sudoers` and `sb-netns-exec`,
step 4) and start. Everything recorded after the upgrade, grants and PR watches included,
stays only in the moved-aside file.


### Upgrading for connectors

Migration 22 adds the `connector_approvals` table; nothing else changes until you list a
connector. Before you do, on a server: install the updated root scripts, whose namespace
rule now accepts `sb-mcp` (`install -m 0755 -o root -g root -t
/usr/local/libexec/switchboard deploy/sb-netns-exec deploy/egress-setup`), restart, list
the connectors (["Connectors"](#connectors-subscription-connectors)), then **re-run
egress**: `switchboard egress render` as the daemon user and `sudo
/usr/local/libexec/switchboard/egress-setup`, so `sb-mcp` exists and an opted-in repo's
builder namespace holds the connector hosts. Until then connector sessions refuse to start
with that fix line. `switchboard doctor` then shows the `connectors` line and one `WARN
connectors <alias>` per opted-in repo. Run the [connectors live
checklist](#connectors-live-checklist-unverified-until-run-here).

## Appendix: laptop mode

Without `worker_user` (a laptop) every agent runs as you. M3c adds home read confinement
for Claude's sandboxed Bash, best effort (`home_confinement: auto`, the default; ignored
in server mode, where the worker users are the read boundary):

- The sandbox gets `denyRead: [$HOME]` plus `allowRead` for `worktree_root`, every
  registered repo, the toolchain directories that exist (`~/.local/bin`,
  `~/.local/share/uv`, `~/.local/share/mise`, `~/.cache/uv`, `~/.config/uv`, `~/.cargo`,
  `~/.rustup`, `~/.nvm`, `~/.npm`, `~/.pyenv`, `~/.asdf`, `~/.gitconfig`,
  `~/.config/git`) and `home_read_allow`.
- Always denied, also inside an allowed directory: `~/.ssh`, `~/.aws`, `~/.gnupg`,
  `~/.netrc`, `~/.kube`, `~/.docker`, `~/.azure`, `~/.npmrc`, `~/.pypirc`, `~/.config/gh`,
  `~/.config/gcloud`, `~/.claude`, `~/.claude.json`, `~/.codex`, `~/Library/Keychains`,
  `~/.git-credentials`, `~/.config/glab-cli`, `~/.config/hub`, `~/.config/op`,
  `~/.gem/credentials`, `~/.m2/settings.xml`, `~/.gradle/gradle.properties`, `~/.pgpass`,
  `~/.my.cnf`, `~/.mylogin.cnf`, `~/.terraformrc`, `~/.terraform.d`, `~/.boto`,
  `~/.s3cfg`, `~/.vault-token`, `~/.password-store`, `~/.oci`, `~/.yarnrc`,
  `~/.yarnrc.yml`, `~/.config/rclone`, the credential files `~/.cargo/credentials(.toml)`,
  `~/.config/git/credentials` and `~/.local/share/uv/credentials`, the state directory
  (the database), every account config dir and `gh_config_dir`.
- `home_read_allow` takes absolute or `~/...` paths. The daemon refuses to start when an
  entry, `worktree_root` or a repo path is `$HOME` or a parent of it, or overlaps a
  credential location, an account config dir or `gh_config_dir`, or when an entry
  contains the state directory; `repo add` and the repo list reload refuse such a repo
  path the same way. A
  project toolchain elsewhere in your home (`~/Library/Caches/...`, `~/.bun`) must be
  added here, or its commands cannot read it. `home_confinement: off` turns it all off.
- Not confined: the Claude CLI itself and its non-Bash tools (Read, Glob, Grep, Edit run
  outside the sandbox, behind the permission policy), Codex (its sandbox has no read
  restriction; doctor's `codex read isolation` FAILs, naming the gh config dir and the
  Linear key dir too), and
  the macOS Keychain: Claude Code keeps its OAuth token there and the sandbox allows the
  Keychain service, so a sandboxed `security find-generic-password -w` may still read it.
  Use server mode for real isolation.
- `allowRead` needs Claude Code 2.1.246 or later. Doctor reports `home read confinement`
  and a `home canary` WARN ("not run"). `switchboard doctor --canary` runs one real
  sandboxed session (one model turn of a Claude account): `cat` of a random token in
  `~/.switchboard-doctor/canary.txt` must be denied and a control `cat` in the worktree
  must work (FAIL when the token is read; anything short of both is inconclusive, a
  WARN). The folder is created and reused, never deleted. With `worker_user` set (server
  mode) `--canary` only prints a note that it is laptop-only. On macOS `--canary` also runs
  the `claude keychain` check: whether a Claude Code Keychain item exists (existence only,
  through `security find-generic-password -s` without `-w`; FAIL when one does, an
  accepted laptop risk). The same check as a test:
  `SWITCHBOARD_LIVE_CONFIG=<laptop config dir> uv run pytest -m live tests/live/test_home_confinement_live.py`.
  Neither has been run yet (see the M3c execution record).

Remote calls on any host (M4 final security review, M7): fetch, `ls-remote` and push
refuse a repo whose own `.git/config` has a `url.*`, `http.*`, `credential.*`,
`include.*` or `includeIf.*` key (they would steer where the push goes, through which
proxy, with which credential), and doctor's `delivery <alias>` names them; put what you
need in `<state dir>/git/remote.gitconfig`. On a server `.git/config` and `.git/hooks`
are immutable; on a laptop a Codex build run (which runs as you) can still write them,
an accepted risk (making them read-only for Codex on a laptop is not feasible without a
separate user): remote calls refuse the steering keys, every daemon git call forces
`core.hooksPath=/dev/null` and `core.fsmonitor=false`, and reads go through the pin.
<!-- M4S final fix D -->
Since M4S final fix D a Codex build run's sandbox can write only the worktree and the
`.git/objects`, `.git/refs`, `.git/logs` and `.git/worktrees/<task>` its commits need,
never `.git/config` or `.git/hooks`; what can still write them is an approved escape,
an `excluded_commands` entry or the CLIs' own processes. The laptop `.git/config` guard
(M4S) refuses worktrees, agent starts, the freeze and the publish step after a change,
and re-checks right before each of those steps' git calls; keys your own tools only
bookkeep (`git push -u`, VS Code's merge base, `gh repo set-default`, a known remote's
url) do not count.
<!-- end M4S final fix D -->

Deliveries on a laptop (M4): leave `delivery.check_worker_cli` unset. Validation
commands run in bubblewrap started by the daemon on Linux, or under `sandbox-exec` with
`deploy/check-worker.sb` on macOS, best effort ("Accepted risk: validation runs
candidate code": the command runs as you, reads the rest of your home and can reach
local services; credentials, account dirs, the gh dir, the state dir and Keychain
lookups are denied; on macOS also LaunchServices, AppleEvents and every mach service
outside a short allowlist, see section 4). Since M4S a `network: true` command is refused
on a laptop too (`validation.macos_network` and `linux_network` are UNUSED). Doctor's
`delivery sandbox` says `laptop sandbox on linux` when it works, and on a Mac a WARN:
`laptop sandbox on darwin (sandbox-exec), best effort` with the residual risk. M4 live
check (f) has not been run on a Mac yet.

Security on a laptop (M4S), best effort:

- **Egress.** There are no namespaces and no proxy. The Claude Bash sandbox limits a
  builder's commands to its repo's `egress.hosts` (other roles: none); the CLIs have no
  web tools; Codex's sandbox is offline; validation is offline. Not enforced: approved
  command escapes, `sandbox.excluded_commands` and the CLI processes' own connections.
  Doctor's `egress` line is always this WARN. `egress.mode: off` (laptop only) gives every
  run's Claude sandbox `sandbox.network_allowed_domains`, as before M4S.
- **Git credentials.** Build runs reset every git credential helper
  (`credential.helper=`) and the agent sockets (`SSH_AUTH_SOCK`, `SSH_ASKPASS`,
  `GIT_ASKPASS`, ...) are scrubbed, but a determined command can still ask the macOS
  Keychain (`git -c credential.helper=osxkeychain`, `security`). Doctor's `git credential
  helper` WARNs when your git uses such a helper and a repo lists a git host in
  `egress.hosts`: remove the host or the helper.
- **The `.git/config` guard.** `.git/config` is not immutable on a laptop, so Core records
  its sha256 (`switchboard repo add`, or the first daemon start after the upgrade, as
  `upgrade`) and saves a copy under `<state dir>/git/trusted-config/`. A worktree add, an
  agent start or session reopen, the freeze step and the files panel are refused once it
  changed (a build run may have written a filter or a hook setting), with the fix: review
  it (`git -C <repo> config --list --show-origin`), then `switchboard repo
  trust-git-config <alias> [--yes]`, which shows the diff against the saved copy, asks and
  records it (exit 0 recorded, 1 declined or refused, 2 unknown repo or server mode). An
  `include.path`, `includeIf.*` or `extensions.worktreeConfig` entry, a symlink or a
  config over 1 MiB is always refused (the hash cannot cover what it pulls in). Doctor's
  `git config guard` reports it.

<!-- M3c github login -->
GitHub on a laptop: off until you sign the daemon in (`~/.config/gh` is never used).
`switchboard github login --config <dir>` creates `<state dir>/gh` (the directory of
`db_path`, 0700, which the sandbox already denies), runs gh's own login there (browser or
one-time code; your shell's `GH_TOKEN` / `GITHUB_TOKEN` is not passed on), verifies it,
and appends `gh_config_dir` to your `switchboard.yaml` (a `switchboard.yaml.bak-<time>`
copy is kept); restart the daemon to use it. `switchboard github status` and `switchboard
github logout --yes` work as on a server. By hand (fallback): `GH_CONFIG_DIR=<dir> gh auth
login --hostname github.com --git-protocol https --insecure-storage`, then set
`gh_config_dir: <dir>`. As noted above, laptop-mode Codex can still read that directory.
<!-- end M3c github login -->
