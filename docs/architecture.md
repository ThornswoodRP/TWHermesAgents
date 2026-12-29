# Architecture

This page walks through every part of TWHermesAgents: where it runs, as which user, and how a Bot's request travels from a model turn to GitHub. [security.md](security.md) lists the rules each part enforces.

## The machines

| Machine | What runs there |
|---|---|
| **The Bots' VM** | An Ubuntu 24.04 VM (4 cores, 24 GB) on the tailnet. Hermes, the six Bot profiles, the brokers, the decision core, the backups and the follower. Everything in this repository is installed here |
| **The game box** | Thornswood's game servers. Nothing from this repository runs there. Its nightly backup is sent to the VM through an add-only drop |
| **Patrick's machines** | His own Hermes, Hermes Desktop and his phone. They reach the decision core over the tailnet |
| **GitHub** | The repositories the Bots work in, their GitHub Apps, and this repository's CI |

## Hermes and the six profiles

The Bots are six profiles in one Hermes install, under `/home/hermes/.hermes/profiles/<bot>`, all served by one gateway: `tw-hermes-gateway.service`, run as the `hermes` user inside `tw-hermes.slice`.

Each Bot's config is built from the policy by `src/thornswood_guard/profile_config.py` and set by `scripts/apply.py`. The generated copies in `hermes/profiles/` are what gets set, for reading in review. Every Bot has:

