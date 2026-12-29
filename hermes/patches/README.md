# Fixes for Hermes itself

Some problems the Bots hit are caused in [Hermes Agent](https://github.com/NousResearch/hermes-agent), not in this repository. Those are fixed where they come from: as patches to Hermes, sent upstream as pull requests.

Until a Hermes release carries one, the VM's Hermes runs it (Patrick's answer A on q-hermes-vm-patches, 26 Nov 2026). `series.json` names, for each Hermes commit the VM may run, the patches it takes in order, and `scripts/hermes_patches.py` puts them on at every install, from `apply.py`, as the `hermes` user: the checkout's HEAD stays the pinned commit, and the patches sit in its index and working tree. A checkout that is neither the commit nor the commit with its series stops the install with nothing changed. A patch leaves the series when the release the VM moves to carries the fix. Nothing is ever applied by hand.

## Layout

| Folder | What it holds |
|---|---|
| `v0.22.5/` | The patches made against Hermes v0.22.5 (`bf0203a794a07aac3ff764972ab9087baa4e4f4e`). They apply in number order |
| `v0.23.0/` | The patches made against Hermes v0.23.0 (`2bd378ed1b8d6bf2192cb26e0a55ff3091e6bd19`). 0011 and 0013 also apply to upstream `main` as they are |
| `v0.23.2/` | The patches made against Hermes v0.23.2 (`ae2a81ccc00e9b7c06301523e5bb09608397149c`), the version the VM runs since 16 Nov 2026 |
| `main/` | The patches remade on upstream `main`, where upstream had changed the same lines. 0002, 0003 and 0004 apply to upstream `main` as they are, so they have no copy here |
| `followups/` | Commits for the upstream pull request branches that answer upstream's code health check, each at its cause |

To apply the v0.22.5 series on a checkout of that commit:

```bash
git am v0.22.5/*.patch
```

## On v0.23.0

The VM and Patrick's Desktop run Hermes v0.23.0 (`2bd378ed1b8d6bf2192cb26e0a55ff3091e6bd19`), the version `src/thornswood_decisions/contracts.json` pins. None of these fixes is in v0.23.0 yet. Applied one after another with `git am --3way`, these apply on it as they are:

```bash
git am --3way main/0001-spill-path-idle-sandbox.patch v0.22.5/0002-ratelimit-headers-logged.patch v0.22.5/0003-spill-fallback-posix-path.patch v0.22.5/0004-aux-codex-pick-by-model.patch v0.22.5/0005-desktop-relay-local-source-once-it-signals.patch main/0006-desktop-scheduled-jobs-every-gateway.patch v0.22.5/0008-desktop-ready-wait-on-remote.patch main/0007-webhook-coalesce-survives-restart.patch main/0010-display-watch-profile-scope.patch v0.23.0/0011-cron-gated-fire-ends-session.patch v0.23.0/0013-turn-left-early-ends.patch
```

The v0.22.5 copies of 0001 and 0006 do not apply there, because v0.23.0 already has the upstream code their `main/` copies were made for. Neither does 0009: v0.23.0 has upstream's rewrite of that flow.

## On v0.23.2

The VM runs Hermes v0.23.2 (`ae2a81ccc00e9b7c06301523e5bb09608397149c`), the version `src/thornswood_decisions/contracts.json` pins since 16 Nov 2026. 0011 and 0013 to 0023 apply on it as they are (checked 29 Dec 2026), and the tests of 0013 to 0023 pass on it:

```bash
git am --3way v0.23.0/0011-cron-gated-fire-ends-session.patch v0.23.0/0013-turn-left-early-ends.patch v0.23.2/0014-codex-fallback-early-reopen.patch v0.23.2/0015-reset-bot-chat-dm-admitted.patch v0.23.2/0016-opus-5-6-keeps-thinking-on.patch v0.23.2/0017-aux-budget-always-thinking.patch v0.23.2/0018-plugin-passes-over-a-fallback.patch v0.23.2/0019-sandbox-cwd-not-a-host-path.patch v0.23.2/0020-reset-bot-chat-keeps-message-agent.patch v0.23.2/0021-bot-reply-arrives-whole.patch v0.23.2/0022-hand-backs-are-separate-exchanges.patch v0.23.2/0023-stopping-a-container-command-stops-it.patch
```

