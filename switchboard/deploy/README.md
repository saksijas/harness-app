# Deploying Switchboard

How to run Switchboard on the Hetzner box (Debian or Ubuntu, systemd, Tailscale) with
worker isolation. Nothing here is applied automatically: run the steps as root, then
the verification checklist at the end. Paths in commands are relative to
`/opt/switchboard/app/switchboard` unless absolute.

## What isolation means here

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
  `core.fsmonitor=false`, `core.hooksPath=/dev/null`, `core.pager=cat`. A build run of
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
  `GIT_CONFIG_COUNT`/`KEY_n`/`VALUE_n` forcing `core.fsmonitor=false` and
  `core.hooksPath=/dev/null`; the worker's global config stays, commits need `user.*`).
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
every account's config dir (`filesystem.denyRead`, built from `accounts.yaml`), and
`switchboard doctor` FAILs `sandbox` if one is missing. What remains:

- Tools that do not run in the sandbox (Read, Glob, Grep, Edit...) are governed only by
  the permission policy: a worker's Read outside its worktree is not auto-allowed, so it
  reaches you as a permission question. Deny reads of `/srv/switchboard/accounts`.
- Commands in `sandbox.excluded_commands` run outside the sandbox (still behind the
  permission prompt) and are not covered by `denyRead`.
- The CLI itself, as `sbworker`, can read every account's credentials.

Claude and Codex have separate OS users from M3a; per-account users within one runtime
are later.

### Codex isolation

Server mode: Codex runs as `sbcodex`, Claude as `sbworker`, and `codex_worker_user` must
differ from `worker_user` (the daemon refuses to start otherwise). Each account dir is
0700 to its own user, so a sandboxed command (or the agent itself) of one runtime cannot
read the other's credentials and cannot copy a token into a worktree for the daemon to
publish. `switchboard doctor` probes both directions (`sbcodex cannot read <claude
alias>`, `sbworker cannot read <codex alias>`), that Codex homes are 0700, owned by
`sbcodex` and named `/srv/switchboard/accounts/codex-<alias>` like `codex-worker`
requires (`codex homes`), and that `/srv/switchboard/accounts` is `root:root 0711`
(`accounts dir`). Both users can still read each other's worktrees (the shared
`sbwork` group), by design.

`codex-worker` also validates the account home it is given: `CODEX_HOME` (after
`realpath`, so no `..` and no symlink out) must resolve to `/srv/switchboard/accounts/codex-<alias>`,
exactly one path component below the accounts root, and be owned by the user running the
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
`worker user`), and M3c adds home read confinement.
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
| `/usr/local/libexec/switchboard/claude-worker` | root:root | 0755 | runs as `sbworker`, execs the CLI |
| `/opt/switchboard/codex/codex` | root:root | 0755 | the pinned Codex CLI (`codex-cli 0.159.3` or newer) |
| `/usr/local/libexec/switchboard/codex-worker-cli` | root:root | 0755 | `codex_worker_cli`, the daemon's sudo hop to `sbcodex` |
| `/usr/local/libexec/switchboard/codex-worker` | root:root | 0755 | runs as `sbcodex`, validates `CODEX_HOME`, execs the pinned codex |
| `/etc/sudoers.d/switchboard` | root:root | 0440 | `switchboard` may run only `claude-worker` as `sbworker` and `codex-worker` as `sbcodex` |
| `/etc/switchboard/*.yaml` | root:switchboard | 0640 | configuration |
| `/etc/switchboard/env` | root:root | 0600 | `SWITCHBOARD_TELEGRAM_TOKEN=…`, read by systemd |
| `/opt/switchboard/app/switchboard/web-ui/dist` | root:root | 0755 | the built dashboard (step 3), served under `/app/` |
| `/var/lib/switchboard` | switchboard:switchboard | 0700 | database (`StateDirectory`) |
| `/run/switchboard` | switchboard:switchboard | 0700 | API socket (`RuntimeDirectory`) |
| `/srv/switchboard/repos` | switchboard:sbwork | 2750 | clones; `sbwork` may enter, not rename |
| `/srv/switchboard/repos/<alias>` | switchboard:sbwork | 2750 | clone listed in `repos.yaml`; checkout files group-readable only |
| `/srv/switchboard/repos/<alias>/.git` | switchboard:sbwork | 2770 | worktree commits write here; `config` and `hooks` immutable |
| `/srv/switchboard/worktrees` | switchboard:sbwork | 2770 | task worktrees and `_orchestrator/` |
| `/srv/switchboard/accounts` | root:root | 0711 | traversable parent of the account dirs, not listable, writable by nobody |
| `/srv/switchboard/accounts/<claude alias>` | sbworker:sbworker | 0700 | Claude logins (`CLAUDE_CONFIG_DIR`) |
| `/srv/switchboard/accounts/codex-<alias>` | sbcodex:sbcodex | 0700 | Codex logins (`CODEX_HOME`) |
| `/srv/switchboard/plugins` | root:root | 0755 | optional `plugin_dir`: Claude plugins personas may use, without hooks (step 6b) |