- the same model order: OpenAI Codex (`gpt-6.2-sol`) on Patrick's ChatGPT plan, and Claude (`claude-opus-5-6`) on his Claude plan ahead of it once Anthropic's own Claude Code runs on the VM (`policy.yaml` `claude_code.ready`; Patrick, 22 Dec 2026). No config names Hermes's own Claude sign-in. ChatGPT keeps the same issue priority, work scope, investigation and verification as Claude; a route never selects smaller or less important work because of its provider (Patrick, 17 Nov 2026). No provider that bills by use is allowed in a config;
- the toolsets it may never use turned off (browser, code execution, computer use, image and video generation, Discord admin and the rest in `policy.yaml` `toolsets`), and for the five workers, cron as well; web search and page reading are on (15 Nov 2026);
- its terminal, file and code calls run in a rootless podman container (Hermes's docker backend) that sees only the Bot's own working folder at `/workspace`, reaches the public internet and nothing of the VM, its network or the tailnet (`policy.yaml` `tier_a_network`), with one core, 2 GB and none of the VM's swap;
- two plugins: `thornswood_guard` and `thornswood_live`;
- its skills: `thornswood-ops`, `thornswood-guide` and, for Bramble, `bramble-duties`.

`apply.py` never creates or deletes a profile and never touches a Bot's `SOUL.md`, memories, sessions, `auth.json` or any `.env`.

### Claude Code

The way to the Claude plan is Anthropic's own program, Claude Code, run by Nous Research's Hermes add-on `claude-subscription-directsdk-experimental` (Patrick, 22 Dec 2026). It is installed first, and a Bot's model order takes it in a change of its own, once Patrick has signed in and the check passes. `deploy/claude-code.sh` pins one release of each, and the install puts them under `/opt/thornswood-hermes/claude`, on nobody's PATH. When `claude_code.ready` turns true, `apply.py` puts the add-on and its settings in every profile and links the `hermes` user's `~/.local/bin/claude` to the pinned program, which is where the add-on looks. Patrick signs in once on Anthropic's page, and Claude Code keeps that sign-in in `policy.yaml` `claude_code.login`, a folder of the `hermes` user's alone that no Bot may open and no backup holds. The add-on reads the plan's limits before each call and stops before anything is billed as extra usage (`claude_code.settings`). The model order itself is `routes` and `route_chains`. [Running it](operations.md#claude-code) has the sign-in and the check.

## The guard

`src/thornswood_guard/` is both a Python package and a Hermes plugin. Installed into each profile, it registers:

- a `pre_tool_call` hook (`tool_guard.py`) that Hermes runs before every tool a Bot calls. It refuses reads of Hermes's home (all but the folders where Hermes stages the files Patrick sends: a Bot may read a file inside `attachments`, `images` or `cache/documents`, `images`, `audio` or `videos`, named whole, which Hermes mounts read-only into its sandbox; #99), `.env` files, `auth.json`, process environments and the brokers' sockets; shell commands that push, merge or change git settings that run code; edits to the Bot's own config or shared skills; and anything else the policy forbids. A refusal comes back to the Bot with the reason;
- two system prompt sections: rule zero (`rule_zero.md`, "fix the cause, no band-aids, ever") and a short one saying a refusal is a stop. Both are frozen into each new session's prompt, so only a change here can remove them;
- the `tw_git`, `tw_files` and `tw_decide` tools (`brokers.py`), which talk to the brokers over their Unix sockets (a `tw_git` read leaves out the API addresses, node ids and pictures GitHub repeats in every object, because what a Bot reads stays in its context for the whole turn), and the turn gate, which stops any turn the fleet queue did not admit at its first tool call.

The guard reads its rules from `policy.json`, the JSON form of `policy.yaml`, because Hermes's own Python has no YAML library. A test fails if the two differ. If the guard cannot read the policy, every call is refused.

## The brokers

The brokers in `src/thornswood_brokers/` run as their own users, each from a root-owned copy of the release under `/opt/thornswood-hermes`, never from anything the `hermes` user can write. They sit in `tw-brokers.slice`.

| Broker | User | What it does |
|---|---|---|
| `tw-policy` | `tw-policy` | The fleet admission queue, exactly-once receipts, Patrick's decision records, route and credit state, and leases, in one SQLite store |
| `tw-git` | `tw-git` | Every GitHub call. It holds the Apps' keys (mode 400, its own), checks each write against `src/thornswood_guard/github.py`, writes a receipt first, and reads GitHub back before any retry |
| `tw-files` | `tw-files` | Each worker's trees under `/srv/tw/work/<bot>`. It walks every path from a folder handle without following links, and runs checks through `tw-run-check` as the Bot's own user, with no network and only that tree visible |
| `tw-proxy` | `tw-proxy` | The admission proxy on `127.0.0.1:8611`, for model routes that need a key only it can read. It admits a route only once a pull request sets it ready in `admission_proxy.ready` |

The gateway reaches them only through their sockets under `/run/tw-brokers/` (and tw-proxy on 127.0.0.1:8611), each open to a named group. systemd holds those sockets (`tw-policy.socket` and the rest), so a broker that starts again for an install takes the same socket back and a call made meanwhile waits for it instead of being refused. Checks run in `tw-sandbox.slice`, started through `tw-checks.socket` so `tw-files` never needs sudo.

### How a Bot's merge reaches GitHub

1. Bramble's turn asks `tw-policy` for a ticket. The queue admits it only while the host has the memory, swap, load and disk headroom the policy names.
2. Bramble calls the `tw_git` tool. The guard checks the call, and the tool sends it to `tw-git`'s socket.
3. `tw-git` checks it again: only Bramble may merge, only at the pull request's exact head, and only when every required check named in the policy is green there. Where a repository merges through GitHub's auto-merge, `tw-git` turns auto-merge on pinned to that head instead, after reading the branch's rules to confirm GitHub requires the same checks.
4. `tw-git` writes a receipt to `tw-policy`, then signs a short-lived token with Bramble's App key and makes the call.
5. If the answer is lost, `tw-git` reads GitHub back before it does anything again, so a merge never happens twice.

A worker's push follows the same path with the workers' App, and is refused if it touches `main`, a tag, another Bot's branch or a workflow file.

## GitHub Apps

| App | Used by | May |
|---|---|---|
| **thornswood-bramble** | Bramble | Merge, turn on auto-merge, start the listed release and deploy runs, and push a workflow change for Magpie |
| **thornswood-workers** | The five workers | Push to the Bot's own branches and open pull requests. It has no Workflows permission, so GitHub itself refuses a workflow change |
| **thornswood-magpie-actions-read** | Magpie | Read the Actions permissions settings on Thornswood and skymp through the broker |

Their IDs and key paths are in `policy.yaml` under `brokers.apps` and `brokers.magpie_actions_read`.

## The decision core

When a Bot needs Patrick, it opens a card in the decision core (`src/thornswood_decisions/`, the `tw-decide` service). He answers from the installable phone app or the Hermes Desktop pane, signed in with a passkey, and the core tells the Bot the answer. The core also carries his chats with the Bots and with his own Hermes, the live Board, push alerts and voice. [decision-app.md](decision-app.md) covers it in full.

## Patrick's own Hermes

His own Hermes on the VM (my-hermes, the `patrick-hermes` user) is not a Bot and is not set by `apply.py`. Each release's `deploy/decisions/install.sh` gives it two things, as that user: the `thornswood-decisions` plugin link, which adds rule zero to its prompt, and a copy of the `thornswood-coordinator` skill (`hermes/skills/thornswood-coordinator`). The skill holds Patrick's rules for talking to him and the steps for taking any ask he drops in one chat: file it on the board for the Bot that owns its field, follow it, and report status. Its status report comes from `scripts/coordinator_report.py`, which reads the board and the open pull requests with that user's own `gh` sign-in and changes nothing.

## The Grok lanes' computer

Patrick's Grok Bot lanes (Thornswood #5933) audit from Grok Bot's own cloud, and when its included usage runs out they do their read-only work on a "local computer" instead. Since Patrick's answer A on q-5933-lanes-fallback (12 Nov 2026) that computer is this VM, not One. `deploy/install.sh` 6c installs xAI's Grok Bot for Linux from its signed apt repository (the key pinned by fingerprint in `policy.yaml` `grok_lanes`) and makes the `grok-lanes` account: no shell, no sudo, no group but its own, a home under `/srv/tw` with an 8 GB disk cap. `tw-grok-lanes.service` runs the app on a virtual screen as that account in `tw-grok.slice`, with none of the brokers' or the Bots' folders, no `/home`, no `/etc/thornswood` and no way to gain a privilege. `tw-grok-screen.service` shows that screen and the sign-in link on the VM's Tailscale address alone, port 6080, while the app has no local computer registered, and stops by itself after two hours. Patrick signs in once there and turns on Execution on this computer. Each installed result on the ops ledger says whether the local computer is registered, whether the screen is open, the app's version and any problem. Setting `screen_open: true` opens the screen again at the next install, for a change in the app's settings.

Patrick's 17 Nov handoff is 7 AM to midnight Mountain for new worker issues, and midnight to 7 AM for audits. Bramble still works around the clock, and a worker already on an issue may finish after midnight. This repository enforces worker admission and the morning sweep through `work.hours` and `hours.py`; it does not hold Grok Bot's cloud-job schedules. The app service keeps the VM computer available for cloud jobs and is not an audit schedule. Changing worker hours or the instructions here does not reschedule those cloud jobs: their actual schedule must be changed and verified in Grok Bot, using `America/Denver` so daylight saving time follows Mountain time.

## The live Board

`thornswood_live` is a small Hermes plugin in each Bot's profile. It watches four of Hermes's own hooks and blocks nothing: when a turn thinks, which tool it runs by name, and when it ends. It writes one small file per process. `live_reader.py` (`tw-decide-live.service`) reads those files every 2 seconds and sends the core one row per running turn, so the app's Board shows what each Bot is doing right now. No words of a turn, tool arguments or output ever leave it.

## Keeping the VM on main

`tw-follow-main.timer` runs `src/thornswood_brokers/follow_main.py` as root every ten minutes. It:

1. fetches `main` with the VM's own read-only deploy key, checking GitHub's published host keys only;
2. stops if that commit is already installed, or already failed here; a release `current` points at that no run finished installing (a run stopped part way) is installed again, from the release the last finished run installed;
3. puts the commit in a root-owned release folder, `/opt/thornswood-hermes/releases/<commit>`;
4. runs the whole suite at that commit as `tw-ci`, with no network, and installs nothing if a test fails;
5. runs that release's `deploy/install.sh` and, where the decision core is installed, `deploy/decisions/install.sh`; then `apply.py --check` and `apply.py` as `hermes`; then `tw-reload-bots`, which ends the `hermes` user's login sessions and restarts the gateway so every Bot process loads the new code; then the canary;
6. if any of step 5 fails, installs and applies the release that ran before, the same way, and says both.

[operations.md](operations.md) says how to watch it, pause it and roll back by hand.

apt's needrestart never restarts a run of the follower or of any other oneshot unit (`deploy/needrestart/50-thornswood.conf`): on 26 Nov 2026 an unattended library upgrade restarted the follower in the middle of an install.

## Held pull requests join the queue without a turn

`tw-held.timer` runs `src/thornswood_brokers/held_queue.py` as root two minutes after its last run ended. It asks tw-git for `held` in the three repositories, which writes each held pull request's note and puts a green head Patrick said yes to in the merge queue. No model runs, so neither a running sweep nor the admission limits delay it; until 29 Dec 2026 only Bramble's own turns asked, and a compile that held the VM over its swap and load limits kept green heads out of the queue for as long as it ran (#296). Every rule stays in tw-git, which reads one repository once at a time, whoever asks. While Bramble is turned off it does nothing. `journalctl -u tw-held` says what each run queued.

## The Bots' finished trees

`tw-sweep.timer` runs `src/thornswood_brokers/sweep.py` as root every hour, even when the disk floor stops Bot turns. tw-files lists exact branches and commits for quiet, clean task trees. tw-git fetches the current mirrors and checks GitHub for evidence that the work is finished. It accepts a merged pull request on the configured base (including a superseded commit still reachable from the merge or base), an exact closed pull request whose commit is still published, or an exact published commit for a closed numbered task without an open pull request. An absent branch alone does not give that evidence.

Unfinished work does not keep a tree whose commit GitHub already holds. When a quiet, clean tree's commit is its branch's head on GitHub, behind that head, or on the base, the tree is `published`: it goes once nobody has used it for a day, with its exact push bundle, because `tw_git base` with the branch and `tw_files checkout` open it again at that head. A commit GitHub does not hold keeps its tree however long it sits, and so does a tree whose remote branch moved. Until 6 Dec 2026 an open pull request or an open task kept every tree, and on 5 Dec 95 of them (26 GB) put /srv/tw under the 25 GB floor and stopped every Bot turn.

tw-files checks the same tree and commit again under the Bot lock before deletion. The sweep skips lanes with an admitted turn and keeps work for an alternate open pull request that names the same task. A checkout touched within the past hour, or with staged, unstaged, untracked or ignored files, a stash, other local refs, or an unfinished Git operation is preserved. The one exception is what a check left behind: a file git ignores that belongs to the Bot's execution user, which only checks run as. An ignored file the Bot itself wrote still keeps the tree. Only a published copy's exact push bundle may go with it. The sweep logs how many trees it kept by reason and their approximate allocated space. Shared packs may count in more than one tree. Run `sudo /opt/thornswood-hermes/bin/tw-sweep --preview` to see eligibility without removing trees, bundles or duplicate packs.

The hourly sweep also reports free space on the fleet filesystem and its distance from the existing admission floor. If less than 256 MiB remains above that floor, it can run Ubuntu's `apt-get distclean` on the standard package index directory, provided the indexes are on the same filesystem and the package locks are idle. The Ubuntu command also removes the packages apt has downloaded, keeps signed release metadata, and `apt-get update` rebuilds the indexes before package work. Preview reports headroom without running either cleanup.

Each Bot's Tier A folder is a sparse image (`policy.yaml tier_a_disk`), mounted with `discard`, so the space of a file a Bot deletes goes back to the VM's disk, and with `relatime`, so a file that is still read says so.

A Bot's scratch in that folder (`/workspace` in its container) is cleared by the same hourly sweep (`src/thornswood_brokers/scratch.py`). Until 29 Dec 2026 nothing cleared it: Hermes refuses a Bot's `rm -r` in a turn no person watches, the six folders grew to 20.5 GB, and the disk came within 2 GB of the floor that stops every turn. In a folder nothing wrote or read for two days (`scratch_unused_days`), whose every issue is closed with no open pull request, each file goes whose exact content is on a branch of GitHub, as tw-git's mirrors say, and so do a downloaded archive in which that is so of every file, and the objects a compile made there. A program or a library stays, since it may have come in a download. What GitHub does not have, or what cannot be compared, stays where it is. A folder with a git clone in it goes whole or not at all: a change, a staged change, a note or a commit GitHub does not have keeps all of it. In any other folder only the objects a compile made there go, once reads were on record for two days, since the next compile makes them again. A Bot with a running turn is passed over, and so is a folder some process has open. The sweep reads the files as root without following a link or running git on them, remembers what it has to keep in `/var/lib/thornswood/tier-a/scratch.json`, and logs what went and what stayed, and why.

A checkout or base refresh imports a Git bundle with the commits since the repository's start, a commit tw-git keeps in its mirror and moves only when the commits since it pass 50 MB. A tree that lacks the start's history takes it first, from a second bundle that is the same file for all of the Bot's trees, so its pack is the same too. When two tasks of the same Bot import the same pack for the same repository, tw-files compares all its bytes and verifies Git's checksum. The tasks keep their own paths, indexes, refs and work files, with one shared read-only inode for the identical pack. The hourly sweep also recovers copies created before this maintenance was installed. Its journal reports the number of allocated bytes reclaimed. A tree that still has a whole history in a pack of its own (over 100 MB, from before the starts) is moved onto the start's pack by the same sweep: tw-files stores the start's bundle in it, has Git pack again only what that pack lacks, and shares the result. Its refs, index and files stay as they were. One tree takes about half a minute, and a sweep starts none after ten minutes; the next hour goes on. The broker holds the Bot's lock throughout. Writable and protected packs, links outside the inspected set and packs owned by another user or group are left alone.

The copy of the follower that runs is the one already installed, and it calls each new release's own `deploy/install.sh`, `deploy/decisions/install.sh`, `scripts/apply.py` and `tests/`, so those paths stay put. Where a release keeps its Python packages is in its own `deploy/layout.json`; the follower reads it before it runs another release's code (to count its store migrations, or to have it put the store back), and so does One's connector before it takes its two files from a release. A release made before that file keeps its packages at its root.

## Limits and slices

The host's caps are in `policy.yaml` `slices`, rendered into `deploy/systemd/*.slice` by `scripts/render_units.py`, so a cap changes only by pull request.

| Slice | Holds | Memory | CPU |
|---|---|---|---|
| `tw-hermes.slice` | The gateway, and the Claude Code it starts | 4.5 GB | 150% |
| `tw-brokers.slice` | The brokers | 512 MB | 50% |
| `tw-sandbox.slice` | `tw-files` checks | 4 GB | 100% |
| The `hermes` user's slice | The Bots' podman containers | 4 GB | 100% |
| `tw-grok.slice` | The Grok lanes' computer | 2 GB | 100% |

At every boot, before the brokers and the gateway start, `tw-limits-check` reads each slice's caps from the cgroup tree, starts one job of each tier to see where it lands, and checks the swapfile and the Bots' disk quotas. If anything is off, `tw-policy` admits no sandbox job. Free space is not part of it: `tw-policy` reads it at every admit.

## Backups

| When (Mountain time) | What |
|---|---|
| Every hour | `tw-snapshot` copies `tw-policy`'s store with SQLite's backup API |
| 3:30 AM | `tw-backup` writes one archive of the Bots' Hermes home and the policy store, and one of Patrick's own Hermes on the VM (the `patrick-hermes` user), to `/srv/tw/backups`, encrypted to Patrick's age public key, kept 14 days. Sign-ins, `.env` files and keys are never in them. Each SQLite store goes in as a compact copy, so a deleted record is not in it |
| 4:30 AM | `tw-offsite` copies both archives to Google Drive (kept 90 days) and the game box's nightly (kept 30 days, as Thornswood's privacy page promises), and fails if the newest of any kind is over 26 hours old |

The game box sends its nightly as `tw-boxdrop` into an SFTP jail where it can add a file and do nothing else: no list, read, rename, overwrite or delete, and only from the box's address. A stolen box cannot reach any copy it sent. The install sets the jail up once the box's public key is in `deploy/keys/box-drop.pub`. The age key that opens the archives never goes on the VM. Nothing pulls the archives to One: the VM sends them to Drive itself, and One's old SFTP way in went on 14 Dec 2026 (Thornswood #9086).

Bramble's records of its own sweeps (the Hermes session each GitHub wake and scheduled job makes) are deleted after 7 days (`sweep_records` in `policy.yaml`, `sweep_records.py`), by Bramble's own Hermes, about 1,500 messages a call and a minute of calls a check. No chat with a person is one of them. An archive on Drive still holds a deleted one for its 90 days.