## The patches

| # | Fixes | Upstream pull request | Base for `main/` |
|---|---|---|---|
| 0001 | The "too large" note names a path the Bot can read | #147834 | `5aa8df74` |
| 0002 | A 429 records which rate limit refused it | #147814 | applies as is |
| 0003 | The sandbox fallback path is POSIX on every host | #147815 | applies as is |
| 0004 | An auxiliary Codex call picks the pool entry for its own model | #147816 | applies as is |
| 0005 | Desktop relays This device's Bot Chat when its main connection is remote, and reads it on its own connection | #147835 | not remade |
| 0006 | The Scheduled jobs list shows every connected gateway's jobs, and each job's buttons go to its own gateway | not opened yet | `f0d94882` |
| 0007 | A coalesced webhook delivery survives a gateway restart | not opened yet | `013bde47` (only on `main`) |
| 0008 | A remote dashboard's READY wait runs on the remote, not as one ssh login a second | not opened yet | `c305aedf` |
| 0009 | A source switch resolves the target's address in its dial, not in its commit | not opened yet | not remade |
| 0010 | The Bot Screen watcher reads each home under its own terminal policy | not opened yet | `013bde47` (only on `main`; the file is the same in v0.22.5) |
| 0011 | A cron fire a gate stopped ends the session its owner admitted | not opened yet | made on v0.23.0; applies to `main` as is |
| 0013 | A turn that leaves the loop early still fires on_session_end | not opened yet | made on v0.23.0; applies to `main` (`ddc5d27e`, 11 Nov 2026) as is |
| 0014 | A benched Codex fallback is probed for an early reopen before it is skipped | not opened yet | made on v0.23.2 |
| 0015 | A Bot DM into a Bot Chat that was reset is admitted, not refused `admission_conflict` | not opened yet | made on v0.23.2; upstream `main` (`c925e8bb`, 26 Nov 2026) has the same check |
| 0016 | A call that wants thinking off is not refused on Opus 5.6, and Opus 5.6 has a price | not needed: upstream `main` has it (`2514a123`, 21 Dec 2026) | made on v0.23.2 |
| 0017 | A helper's small budget no longer comes back empty on a model that always thinks | not opened yet | made on v0.23.2; needs 0016 |
| 0018 | A plugin can pass over a fallback route that would refuse the turn | not opened yet | made on v0.23.2 |
| 0019 | A container's working folder is not looked for on the machine | not opened yet | made on v0.23.2; upstream `main` (`a262680b`, 23 Dec 2026) has the same cause |
| 0020 | A Bot Chat that was reset keeps `message_agent` and the teammate section of its prompt | not opened yet | made on v0.23.2 |
| 0021 | A Bot's reply of more than about 1,900 characters reaches its sender whole, not empty | not opened yet | made on v0.23.2 |
| 0022 | Hand-backs from several Bots do not use up the limit on one exchange | not opened yet | made on v0.23.2 |
| 0023 | Stopping a command in a container stops the command, with all it started | not opened yet | made on v0.23.2 |

GitHub allows an account without write access five open pull requests in a repository, so the later patches open as the earlier ones merge or close.

## 0001: the "too large" note names a path the Bot can read

**Cause.** Under the docker backend a Bot's `read_file` and terminal run in its container, but Hermes passed the sandbox registered for the turn, which is none once the idle reaper drops it after 5 minutes (the container itself lives on). Hermes read "no sandbox" as "runs on the host", so the note named `$HERMES_HOME/cache/spillover/<id>.txt`, a path that does not exist in the container.

