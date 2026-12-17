# Shared controller

The Python controller is required for live vault writes and checkpoints. Nothing in this package starts a model call on its own: checkpoints are written live by the agent inside its own session.

## Components

| Files | Purpose |
|---|---|
| `vaultctl.py`, `vault_core.py`, `vault-schema.json` | Shared CLI, schema, containment, locks, snapshots, atomic commits, and exact-byte restore |
| `vault_sources.py` | Claude/Codex transcript fragments, real model attribution, and source-bound coverage |
| `vault_capture.py` | Validates checkpoint proposals and records source-bound receipts; controller alone writes |
| `vault_gate.py` | The one hook gate for every agent with a hooks manifest: session baseline and brief with the session's checkpoint flags, refusal of direct vault-note writes, post-tool validation and turn log, and the Stop request, emitted in the agent's dialect; fails open. A request never claims capture |
| `vault_hooks.py` | Transcript evidence for that gate (Claude Code): the latest human turn, what it wrote and ran, what its last checkpoint covers. Without a readable transcript the gate uses the turn log, git and controller-commit deltas |
| `vault_recall.py` | Read-only session brief, ranked `find`, recall eval over the same ranking, consolidation digest and `(as of <date>)` fact freshness; no index |
| `vault_adapters.py`, `adapters/*.json`, `BRAIN.md` | One data-only manifest per agent (instructions path and strategy, skills dirs, hooks, transcript adapter), validated against `adapters/schema.json`, plus the shared boot block each agent's file is rendered from |
| `vault_hygiene.py` | Deterministic schema/index/priority checks and boot/skill parity against one rendering per installed agent; runtime drift checks when the optional `contrib/windows-audit` baseline is installed |
| `vault_links.py` | `vaultctl.py links`: read-only wikilink audit (missing targets, ambiguous names, unmatched headings and blocks, orphan candidates) |
| `tests/` | Temporary-vault regression tests; no paid model calls |

## Live commands

Run with the configured environment, or provide `--vault`, `--state`, and `--backups` **before** the subcommand for an isolated fixture.

```powershell
python vaultctl.py inspect '02 - Example Project/Example.md'
python vaultctl.py commit --model '<verified-runtime-id>' --reason '<actual change>' --input '<operations.json>'
python vaultctl.py checkpoint --summary --source codex --session '<id>' --transcript '<actual.jsonl>' --input '<checkpoint.json>'
python vaultctl.py checkpoint --summary --source codex --session '<id>' --transcript '<actual.jsonl>' --trivial '<reason>'
python vaultctl.py checkpoint --summary --source <agent> --model '<verified-runtime-id>' --topic '<topic>' --done '<outcome>' --next '<remaining>' --open '<next action>'
python vaultctl.py find '<term>' '<second term>'
python vaultctl.py stamp --model '<verified-runtime-id>'
python vaultctl.py resume '<transaction-id>'
python vaultctl.py snapshots [--prune --keep-days 30 [--apply]]
python vaultctl.py validate
python vaultctl.py hygiene
python vaultctl.py recall-eval [--record]
python vaultctl.py consolidate-context [--days 7] [--mark YYYY-MM-DD]
python vaultctl.py fact-freshness [--max-age-days 90]
python vaultctl.py session-brief
```

Both transcript and attested checkpoints accept summary flags or JSON. Use `--source claude`, `--source codex` or `--source antigravity` with the actual session transcript. Without a transcript, give the agent ID and runtime `--model`; the receipt is marked `attested`. See the vault's `Vault Workflow Contract.md` for JSON formats and restore. A concurrent hash mismatch requires fresh reads and a rebuilt operation; never overwrite the other writer's edit. Existing daily sessions are immutable.

## Checkpoints