## 1. Packages

```bash
apt install git sudo python3 bubblewrap socat nftables curl
curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh
# Node.js 22.12 or later, only to build the dashboard (not needed at runtime):
curl -fsSL https://deb.nodesource.com/setup_24.x | bash - && apt install nodejs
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

`/usr/bin/python3` (root-owned, from the `python3` package) is the interpreter
`switchboard doctor` runs its probes with, as root and as `sbworker`.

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
```

`sbcodex` shares only `sbwork` with the others. `/srv/switchboard/accounts` is
`root:root 0711` so each worker user can reach its own account dir but cannot list the
others or create entries; the dirs themselves are 0700 to their runtime's user (steps 5
and 5b). Leaving it `sbworker:sbworker 0700` locks `sbcodex` out of its home.

The setgid bit on `worktrees` makes every task worktree and `_orchestrator/` (created
by the daemon) belong to `sbwork`; the unit's `UMask=0007` keeps them group-writable.

## 3. Application

```bash
git clone <switchboard repo url> /opt/switchboard/app
cd /opt/switchboard/app/switchboard
UV_PYTHON_INSTALL_DIR=/opt/switchboard/python uv sync --frozen --no-dev
install -D -m 0755 .venv/lib/python3.13/site-packages/claude_agent_sdk/_bundled/claude \
  /opt/switchboard/claude/claude
(cd web-ui && npm ci --ignore-scripts && npm run build)
```

The CLI is copied out of the virtualenv so `sbworker` runs a root-owned binary whose
version matches the SDK. The dashboard is built into `web-ui/dist`, which the daemon
serves under `/app/` (`dashboard_dir` in `switchboard.yaml` overrides the location);
Node is needed only for this build. `--ignore-scripts`: no dependency needs an install
script, so none runs as root. `npm run build` type-checks, builds, and fails if the
service worker would ever answer `/api` requests (`scripts/check-sw.mjs`). Without a
build the daemon still starts, `/` shows the M1 pages and `/app/` is 404;
`switchboard doctor` FAILs its `dashboard` check.

## 4. Wrappers and sudoers

```bash
install -D -m 0755 deploy/worker-cli /usr/local/libexec/switchboard/worker-cli
install -D -m 0755 deploy/claude-worker /usr/local/libexec/switchboard/claude-worker
install -D -m 0755 deploy/codex-worker /usr/local/libexec/switchboard/codex-worker
install -D -m 0755 deploy/codex-worker-cli /usr/local/libexec/switchboard/codex-worker-cli
visudo -cf deploy/sudoers    # check first: a broken file in sudoers.d breaks sudo
install -m 0440 deploy/sudoers /etc/sudoers.d/switchboard
```