**Fix.** Bring the sandbox back (`ensure_task_env`, as vision already does) before saving, and treat "no sandbox" as host side only on the local backend. On upstream `main`, which asks `env_uses_host_filesystem(env)` for a live environment, the fix keeps that check and changes only the `env=None` case.

The note then names `/root/.hermes/cache/spillover/<id>.txt` inside the container. The Thornswood guard refuses any path with `.hermes` in it, so this alone does not let a Bot read the file; that waits on each Bot's container mounting only its own caches.

## 0002: a 429 records which rate limit refused it

**Cause.** Hermes read only the reset time from a 429's headers, so which window refused the call (a subscription's 5-hour or weekly window, or a per-minute bucket) was never written down.

**Fix.** Keep every `anthropic-ratelimit-*`, `x-ratelimit-*` and `retry-after` header of a refusal (counters, statuses and times, never a credential) and log them in one line.

## 0003: the sandbox fallback path is POSIX on every host

**Cause.** When a terminal environment names no temp dir, Hermes writes an oversized result inside it at `STORAGE_DIR`, which came from the host's `tempfile.gettempdir()`. On Windows that is a backslash path the environment's POSIX shell cannot use.

**Fix.** Make it `/tmp/hermes-results`, the same default as `BaseEnvironment.get_temp_dir()`, with a test that holds it.

## 0004: an auxiliary Codex call picks the pool entry for its own model

**Cause.** The auxiliary Codex resolver knows the model it will call but asked the pool for an entry without naming one. An unscoped pick honours every model cooldown on an entry, and a Codex entitlement bench lasts a year. An entry benched for models the account was refused came back empty for a model it was never refused, so `auxiliary_client` found no token.

**Fix.** Pass the model to the pick in both Codex callers. The year-long bench on a model the account really cannot use is upstream's design and stays; it now benches only that model. A pick with no model is the unscoped `select()` it always was, so no other provider's path changes.

## 0005: Desktop relays This device's Bot Chat when its main connection is remote

Two commits: the relay, then the lookups.

**Cause, the relay.** Upstream made `relayEligibleRoutes` (`apps/desktop/src/plugins/hermes-bots/relay.ts`) drop the local "This device" source whenever a remote connection is the Desktop's primary, so an unused local runtime is never dialed. A Desktop whose primary is remote can still run a Hermes on this device, whose agents queue `message_agent` envelopes in the local outbox and signal `bot_relay.outbox.pending`. The relay skipped that route anyway, so nothing claimed the envelopes and they sat until their waiters timed out.

**Fix.** Once the local source's own backend signals outbox mail, the relay keeps it as a peer like any other. Until it signals, nothing changes. A signal from the primary, or an untagged one, does not count.

**Cause, the lookups.** Desktop looked This device's Bot Chat up under every remote Bot's name. `probeStoredSession` took an owner only from its caller, so even a chat whose exact owner the store already knew went down the cross-profile ladder, and each remote Bot's name was sent to the chat's real connection, `local`, which has none of them.

**Fix.** The probe starts from the same owner ladder session calls use. An exact owner found there is read once, and a miss there is final. A chat with no known owner walks the profiles as before.

```bash
cd apps/desktop
npm ci --ignore-scripts
npx vitest run src/plugins/hermes-bots/ src/app/session/hooks/use-session-actions/resolve-stored-session.test.ts
```

## 0006: the Scheduled jobs list shows every connected gateway's jobs

**Cause.** The Scheduled jobs page and the sidebar's Cron jobs section asked only the connection in front (`getCronJobs` in `apps/desktop/src/api/cron.ts` is `connectionScoped()`). Jobs on another gateway showed only with that gateway in front, and every per-job call (runs, edit, pause, resume, run now, delete) went to the connection in front, so a job from another gateway could not be worked even once listed.