Capture is live only. The agent writes each checkpoint in its own session through `checkpoint`; there is no background, scheduled or retrospective model capture. The earlier hourly drain (`VaultQueueDrain`, `drain-queue.ps1`, `vault_queue.py` and the SessionEnd enqueue hook) was removed because it spent the user's plan usage on unattended model runs while they were away. A session that ends without a checkpoint is not summarized automatically; checkpoint it later from its transcript if needed.

`already_covered` needs a matching complete daily section. For a read-only turn, `--trivial 'Explained an existing result.'` and the JSON `{"disposition":"trivial","reason":"Explained an existing result."}` run the same checks, whether the JSON comes from stdin or `--input`. A nonblank reason and evidence are required. A write or durable command detected since the last verified checkpoint calls for a capture. Do not mix `--trivial` with summary fields or `--input`; `--summary` only shortens the output.

For a single day, the smallest useful capture JSON looks like this:

```json
{
  "days": [{
    "topic": "Release checks",
    "sections": {"What Got Done": ["Verified the build.", "Checked the release notes."]},
    "open_next": "Confirm the release date."
  }]
}
```

Each section takes an array of single-line bullets, even for one item. For a turn crossing midnight, include one entry per source-local date with its `day` in `YYYY-MM-DD` form. Use `checkpoint-context` to see the available days and times. A JSON file supplies the whole proposal; do not combine `--input` with summary fields.

Retry identical input in the same human turn to recover the original receipt. Verification output appended to the transcript does not extend the receipt’s byte ranges. Record later work with a new summary. If earlier source bytes changed, inspect the transcript and existing daily note before preparing another checkpoint.

If a checkpoint stops partway through a note transaction, `resume <transaction-id>` finishes the prepared **note writes only**. Retry the original checkpoint in that turn to verify its receipt. While a transcript-bound write is pending, `state-v2/checkpoint-pending/` holds a digest, unit count and time, without transcript text. Keep that state with the transaction. If the original boundary cannot be verified, inspect the existing session rather than assuming coverage from an exit code, timestamp or note name.

Upgrading from a release with the drain: the installer removes the retired SessionEnd hook entry. Remove an existing `VaultQueueDrain` task yourself (`Unregister-ScheduledTask -TaskName VaultQueueDrain`); left in place it can no longer start a model and only logs an error. Leftover queue/spool files can be deleted.

## Reading continuity

`recall-eval` checks headings on the ranked note itself. When several files share a name, give the folder in the expected target, for example `[[Projects/Plan#Signoff]]`. The optional `--record` log distinguishes a missing heading from a missing note.

`consolidate-context --note "Projects/Plan"` reads sessions in date order and counts each linked note once per session. Specify a path if the note name is ambiguous. A filtered review does not advance the consolidation mark.

## Private runtime files

Keep `state-v2/`, any legacy queue/spool files and journals, logs, toggles, lock files, and snapshots out of public source control. The repository ignores the default in-checkout state locations. Custom directories must also be private.

`automation-state.json` with `paused: true` and scope `afk` pauses the scheduled audit; scope `all` also silences live Stop requests. Agent Pulse controls this toggle. Missing means unpaused; unreadable existing state defers scheduled work. It never discards data.

## Optional extras

The scheduled Windows audit and its runtime baseline, the Obsidian debug-port link checker, the read-only Obsidian CLI helper and the Agent Pulse plugin live in the repository's `contrib/` folder; setup does not install them. For a cross-platform nightly `hygiene --fix`, see `docs/scheduling.md`.

## Readable note timestamps

New writes use `September 23, 2026 at 6:20:14 AM (UTC-06:00)`. Legacy ISO timestamps and date-only notes stay valid. To reformat existing ISO metadata, preview with `python vaultctl.py format-times`, then apply with `python vaultctl.py format-times --apply`. Use `python3` on macOS/Linux. This changes only the `updated` representation: original times, offsets, authors and all note bodies remain unchanged. Hash checks, private snapshots and daily-history protection still apply. It skips date-only notes and frozen archives. Operational JSON receipts keep ISO timestamps for machine use.