Variables cross sudo only through `env_keep` in `/etc/sudoers.d/switchboard`:
`CLAUDE_CONFIG_DIR` (the account, set by Switchboard) and what the Claude Agent SDK
sets for its CLI (`CLAUDE_CODE_ENTRYPOINT`, `CLAUDE_AGENT_SDK_VERSION`,
`CLAUDE_CODE_SDK_READS_SESSION_STATE`, `CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING`,
`PWD`), plus the git pin of every run (read-only runs set all of these, build runs a subset): `GIT_DIR`, `GIT_COMMON_DIR`,
`GIT_WORK_TREE`, `GIT_CONFIG_NOSYSTEM`, `GIT_CONFIG_GLOBAL`, `GIT_OPTIONAL_LOCKS`,
`GIT_PAGER`, `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_0`, `GIT_CONFIG_VALUE_0`,
`GIT_CONFIG_KEY_1`, `GIT_CONFIG_VALUE_1`, `GIT_CONFIG_KEY_2` and `GIT_CONFIG_VALUE_2`,
14 names (see "Accepted risk: workers can write the repo's `.git`" above). The Codex rule keeps
the same git names; `codex-worker` validates them: the three paths must name one task
(`/srv/switchboard/repos/<alias>/.git`, its `worktrees/<task>`, and
`/srv/switchboard/worktrees/<repo>/<task>`, after `realpath`), the switches may only be
`GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_OPTIONAL_LOCKS=0`,
`GIT_PAGER=cat`, and each `GIT_CONFIG_KEY_n`/`VALUE_n` pair only `core.fsmonitor=false`,
`core.hooksPath=/dev/null` or `core.pager=cat`, so the daemon cannot use them to run a
program as `sbcodex`. Codex runs therefore need their repos under
`/srv/switchboard/repos`. `claude-worker` refuses to start without `CLAUDE_CONFIG_DIR` (except for
`--version`), so a missing `env_keep` fails loudly instead of using `sbworker`'s own
`~/.claude`. sudo also ORs its default umask (0022) into the daemon's `UMask=0007`, so
`claude-worker` sets `umask 0007` itself before it starts the CLI; otherwise files the
agent creates (a `.venv`, build output) would be 2750 and the daemon could not remove
the worktree when the task closes. `codex-worker` refuses everything but `app-server --listen stdio://` (and `--version`
on its own), so the daemon cannot make it run `codex exec`, `codex login` or `-c
sandbox_mode=...`; it refuses without `CODEX_HOME`, validates it (see "Codex isolation")
and sets `umask 0007`. Its sudoers rule keeps only `CODEX_HOME`, `PWD` and `TMPDIR` (the
run's private temp dir, validated by the wrapper too): no
`OPENAI_API_KEY` or anything else of the daemon's ever crosses. Always run `visudo -cf`
on the file before installing it. After an SDK upgrade, compare the list with the environment built in
`claude_agent_sdk/_internal/transport/subprocess_cli.py`.

## 5. Claude accounts

For each account alias in `accounts.yaml` (logins are done as `sbworker`, who owns them):

```bash
install -d -o sbworker -g sbworker -m 0700 /srv/switchboard/accounts/claude-a
sudo -u sbworker env HOME=/home/sbworker CLAUDE_CONFIG_DIR=/srv/switchboard/accounts/claude-a \
  /opt/switchboard/claude/claude    # run /login, then /exit
```

`claude-worker` refuses every call but `--version` unless `CLAUDE_CONFIG_DIR` resolves to a
directory directly under `/srv/switchboard/accounts` owned by `sbworker`, so on a server
`switchboard doctor` always checks the account dirs (`claude homes`: that location,
`sbworker`, 0700) and their parent (`accounts dir`: `root:root 0711`), Codex or not.

After re-logging in an expired account:
`sudo -u switchboard /opt/switchboard/app/switchboard/.venv/bin/switchboard account enable claude-a --config /etc/switchboard`.

## 5b. Codex accounts

For each `provider: codex` account (its alias starts with `codex-`; logins are done as
`sbcodex`, who owns them):

```bash
install -d -o sbcodex -g sbcodex -m 0700 /srv/switchboard/accounts/codex-a
sudo -u sbcodex env HOME=/home/sbcodex CODEX_HOME=/srv/switchboard/accounts/codex-a \
  /opt/switchboard/codex/codex login    # device-code login; the binary directly, not the wrapper
```

The login runs the binary directly because `codex-worker` is pinned to the app-server
and refuses `login` on purpose (`switchboard account login` arrives in M3c). Then list it
in `accounts.yaml`:

```yaml
  - alias: codex-a
    provider: codex
    config_dir: /srv/switchboard/accounts/codex-a
    max_runs: 1
```

**Codex trust.** Codex reads a repo's `AGENTS.md` and `.codex/config.toml` only when the
account trusts the project (`[projects."<repo path>"] trust_level = "trusted"` in
`CODEX_HOME/config.toml`; a CLI `-c` override does not grant it, and a worktree inherits
its main repository's trust). Codex writes that entry itself, for the main repository
path, on any `workspace-write` thread start: after one build run on an account, every
later Codex run on that account trusts the repo, read-only Reviewer runs included.
Read-only starts write nothing. So you only need to add it by hand for an account that
has not run a build in the repo yet, for example one that only serves the Reviewer:

```bash
sudo -u switchboard /opt/switchboard/app/switchboard/.venv/bin/switchboard codex-trust \
  --config /etc/switchboard > /tmp/codex-trust.toml
sudo -u sbcodex sh -c 'cat /tmp/codex-trust.toml >> /srv/switchboard/accounts/codex-a/config.toml'
rm /tmp/codex-trust.toml
```

`switchboard codex-trust` prints one block per repo in `repos.yaml` (its explanation goes
to stderr). `switchboard doctor` reports `codex trust <repo>/<account>` for every repo
that ships `AGENTS.md` or `.codex/`, reading the file as `sbcodex`; without trust a run
also gets the note "Codex did not load this repository's AGENTS.md / .codex/config.toml".
Codex runs need their repos under `/srv/switchboard/repos` (`codex-worker` validates the
git pin's paths, section 4).

## 6. Repositories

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
works in a plan task on this host.

Then, as root, once the repo is set up, make its config and hooks immutable (`.git`
stays group-writable, so permissions alone would let `sbworker` rename them away):

```bash
chattr +i /srv/switchboard/repos/app/.git/config
chattr +i /srv/switchboard/repos/app/.git/hooks
```

To change that repo's git config later (`git config …`, a new remote, hooks), run
`chattr -i` on the path first and `chattr +i` again afterwards. See "Accepted risk"
above for what a worker can still do inside `.git`. Keep `extensions.worktreeConfig`
off and `include.path` / `includeIf` out of `.git/config` (doctor FAILs `repo
permissions` otherwise). Repo hooks (`.git/hooks`, `core.hooksPath`) never run for agent
commits: every run pins `core.hooksPath=/dev/null`.

What a worker will find in the repo (its `CLAUDE.md`/`AGENTS.md`, skills, hooks, MCP
servers, and the `roles:` / `allow_mcp` you set for it in `repos.yaml`):
`switchboard repo setup --config /etc/switchboard [ALIAS]`, also in doctor as
`repo setup <alias>`.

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

## 7. Configuration

```bash
install -d -o root -g switchboard -m 0750 /etc/switchboard
install -o root -g switchboard -m 0640 config.example/*.yaml /etc/switchboard/
install -o root -g root -m 0600 /dev/null /etc/switchboard/env
read -rs -p 'Bot token from BotFather: ' token && echo
printf 'SWITCHBOARD_TELEGRAM_TOKEN=%s\n' "$token" > /etc/switchboard/env
unset token
```

`read -rs` keeps the token off the screen and out of the shell history.

Edit `/etc/switchboard/switchboard.yaml`: `tailscale_login`, `web_base_url`
(`https://<host>.<tailnet>.ts.net`), `telegram_chat_id`; `accounts.yaml` and
`repos.yaml` for your accounts and repos. Keep `worker_user`, `worker_cli`,
`bind_socket`, `db_path` and `worktree_root` as in the example. Each repo's
`default_branch` must be a local branch (`main`, not `origin/main`).
`orchestrator_account`
defaults to the first `claude` account.

Codex settings. In server mode (`worker_user` set) both of these are required as soon as
a `codex` account exists, and `codex_worker_user` must differ from `worker_user`:

```yaml
codex_worker_cli: /usr/local/libexec/switchboard/codex-worker-cli
codex_worker_user: sbcodex
```

On a laptop, `codex_cli` names the binary (default `codex` on `PATH`). `codex_model`
picks the model for Codex runs (blank is not allowed; leave it out for the Codex
default). `claude_model` applies to Claude runs only.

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

Fallback, if Serve rejects the `unix:` target or status does not show it:

1. In `/etc/switchboard/switchboard.yaml` set `bind_socket: null` and keep
   `bind_host: 127.0.0.1`, `bind_port: 8700` (loopback only).
2. Block the worker user from that port:
   `install -m 0644 deploy/switchboard.nft /etc/switchboard/switchboard.nft`,
   `nft -f /etc/switchboard/switchboard.nft` (the file flushes its own table first, so
   loading it again does not duplicate the rule), and add
   `include "/etc/switchboard/switchboard.nft"` to `/etc/nftables.conf`, then
   `systemctl enable --now nftables`. The rule **drops** (does not reject) `sbworker`'s
   packets to port 8700: doctor's probe then times out, which it counts as DENIED; a
   `reject` would read as "nothing is listening" and FAIL.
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

## Updating

```bash
cd /opt/switchboard/app && git pull
cd switchboard && UV_PYTHON_INSTALL_DIR=/opt/switchboard/python uv sync --frozen --no-dev
install -m 0755 .venv/lib/python3.13/site-packages/claude_agent_sdk/_bundled/claude \
  /opt/switchboard/claude/claude
(cd web-ui && npm ci --ignore-scripts && npm run build)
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