**Fix.** The all-profiles list now joins every connected gateway's jobs in the main process, the way the unified Sessions list joins their chats (`electron/cron-job-union.ts`). Only already-pooled backends are read, so a refresh never dials one; a gateway is read once; a dead one adds nothing; an error from the connection in front is never hidden. Each job from another gateway carries the `connection_id` that served it, every per-job call goes to that connection under the job's own profile, and rows are keyed by connection and id. On upstream `main`, Stop for a running job also goes to the job's own gateway.

```bash
cd apps/desktop
npm ci --ignore-scripts
npx vitest run electron/cron-job-union.test.ts src/api/cron-job-owner.test.ts src/store/cron.test.ts src/app/cron src/app/chat/sidebar
```

## 0007: a coalesced webhook delivery survives a gateway restart

**Cause.** A coalesced delivery is answered `202 coalesced` before any admission, and GitHub does not resend an answered delivery, so the coalescer's buffer is its only copy. On a stop, `drain_gateway_runtime` withdraws every adapter's message handler before the adapters disconnect. The webhook adapter's disconnect flush then admitted each pending group against the withdrawn ingress, which raised `RuntimeStoreError('not_found')`, and the group was gone. A hard kill lost the buffer outright.

**Fix.** Keep each pending group in a spool in the gateway's home (`webhook_coalesce_pending.json`, 0600, written atomically) until its admission commits. The route's config is never written, since it can hold the HMAC secret; it is read back from the live routes. While ingress is withdrawn a group stays spooled, and when the next run's listener is up every spooled group is admitted as usual. A route that is gone is dropped and named, and an unreadable spool is set aside.

```bash
git am main/0007-webhook-coalesce-survives-restart.patch
python -m pm.build_env --source . --out /venv --group dev --group test --extra messaging
HERMES_PYTHON=/venv/bin/python scripts/run_tests.sh tests/gateway/test_webhook_coalescing.py tests/gateway/test_webhook_adapter.py tests/gateway/test_webhook_authority.py -q -rfE
```

## 0008: a remote dashboard's READY wait runs on the remote

**Cause.** While a remote dashboard boots, `scrapeReadyPort` (`electron/remote-lifecycle.ts`) re-read its spawn log with a new `cat` exec every 750 ms. Windows OpenSSH has no ControlMaster, so every exec is its own ssh login: about 40 logins in 40 seconds for one boot, which made sshd and systemd-logind the remote's busiest processes.

**Fix.** One exec waits on the remote for up to 10 seconds until the log names a port (grep only gates the wait; the Desktop's READY pattern still decides), then prints the log. A boot costs one login per 10 seconds, and the deadline is unchanged. The v0.22.5 copy applies on 0006.

## 0009: a source switch resolves the target's address in its dial

**Cause.** In `selectConnection` (`store/connections.ts`) the dial (135 second budget) found the socket open, then the commit (20 second budget, after the old bindings are severed) looked up the target's descriptor through `getConnectionFor`, which waited on main rebuilding that route's backend. The commit lands only once that descriptor is published, so a switch right after a gateway restart timed out at exactly 20 seconds.

**Fix.** `openGatewayAgent` resolves the descriptor together with the socket, on the dial's budget, and returns it; a failed lookup fails the dial before anything is touched. `selectConnection` hands it to `ensureGatewayAgent`, which publishes it with no lookup of its own. No budget changed. It applies on 0008. Upstream `main` has since rewritten this flow, so its copy is made when it is opened.

## 0010: the Bot Screen watcher reads each home under its own terminal policy

**Cause.** The serve backend's watcher (`tui_gateway/methods_display_watch.py`) re-reads every served home's screen when its files move, and checks for idle screens every 30 seconds, under `HERMES_HOME` alone. The status read re-attaches a sandbox-hosted screen, which acquires a terminal environment, so it ran on the launch profile's terminal policy. Each serve process built a container keyed and mounted as one Bot but rooted at its own Bot's working folder: five stray containers within half a second of one Bot Screen opening.

**Fix.** Bind the watched home's full runtime scope (home, secrets, terminal) for each poll, as `@_profile_scoped` does for a `display.*` call. The re-attach then finds the profile's own container.

```bash
git am main/0010-display-watch-profile-scope.patch
python -m pm.build_env --source . --out /venv --group dev --group test --extra messaging
HERMES_PYTHON=/venv/bin/python scripts/run_tests.sh tests/tui_gateway/test_display_watch.py tests/tui_gateway/test_display_methods.py -q -rfE
```

## 0011: a cron fire a gate stopped ends the session its owner admitted

**Cause.** On the canonical cron path the gateway admits each fire's session row (`gateway/session_cron._create`) before `run_job` runs its gates. Only `_finalize_cron_session` ends a cron row, and it runs after an agent turn. A fire that a gate stopped (the job's script said `{"wakeAgent": false}`, a monitor gate, an empty payload) runs no agent, so its row stayed open with no messages until the next gateway start reaped it as `startup_orphan_reap`. Bramble's `tw-owed-wake` runs every five minutes and sleeps on almost every run, so each run left one empty session (TWHermesAgents #63).

**Fix.** When a gate returns, `run_job` ends the row through the owner's store, which is already open, so nothing new is opened (`test_wake_gate_false_never_opens_session_db` still holds). A gated run is a completed run, so it is booked as `cron_complete`, as a silent run is. A fire with no owner (a `no_agent` job) had no row admitted and ends nothing.

```bash
git am v0.23.0/0011-cron-gated-fire-ends-session.patch
python -m pm.build_env --source . --out /venv --group dev --group test --extra messaging
HERMES_PYTHON=/venv/bin/python scripts/run_tests.sh tests/cron/test_sessiondb_init_hang.py -q -rfE
```

## 0013: a turn that leaves the loop early still fires on_session_end

**Cause.** `on_session_end` is Hermes's per-turn end hook, and `finalize_turn` fires it. The terminal failure paths (a non-retryable API error, retry exhaustion, a preflight timeout, a content-policy refusal) return their envelope from inside the loop and never reach `finalize_turn`, so for them the hook never fired. On 11 Nov 2026, from 7:48 to 8:48 PM UTC, twelve of Bramble's turns hit Anthropic's 429 for Patrick's weekly limit. None had a fallback it could use (the credits route was refused as not Anthropic, there is no Codex login on the VM, and the admission proxy refuses Qwen any tools). Each ended in 1 to 258 seconds with "Non-retryable client error", and SessionDB closed each one. `thornswood_live`, which drops a turn on `on_session_end`, kept all twelve as "Thinking" on the app's Board for hours, until the gateway restarted. The turn gate's tickets for them were not given back either, and each held its place in the fleet queue until its ten minutes ran out.

**Fix.** `run_conversation` fires `on_session_end` once, with `completed`, `failed`, `interrupted` and the exit reason from the envelope, when `finalize_turn` did not. `finalize_turn` marks the turns it ended. A turn with persistence off gets no hook, as in `finalize_turn`.

Its tests (`tests/agent/test_turn_end_hook_early_exit.py`) have not been run here: the session that wrote it could not install Hermes. The patch adds lines to `agent/conversation_loop.py`, which upstream's code health check caps by size; if the check refuses it, the helper moves to a sibling file.

```bash
git am v0.23.0/0013-turn-left-early-ends.patch
python -m pm.build_env --source . --out /venv --group dev --group test --extra messaging
HERMES_PYTHON=/venv/bin/python scripts/run_tests.sh tests/agent/test_turn_end_hook_early_exit.py tests/agent/test_turn_finalizer_cleanup_guard.py -q -rfE
```

## 0014: a benched Codex fallback is probed for an early reopen before it is skipped

**Cause.** A Codex 429 benches the pool entry until the window's `resets_at`, which can be days out. The window can reopen sooner, and the pool's usage probe notices, but only on `select()`. `_candidate_pool_exhausted` (`agent/chat_completion_helpers.py`) asks `has_available` and `next_available_at`, which never run the probe, so a Codex fallback benched past the retry cap was skipped on every turn until its `resets_at`. Read on the VM on 26 Nov 2026: Bramble's Codex entry was benched "exhausted" until 2 Dec, 2:04 AM UTC, while `hermes usage` said 23% of the week used, and every turn Claude refused had no fallback.

**Fix.** Ask `lift_reopened_cooldowns` for the candidate's model before skipping it, at most once per probe interval per agent, as the primary's restore check (`_primary_quota_reopened_early`) already does. A probe that errors keeps the skip; a short throttle still gets its chance without one; other providers are not probed.

```bash
git am v0.23.2/0014-codex-fallback-early-reopen.patch
python -m pytest -q tests/agent/test_fallback_codex_quota_reopen.py tests/agent/test_provider_fallback.py tests/agent/test_fallback_restore_codex_early_reopen.py
```

## 0015: a Bot DM into a Bot Chat that was reset is admitted

**Cause.** `message_agent` pins each delivery to the Bot Chat its sender finds: `find_canonical_live_owner` (`tools/bot_live_delivery.py`) reads the row titled "Bot Chat" and takes its compression tip. A reset (`/new`, an idle or daily reset) keeps that title and the chat's FIFO on its creation id while the route moves to a new segment, and a reset is no compression, so the pin stays the creation id. The door (`_deliver` in `gateway/session_bot.py`) compared the pin only with the route's current segment and refused anything else `admission_conflict`, which the sender reports as "Live delivery admission could not be confirmed: admission_conflict. Do not resend." Read on the VM on 26 Nov 2026: Bramble's Bot Chat was reset on 13 Nov 03:28 UTC, and since 19 Nov every one of the 73 messages the five workers sent Bramble came back that way, while every message between workers was queued.

**Fix.** The door also takes a pin that is the Bot Chat's own id, the `ref` it admits into. A pin naming any other chat is still refused. Its test (`tests/gateway/test_bot_chat_reset_delivery_pin.py`) fails on v0.23.2 at that refusal and passes with the fix; the 60 test files that use the door pass with it, apart from six tests that need `snowballstemmer`, which the test environment here lacks.

```bash
git am v0.23.2/0015-reset-bot-chat-dm-admitted.patch
python -m pytest -q tests/gateway/test_bot_chat_reset_delivery_pin.py tests/gateway/test_bot_chat_unadoptable_local_title.py tests/gateway/test_peer_dm_bot_chat_headless.py tests/gateway/test_handoff_local_receipt.py
```

## 0016: a call that wants thinking off is not refused on Opus 5.6

**Cause.** Opus 5.6 always thinks and answers `thinking: {"type": "disabled"}` with HTTP 400. Hermes leaves that field out only for the models in `_MANDATORY_THINKING_CLAUDE_SUBSTRINGS` (`agent/anthropic_adapter.py`), and v0.23.2 names Opus 5.5 there but not Opus 5.6. So the smart approval verdict, session titles and the compression fast lane, which all ask for thinking off, would be refused, and a refused verdict counts as an escalation. The price list (`agent/usage_pricing.py`) did not have the model either.

**Fix.** Opus 5.6 is on both lists. Its tests fail on v0.23.2 without the fix and pass with it.

```bash
git am v0.23.2/0016-opus-5-6-keeps-thinking-on.patch
python -m pytest -q tests/agent/test_anthropic_thinking_disable.py tests/agent/test_usage_pricing.py
```

## 0017: a small answer budget on a model that always thinks

**Cause.** The smart approval verdict is asked with thinking off and `max_tokens=16` (`tools/approval_smart.py`), enough for its one word. Opus 5.6 always thinks, so on a call that carries the cap the 16 tokens go to the thinking, the reply is empty with `stop_reason: max_tokens`, and an empty verdict counts as an escalation. The plan's own route sends no cap, and neither does Codex, so this is only for a route that sends one: here, the API credits.

**Fix.** When a caller switched thinking off and the model cannot, the Anthropic adapter (`agent/auxiliary_client.py`) asks for the lowest effort and leaves `max_tokens` at the model's own output ceiling, because the caller sized its cap for an answer without thinking. Of its 12 tests, 8 fail without the fix.

```bash
git am v0.23.2/0017-aux-budget-always-thinking.patch
python -m pytest -q tests/agent/test_auxiliary_always_thinking_budget.py
```

## 0018: a fallback that would refuse the turn is passed over

**Cause.** A profile's `fallback_providers` is the same for every turn, and Hermes switches to the next entry without asking whether it takes this one. The credits route takes only Bramble's low-risk turns, so at a Claude limit every other turn of Bramble's switched to it, got the proxy's 403 and only then moved on: 148 times from 20 to 22 Dec 2026.

**Fix.** A new plugin hook, `pre_model_fallback`, asked before the switch, for the turn's own chain and for a helper call's walk of it. `{"action": "skip"}` passes the entry over for that switch only; anything else, a hook that fails included, allows it. The guard plugin answers it from `tw-policy` (`TurnGate.before_fallback`, the op `route_takes`), by the same rules the proxy uses, which still refuses a request that should not be there.

```bash
git am v0.23.2/0018-plugin-passes-over-a-fallback.patch
python -m pytest -q tests/plugins/test_pre_model_fallback_hook.py tests/agent/test_provider_fallback.py tests/agent/test_auxiliary_fallback_multihop.py
```

## 0019: a container's working folder is not looked for on the machine

**Cause.** `terminal.cwd` is `/workspace` in every Bot's settings, a folder inside the Bot's own container. Hermes took it for a folder of the machine (`agent/runtime_cwd.py`), looked for it several times while it put a turn's prompt together, and warned "TERMINAL_CWD does not exist: /workspace" each time: 3,627 lines in Bramble's log on 22 Dec 2026. The other five Bots' turns run under a session's own folder, which Hermes reads first, so only Bramble's log has them.

It changed nothing Bramble was told: Hermes then used the gateway's own folder, which holds no project notes and no repository. A folder of the machine that happened to be called `/workspace` would have been read as the Bot's project.

**Fix.** The setting is read as a folder of the machine only where the terminal works in one: the local backend, or docker mounting the machine's folder. Hermes already had that rule for a session's terminal (`terminal_uses_host_cwd`), so it moves to `agent/runtime_cwd.py` and both use it. A missing folder on the local backend still warns.

```bash
git am v0.23.2/0019-sandbox-cwd-not-a-host-path.patch
python -m pytest -q tests/agent/test_runtime_cwd.py tests/gateway/test_session_policy_remote_cwd.py
```

## 0020: a Bot Chat that was reset keeps message_agent

**Cause.** A reset opens a new segment and keeps the title "Bot Chat" on the one it ended, where every delivery looks for it (0015 is the door's side of that). What gives a chat the `message_agent` tool, the teammate section of its prompt and their refresh (`tools/bot_mode_dm.py`, `agent/system_prompt.py`, `agent/conversation_loop.py`, `tui_gateway/model_switch.py`, `tui_gateway/prompt_turn.py`) each read the running segment's own title instead. Read on the VM on 23 Dec 2026: Bramble's Bot Chat was reset on 12 Nov 2026 at 8:28 PM Mountain, when its context could be compressed no further, and Bramble last called `message_agent` that day at 3:28 PM. For six weeks it was sent the workers' questions and could answer none of them there.

**Fix.** The store says whether a segment continues the canonical Bot Chat (`continues_bot_chat` in `hermes_state_titles.py`), walking back over resets and compressions only, and the five places share one reading of it (`bot_mode_title`). The title does not move, and a branch or a helper's session is no Bot Chat. A chat already without the section, Bramble's, has its prompt rebuilt once at its next turn. Its test fails on v0.23.2 and passes with the fix.

```bash
git am v0.23.2/0020-reset-bot-chat-keeps-message-agent.patch
python -m pytest -q tests/gateway/test_bot_chat_reset_keeps_bot_mode.py tests/tools/test_bot_mode_dm.py tests/tools/test_bot_mode_probe.py
```

## 0021: a Bot's reply arrives whole

**Cause.** The reply to a `message_agent` comes back as the output of a background process: one JSON line, whose spawner sizes the notice like a message (`REPLY_COMPLETION_CHARS`). The gateway's watcher (`_build_process_completion_event` in `gateway/run_notifications.py`) built its own notice with a fixed 2,000 characters and then dropped everything up to the first line end, which for one line is its own. So a reply of more than about 1,900 characters arrived with nothing in it: 13 of the 626 replies kept on the VM on 23 Dec 2026 are that long.

**Fix.** The watcher takes the spawner's size, as the registry's own notices do, and a cut that leaves one line keeps that line's tail. Its tests fail on v0.23.2 and pass with the fix.

```bash
git am v0.23.2/0021-bot-reply-arrives-whole.patch
python -m pytest -q tests/gateway/test_background_process_notifications.py tests/tools/test_notify_on_complete.py
```

## 0022: hand-backs from several Bots are separate exchanges

**Cause.** `gateway.bot_loop_guard.max_hops` (4) ends an exchange in which Bots go on answering each other. The gate (`agent/bot_chain.py`) counted every message from any Bot in one session as the next step of one exchange, and a Bot Chat is one session for all of them. On Friday 25 Dec 2026, from 4:38 to 4:41 PM Mountain, Bramble got four hand-backs from three Bots; its first message to Magpie, at 4:42 PM, was refused as the fifth of an exchange that never was.

**Fix.** The count is kept for each Bot, with its own time, so an exchange that is over also ends in a chat that is never quiet. The limit stays 4: two Bots, a ring of them, or an answer that arrives after another Bot's message still reach it. Three of its four tests fail on v0.23.2 and pass with the fix; the fourth holds the limit for two Bots that wake a third by turns.

```bash
git am v0.23.2/0022-hand-backs-are-separate-exchanges.patch
python -m pytest -q tests/agent/test_bot_chain.py tests/tools/test_bot_mode_dm_chain.py tests/gateway/test_bot_to_bot_chain.py
```

## 0023: stopping a command in a container stops it

**Cause.** A command in a container was stopped by killing the `docker exec` client that waited for it, which leaves the command running, and a background job by one `kill` of the wrapper that started it, which leaves the job. On 29 Dec 2026 Wisp killed two builds at 1:23 PM Mountain, and their compilers ran on until 1:28 PM.

**Fix.** A background job leads a process group of its own, and the kill ends the group. A foreground command is started under an id of its own, and a timeout, an interrupt or a stop finds its shell by that id inside the container and ends its group: TERM, two seconds, then KILL. A background job another command started is left alone. Its five tests run against a real container; four fail on v0.23.2, and all pass with the fix.

```bash
git am v0.23.2/0023-stopping-a-container-command-stops-it.patch
HERMES_TEST_DOCKER_IMAGE=debian:13-slim python -m pytest -q tests/tools/test_docker_backend_real.py tests/tools/test_docker_environment.py tests/tools/test_process_registry.py
```

## The follow-up commits

Upstream's blocking code health check failed four of the first five pull requests, and 0006: a file grew past its size cap, or new code caught every exception. Each commit in `followups/` fixes one at its cause: the one exception the code can raise is caught by name, and new code goes in a topical sibling file with the existing code it belongs with. They go on the upstream pull request branches as ordinary commits.

| Follow-up | For |
|---|---|
| `spill-path-idle-sandbox.patch` | 0001 |
| `ratelimit-headers-logged.patch` | 0002 |
| `aux-codex-pick-by-model.patch` | 0004 |
| `desktop-local-source-relay.patch` | 0005 |
| `desktop-cron-every-gateway.patch` | 0006 |
