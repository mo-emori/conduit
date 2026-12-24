# conduit System Design v0.3

## Step 3: Claude.ai reverse message ingress

The Claude connector test at Slack timestamp `1797073366.980029` in
`C0C4J6WMLJH` returned history metadata `user=U0C4J6R3221`,
`app_id=A08SF47R6P4`, and `mcp_app={id:A08SF47R6P4,name:Claude}`.
Its `blocks` contain a `mcp_attribution_footer` context block with the
connector suffix `*使用して送信されました* Claude`; the visible text alone is
spoofable. The plain test text correctly failed JSON parsing.

For reverse `message` delivery, conduit verifies the exact Slack timestamp via
history and requires those platform fields, the configured channel and user,
and the footer block. It then removes the exact suffix and parses only the
five-field Base64 wire. The sender must be `claude-kairos`; the receiver must
be the registered ChatGPT browser sender `conduit`. The destination URL comes only from
configuration. Invalid or unverified messages cause no callback and no reply.
History lookup failure also fails closed. This route never starts a Job or
Upload. A live Claude-to-ChatGPT callback remains to be tested.

**Date:** 2026-10-06  
**Project:** `conduit`

## 1. Purpose and boundary

`conduit` is a small conduit between ChatGPT and local Codex execution. It is not an autonomous agent, workflow engine, trust system, context harness, or artifact-management system.

The proven v0.2 path is the baseline:

```text
ChatGPT -> Slack -> conduit -> Codex -> local workspace
        -> final result -> workspace-specific ChatGPT callback
```

v0.3 adds one narrow capability: after implementation or review, explicitly selected local files can be uploaded to Google Drive. This is a separate operation, not automatic behavior of every Codex Job.

## 2. Proven v0.2 baseline

The following behavior is implemented and has already been proven:

- Codex is the only execution actor.
- `conduit` processes one Job at a time. It has no queue, scheduler, worker pool, or parallel Job execution.
- ChatGPT sends a small instruction; Codex explores the selected local workspace for the context it needs.
- ChatGPT performs `LOCAL-AGENT PING` / `LOCAL-AGENT PONG — Worker ready` before sending a Job.
- Logical workspace names and workspace-specific ChatGPT callback destinations are configured in `config.toml`.
- A Job is one JSON object containing exactly `job_id`, `workspace`, and `instruction_base64`.
- The sender mechanically performs instruction UTF-8 encoding, Base64 encoding, JSON serialization, and Slack send in one tool execution. LLM-generated or manually composed Base64, and copying Base64 between steps, are prohibited.
- The callback sends the Codex final message, not exploration logs.
- Codex stdout and stderr are logged locally in real time for diagnosis.
- The conduit virtual environment is removed from each Job environment. `VIRTUAL_ENV`, `PYTHONPATH`, and `PYTHONHOME` are removed, while configured `job_path_prepend` entries are retained.
- Each Job receives a workspace-local `.conduit-tmp/job-<random>` directory through `TMPDIR`; that directory is cleaned after the Job.
- A Git commit is the development baseline. `conduit` does not implement baseline management.

These are historical v0.2 baseline claims, retained for the already tagged v0.3.0. The proposed v0.3.x wire revision in Section 4 changes the Job fields; Drive upload remains a separate, explicit operation.

## 3. v0.3 scope: explicit Drive artifact upload

After implementation or review is complete, ChatGPT or a human may explicitly select workspace-relative file paths for upload. `conduit` uploads those files sequentially to:

```text
My Drive/chatgpt/jobs/<job_id>/
```

There is no `artifacts` subfolder.

For a KAIROS end-to-end run, the explicitly selected paths are:

```text
config.json
main.py
llm.py
risk.py
report.py
tests/test_llm.py
tests/test_risk.py
tests/test_vertical_slice.py
```

`conduit` must not infer artifact paths from Codex final prose, a Git diff, repository scanning, or any automatic artifact-discovery process. ChatGPT or a human supplies the complete path selection explicitly.

## 4. Proposed v0.3.x routing and wire revision

This is a compatibility-breaking proposal for review in ChatGPT before implementation, distinct from the behavior already tagged v0.3.0. `workspace` selects the local execution root; `sender` selects the registered ChatGPT callback destination. They are independent: `workspace=kairos, sender=conduit` executes in `C:/dev/kairos` and returns to the conduit chat.

`config.toml` separates the two registrations:

```toml
[workspaces.conduit]
path = "C:/dev/conduit"

[workspaces.kairos]
path = "C:/dev/kairos"

[senders.conduit]
callback_url = "https://chatgpt.com/c/6ac26caf-b63c-83ec-83d0-9f8d926c3df7"

[senders.kairos]
callback_url = "https://chatgpt.com/c/6acaae4a-3010-83ec-8cfe-d1a773081a3c"
```

Each `[workspaces.<name>]` contains only the local execution path. Each `[senders.<name>]` contains the callback URL for a registered ChatGPT chat. Both Codex and Upload callbacks use `SENDERS[sender].callback_url`, never `WORKSPACES[workspace].callback_url`. The wire carries no arbitrary callback URL.

A Codex Job contains exactly four fields:

```json
{"job_id":"...","workspace":"...","sender":"...","instruction_base64":"..."}
```

Upload remains a separate JSON operation issued after implementation or review. Dispatch is determined from the parsed JSON object: if it contains `operation`, route to the upload parser; otherwise route to the Codex Job parser. The upload object contains exactly five fields:

```json
{
  "operation": "upload",
  "job_id": "...",
  "workspace": "...",
  "sender": "...",
  "paths": ["..."]
}
```

`sender` is mandatory, a non-empty string, and must match a configured `senders` key for both operations. Legacy objects without `sender` are rejected; there is no backward compatibility or implicit callback selection. Existing strict field validation remains: extra or missing fields are rejected, `operation` must equal `upload`, and `paths` must be a non-empty array of non-empty strings with no duplicates. Path strings use `/` separators only; any path containing a backslash is rejected.

`operation` is not added to Jobs as an optional or ignored field. Existing Job ID, workspace, instruction UTF-8/Base64, and upload path validation rules remain in force.

For both wires, the sending tool mechanically performs UTF-8/Base64 encoding where applicable, JSON serialization, and Slack send in one tool execution. LLM-generated or manually composed Base64, copied Base64 between steps, and manually composed JSON escaping remain prohibited.

## 5. Path handling

Every selected path is relative to the configured workspace root and uses `/` separators. Before creating the Drive Job folder or uploading any file, `conduit` validates every requested path and rejects:

- paths containing a backslash;
- absolute paths;
- parent traversal;
- paths that resolve outside the workspace, including through a symlink escape;
- missing files; and
- directories.

One invalid path rejects the entire request before any Drive side effect. A minimal implementation may resolve the workspace root and each path, require the resolved path to remain under the root, and require it to be a regular file. Recursive directory upload is out of scope. These are narrow input checks, not a new filesystem-security framework.

## 6. Minimal Google Drive design

Only the small, proven implementation techniques from the old `chatgpt-agent` `drive_store.py` are candidates for reuse or reference:

- OAuth credentials and token refresh;
- Google Drive v3 service creation;
- a direct child Job-folder existence check and create under a configured parent folder ID;
- `MediaFileUpload`; and
- sequential multi-file upload.

The old artifact lifecycle, manifest, validator, hashes, provenance, trust model, context harness, and protocol architecture must not be imported.

Candidate authentication flow:

```text
credentials.json -> OAuth -> token.json -> refresh
```

`credentials.json` and `token.json` are local secrets/state and must be outside every configured workspace, because `conduit` itself is a registered workspace and these files must never become upload candidates. Prefer a small external local state/config location such as `%APPDATA%/conduit/`; their exact paths may be configuration values. They remain untracked by Git.

Candidate dependencies are:

```text
google-api-python-client
google-auth
google-auth-oauthlib
```

They are design candidates only. v0.3 design review does not add dependencies or credentials.

Human setup creates or selects `My Drive/chatgpt/jobs` once and stores its Google Drive folder ID in `conduit` configuration. `conduit` does not discover `chatgpt` or `jobs` by walking or searching folder names. For an upload, it checks for a child folder named exactly `job_id` directly under the configured `jobs_folder_id`. If one exists, it rejects the entire operation before uploading any file. Otherwise it creates exactly that one child folder; there is no `artifacts` subfolder.

One `job_id` permits one upload operation. A re-upload requires a new ID, such as a suffixed Job ID. v0.3 has no retry, version, update, or overwrite semantics.

Each selected file is uploaded sequentially with its workspace-relative path string as the Drive file name—for example, `tests/test_llm.py`, not `test_llm.py`. The Job folder remains flat while preserving source location and avoiding basename collisions. MIME type guessing is not required; `MediaFileUpload` may use its default behavior.

On success, the result is minimal: `job_id`, `uploaded n/m`, and the Job-folder URL if available from the Drive response or API. On failure, it includes the failed path and a one-line error when applicable. `conduit` does not automatically retry, enqueue, persist, reconcile, roll back, create a manifest, or record the operation in a result database.

## 7. State and ownership

`conduit` remains stateless. It may hold only the short-lived in-process state required to validate and perform the current operation.

Git remains the source and development baseline. Drive is external Job artifact storage for explicitly selected outputs; it is not a Git replacement, development baseline, source-of-truth system, or artifact lifecycle manager.

ChatGPT or a human decides which files to upload and when. `conduit` resolves the workspace, validates the supplied paths, performs the upload, and reports the result. It does not judge artifact quality, completeness, provenance, or promotion status.

## 8. v0.3 non-goals

The following are explicitly outside v0.3:

- artifact discovery, lifecycle, versioning, or a manifest framework;
- Drive sync, download, restore, cleanup, general folder-name search, cache, or database;
- recursive directory upload;
- background or parallel upload;
- automatic retry or retry queue;
- persistence, reconciliation, or rollback;
- Notion integration;
- Claude Code execution; and
- multi-agent execution or orchestration.

The broader standing exclusions also remain: no autonomous planning, workflow engine, trust system, context harness, artifact-management system, general plugin architecture, dashboard, or distributed execution.

## 9. End-to-end success criterion

v0.3 succeeds when an explicit upload request for the listed KAIROS files:

1. resolves the configured KAIROS workspace;
2. validates all workspace-relative file paths before any Drive side effect;
3. confirms no child named `job_id` exists under the configured `jobs_folder_id`, then creates that one child folder;
4. uploads all eight listed files there sequentially, using each workspace-relative path as its Drive file name; and
5. returns the minimal result to ChatGPT.

Before that real KAIROS upload, the single-file E2E must verify that the Drive API accepts `/` in a file name and returns or displays that name as expected. If the real API disproves this assumption, fix only that observed issue before the multi-file E2E. The multi-file E2E then verifies the complete sequential behavior and all-or-nothing prevalidation.

## 10. Development and review order

Work proceeds in this order:

```text
design update
-> minimal implementation
-> single-file E2E, including "/" in the Drive file name
-> multi-file E2E
-> KAIROS real upload of the listed eight files
-> only observed fixes
-> v0.3 complete
```

No Drive implementation or dependency addition occurs during the design-update step.

For the proposed v0.3.x revision, review this design in ChatGPT first. Migration then updates `config.toml`, both parsers and dispatch, and callback selection for Codex and Upload; updates tests and README; and runs end-to-end checks for both paths, including a cross-workspace callback and rejection of legacy wires without `sender`. After implementation and validation, update the Notion page `chatgpt development rules` separately with a concise dated change-history section. This design Job does not modify Notion.

## 11. Anti-bloat rules

Before adding any mechanism, ask:

> Is it required for the proven v0.2 path or the explicit v0.3 upload E2E?

If not, do not add it. Prefer existing platform behavior from ChatGPT, Codex, Git, Slack, the OS, and Google Drive over duplicating it inside `conduit`.

Design and implementation changes must address actual observed problems only. Do not add speculative abstraction, recovery machinery, protocol flexibility, security frameworks, or lifecycle concepts because they might become useful later. Keep the operation synchronous, sequential, explicit, and small.

The sender revision adds no sender manager, routing framework, extra abstraction, or fallback behavior.

## 12. v0.3 definition

`conduit` v0.3 is the proven v0.2 ChatGPT-to-Codex conduit plus one reviewed, explicit operation that uploads selected workspace-relative files to `My Drive/chatgpt/jobs/<job_id>/` and reports the outcome to ChatGPT.

Nothing in v0.3 changes `conduit` into an agent or an artifact-management system.

## 13. Proposed next-version extension: ChatGPT <-> dot messages

**Design proposal for ChatGPT review before implementation.** This extension adds one independent `message` operation on `#dot-jobs` (`C0C8ABT93J7`) in the ChatGPT Agent Slack workspace. Existing `#codex-jobs` (`C0C4J6WMLJH`) remains the Codex Job and Drive Upload channel, with its strict four-field Job and five-field Upload contracts unchanged. Channel selection isolates the new parser; it does not create a generic dispatcher or agent router.

**Wire update after E2E review:** Slack URL autolinking was observed to corrupt raw JSON content. The current inbound dot wire therefore carries UTF-8 Base64 in `content_base64`. Historical observations and the original v0.3 proposal below remain recorded as they occurred.

The dot-to-ChatGPT wire is a standalone JSON object with exactly five fields, in this form:

```json
{"operation":"message","message_id":"...","sender":"dot","receiver":"conduit","content_base64":"<UTF-8 Base64>"}
```

The five fields are `operation`, `message_id`, `sender`, `receiver`, and `content_base64`; `operation` is `message` and `sender` is `dot`. Dot must use a tool or programmatic conversion to Base64-encode its UTF-8 text and verify the result by reverse decoding; it must never guess Base64 manually. Dot's reply has no Markdown fence, prefix, or explanatory text. Slack channel and thread identity are Slack metadata, not JSON wire fields. ChatGPT-to-dot Slack text starts with a real `<@U0C6B7D0M51>` mention followed by an instruction and optionally a JSON envelope with `sender` and `receiver` reversed. Dot replies with standalone JSON in that same Slack thread. Conduit does not need to parse outgoing ChatGPT-to-dot text. Inspect actual inbound Slack event formatting before choosing normalization; do not silently add `html.unescape`.

Proposed `config.toml` addition for the next version (not a change to the current file):

```toml
[dot]
channel_id = "C0C8ABT93J7"
user_id = "U0C6B7D0M51"
```

The existing `#codex-jobs` channel remains in `SLACK_CHANNEL_ID` in `.env` and is not migrated by this proposal. Existing `[senders]` callback URLs remain unchanged.

For inbound dot-to-ChatGPT delivery, `conduit` subscribes to `#dot-jobs` and processes only a validated `message` object from configured Slack user `U0C6B7D0M51` in configured channel `C0C8ABT93J7`. The `sender` field must equal `dot`; the JSON string alone is not authentication. Require a non-empty `message_id`, a non-empty `content_base64` string that strictly decodes as Base64 and UTF-8 to non-empty text, and a `receiver` matching a registered ChatGPT sender such as `conduit`. Reject the old `content` wire, extra fields, malformed or unaddressed events without callback. Resolve the destination through the existing `[senders.<name>].callback_url` registration (the `conduit` chat is https://chatgpt.com/c/6ac26caf-b63c-83ec-83d0-9f8d926c3df7), never through a URL supplied in the message. Forward the decoded content with attribution identifying dot and its Slack thread, using the existing ChatGPT callback and logging conventions. No Codex execution or Drive upload occurs on this path.

Ignore irrelevant events, echoes, and messages from other Slack senders. Process only dot-authored, receiver-targeted, validated messages. Do not add an event-ID cache or other speculative deduplication state. If actual Slack redelivery causes a duplicate callback, investigate the observed behavior and add the smallest fix. The remaining delivery blocker is Slack app membership in `#dot-jobs`, appropriate event subscription, and actual Socket Mode delivery to conduit; none of these is proven by dot's reply.

### Review checklist and minimal E2E

- [x] In `#dot-jobs`, parent message `1791787454.634039` mentioned dot and instructed a JSON reply. Dot user `U0C6B7D0M51` replied at `1791787473.338719` in the same thread with exactly `{"operation":"message","message_id":"dot-test-001","sender":"dot","receiver":"conduit","content":"DOT_JSON_OK"}` and no fence or explanatory text. This proves dot can emit the required JSON; it does not prove conduit receives the channel.
- [ ] Confirm Slack app membership, event subscription, Socket Mode receipt, and actual Slack user/channel/thread fields at conduit.
- [ ] Verify conduit accepts a dot-authored valid reply, logs it, and delivers its content to the registered `conduit` ChatGPT callback end to end.
- [ ] Verify echoes and irrelevant events are ignored; reject malformed or unaddressed content and a forged `sender=dot` from another Slack user. Check for actual redelivery before designing deduplication.

Keep implementation changes minimal: one channel-specific message path using existing callback and logs. Add no polling service, orchestration, generalized routing, persistent message database, retries, or arbitrary callback URL. The next review gate is actual delivery to conduit through Socket Mode, followed by an end-to-end callback to conduit ChatGPT.

## 14. Implemented extension: explicit Drive inputs for Codex Jobs

**Implemented after confirmed full-drive OAuth access and a successful media GET of the dot-created test file.** ChatGPT may explicitly name Google Drive files to download before a Codex Job. Historical claims above remain historical. Upload's exact five-field wire and the independent dot message path do not change.

The Job parser accepts exactly the existing four fields `{job_id, workspace, sender, instruction_base64}` or exactly those four plus `drive_inputs`. The added field is a nonempty array of objects with exactly `file_id` and `name`:

```json
{"job_id":"...","workspace":"...","sender":"...","instruction_base64":"...","drive_inputs":[{"file_id":"<Drive file ID>","name":"batch02/structured_events.json"}]}
```

Keep existing Job validation and callback selection by registered `sender`. Each `file_id` is a nonempty Drive file ID supplied by ChatGPT, not a URL, folder ID, name search, or ID inferred from prose. Each `name` is a safe relative path using `/` only: reject empty names, absolute paths, backslashes, empty or `.`/`..` components, traversal, platform-invalid names, and duplicate names or IDs. Reject case-insensitive name collisions on Windows. Accept at most eight files, at most 10 MiB per file, and at most 25 MiB combined; check metadata before download and enforce byte limits while streaming. Google-native Docs/Sheets/Slides and folders are unsupported; do not export or fetch arbitrary links. Confirm each ID resolves to an accessible, non-trashed binary file before launching Codex. No folder scan or name lookup is involved.

Use the existing Drive OAuth service for metadata and download. `drive_store.py` currently requests the full `drive` scope, but the actual token grant and access to the specific files need review. A `drive.file`-scoped credential may not read files created by dot or another app. Before implementation and E2E, explicitly decide the smallest workable read permission and file-sharing arrangement; do not silently widen scopes, replace credentials, or add an auth framework. A permission or API failure is a failed preflight.

After validating the complete Job, create the existing workspace-local `.conduit-tmp/job-<random>` directory. Download all named files there under `drive_inputs/`, creating only their validated relative paths. Reject destination collisions and symlink escapes. The `workspace-write` Codex sandbox can read these workspace-local paths. Only after every metadata check and bounded download succeeds, append a short machine-generated section mapping each supplied `name` to its local path to the decoded instruction; preserve the original instruction text and meaning. Then launch Codex with the existing workspace and callback behavior. On any preflight failure, launch no Codex process, send the registered `sender` callback a concise `job_id` and failed input/error, and remove the per-job temporary directory. Clean it after Codex success or failure as well. No persistent input store or retry.

### Review and test checklist

- [x] Confirmed existing full-drive OAuth grant and media GET access to a dot-created binary file; no permission change was needed.
- [x] Verify both exact Job shapes; reject extra fields, malformed or empty inputs, duplicate IDs/names, unsafe paths, folders, Google-native files, oversized files, and inaccessible IDs. Preserve existing four-field Job, five-field Upload, and dot message behavior.
- [x] Verify one binary file downloads into the Job temp directory, Codex receives its path, callback uses `sender`, and cleanup runs. Verify a second missing or failed input aborts before Codex, reports one concise error, and cleans partial downloads.
- [ ] After design review, run a BOJ batch02 E2E with the explicitly identified Drive input covering the six missing meetings. Verify the data is present at the supplied path; separately verify the intended join succeeds. Data presence alone does not prove join success.

Keep this extension to strict parsing, bounded sequential downloads, a small path appendix, callback, and cleanup. Do not add prose-based discovery, folder scans, arbitrary link fetching, exports, caching, manifests, persistent artifacts, orchestration, or speculative recovery machinery.

## 15. Current routes and 2026-12-10 JST verification

The current implementation has three routes. This section records current behavior; earlier proposal and historical sections remain as written.

| Route | Request path | Result path | Verification status |
| --- | --- | --- | --- |
| 1: dot to ChatGPT | Dot's validated `message` JSON in `#dot-jobs` reaches the registered `receiver` | Existing browser callback for that receiver, with dot and Slack thread attribution | Implemented; not retested on 2026-12-10 |
| 2: ChatGPT to Codex | Job or Upload in `#codex-jobs` | Registered sender's browser callback | Browser result `ROUTE2_BROWSER_OK_V2` observed on 2026-12-10 |
| 3: dot to Codex | Dot Job or Upload in `#dot-jobs` or authorized `#codex-jobs` | One result in the original Slack channel and top-level job thread | Job, chaining, validation, fixture, and upload observations below |

Registered senders may specify `callback_type = "browser"` or `"slack"`. Omission defaults to `browser` and requires the existing `callback_url`; `[senders.dot]` uses `callback_type = "slack"` without a URL. The Job, Upload, ping, and dot `message` wire shapes have not changed. Slack event metadata supplies the result channel and parent thread; JSON cannot choose a callback destination.

Step 1 Claude browser callback: browser senders may set `browser_provider = "claude"`; omission defaults to `chatgpt`. Local `claude-kairos` is registered to `https://claude.ai/chat/f78f0eb1-6a62-41b9-8dc7-857ffa672965`. The existing CDP session must contain exactly one tab matching that registered URL. Claude delivery selects its visible editable composer and send button, rejects a nonempty composer or ambiguous controls, and does not change ChatGPT or dot delivery. This step does not add Claude Slack message ingress or change any wire format. Loading the change requires a worker restart.

Step 2 adds ChatGPT-to-Claude `message` ingress in existing `#codex-jobs` (`C0C4J6WMLJH`). The observed ChatGPT Slack delivery appears under event user `U0C4J6R3221` with attribution marker `<@U0C4T02QR9A>`; `[chatgpt]` config pins both IDs. Authorization requires the configured channel, actual event user, supported message subtype, and exact attribution marker. JSON `sender` alone is never authority. The wire has exactly `operation`, `message_id`, `sender`, `receiver`, `content_base64`: operation is `message`, sender is the registered ChatGPT browser sender `conduit`, and receiver must be a registered Claude browser sender (`claude-kairos` locally). The existing strict Base64 and UTF-8 checks apply. The callback URL comes only from receiver registration, and the delivered text includes ChatGPT, message ID, Slack channel, and parent thread attribution. Invalid message attempts are ignored without callback or Slack acknowledgment. This route does not run Codex or Drive operations, add Claude-origin ingress, or create an automatic reply loop. Existing dot message, Job, Upload, and PING routes remain separate. Restart is required before E2E; no live Claude message is sent by Step 2 implementation.

Route 3 requires the event's actual Slack user to be configured dot user `U0C6B7D0M51` and the JSON `sender` to be `dot`. This authorizes Job and Upload requests in configured `#dot-jobs` (`C0C8ABT93J7`) and `#codex-jobs` (`C0C4J6WMLJH`). A `bot_id` or JSON sender by itself does not authorize execution. Ordinary conversation in `#dot-jobs` is ignored; JSON and `CONDUIT-JOB`/`CONDUIT-UPLOAD` protocol attempts still receive strict validation. `channel_join` events are ignored. For authorized route 3 requests, Codex or Drive success/failure, and recoverable `INVALID_JOB` errors, are posted once in the original top-level job thread, without a separate acknowledgment. Route 2 retains browser callbacks. No new delivery state or retry was added.

### E2E record, 2026-12-10 JST

- Route 2 browser callback returned `ROUTE2_BROWSER_OK_V2`.
- Route 3 Job at Slack timestamp `1796834711.664559` returned `ROUTE3_SLACK_OK_V2` at `1796834717.655569` in its original thread.
- Invalid Base64 Job at `1796835108.908059` exercised strict validation.
- Chained Jobs at `1796835139.893539` and `1796835149.742599` returned `CHAIN_STEP_ONE` and `CHAIN_STEP_TWO`, respectively, per dot's report.
- Fixture Job was submitted at `1796835553.524369`.
- Upload Job at `1796835581.218339` returned `uploaded 1/1` at `1796835585.240729`, with a folder URL only. The individual uploaded file ID and its content were not independently checked.
- The prior implementation report recorded 49 passing unit tests. Route 1 and dot Drive input E2E were not retested or verified on this date. Autonomous background wakeup was not verified.

### Routing/config refactor (2026-12-12)

The channel registry is `[slack.channels]` (`codex`, `dot`); identities are `[slack.identities.chatgpt]`, `[slack.identities.claude]`, and `[slack.identities.dot]`. Existing identity values and sender/workspace registrations are retained. `SLACK_CHANNEL_ID` is obsolete; a retained value must match the canonical codex channel or startup fails. Remove the old root identity tables during migration.

For ChatGPT-to-Claude and Claude-to-ChatGPT messages, the authenticated Slack source establishes the provider. The five-field wire's sender and receiver are nonempty registered browser endpoints with the respective source and destination providers. The sender name is a logical return address, not an authenticated individual chat identity. Callbacks include that name and existing message ID, channel, and thread attribution. Dot retains its own Slack identity checks and ChatGPT-only browser destination. Job, Upload, and PING authority and wire remain as before; Claude messages cannot authorize Job or Upload.
### Codex Job overrides (2026-12-25)

Jobs retain the four required fields and optional actor and Drive inputs.
Only implicit or explicit Codex Jobs may independently include `model` and
`reasoning_effort`. For example, adding `{"reasoning_effort":"high"}` to
the top-level fields leaves model selection to Codex. Adding
`{"model":"future-2.1","reasoning_effort":"high"}` requests both.

Full-match ASCII strings against `[A-Za-z0-9][A-Za-z0-9._-]{0,127}` for
model and `[a-z][a-z0-9_-]{0,31}` for effort. Reject nulls, other types,
padding and invalid tokens before staging inputs. Append only supplied
argument pairs to the existing argv before stdin marker `-`, in order
`--model VALUE` then `-c model_reasoning_effort=VALUE`. The key is fixed.

No allowlist or model cache is consulted. The installed CLI handles
availability, deprecated identifiers or flags, and model/effort compatibility.
Syntax acceptance cannot guarantee effective settings or CLI success.
Preserve normal CLI error handling without fallback or injected defaults.
Workspace profiles, sender authorization, Upload and message contracts stay unchanged.

### Optional Job actor (2026-12-13)

Before the Codex overrides below, Jobs required four fields
`job_id`, `workspace`, `sender`, `instruction_base64`, optionally `actor`,
optionally `drive_inputs`, or both. `actor` accepts exactly `codex` and
`claude-code`; omission means `codex`. The existing four-field and
`drive_inputs` five-field forms remain valid. Unknown fields and actor values
fail validation. The Upload and browser message schemas are unchanged.

The common lifecycle resolves workspace and sender, stages Drive inputs,
creates the workspace-local job directory, launches the chosen executable,
logs stdout and stderr, checks exit status, removes temporary files, and
routes results by the registered sender. ChatGPT Job ingress and authorized
dot Job ingress can select either actor. Claude.ai ingress is restricted to
browser messages and cannot submit Jobs. PING is unchanged.

Codex retains `codex exec -C <workspace> -s workspace-write -o <output> -`.
Each workspace may set strict boolean `skip_git_repo_check = true` (default
false), which adds `--skip-git-repo-check` before the stdin prompt marker for
Codex only. An optional workspace `codex_profile` adds `--profile <name>`
before the Git flag or stdin marker. Only character3d selects `blender`
and it also skips the Git check. prp skips only the Git check. Slack
cannot supply a profile. See the [README](../README.md) for the six
disabled Blender tools and the prohibition on paid services.

Claude Code 2.1.280 was inspected locally: `claude --print
--permission-mode acceptEdits --permission-prompts none --output-format text`
runs from the selected workspace with instruction on stdin and final answer
from stdout. `acceptEdits` allows edits; requests requiring interactive
permission are denied by `none`. This does not provide Codex's
`workspace-write` filesystem sandbox. No bypass permission flag is used.
Authentication and CLI availability are external prerequisites; no install
or login occurs in the worker. No new configuration key is needed.

Claude Code E2E succeeded from ChatGPT after OAuth reauthentication. The first
attempt failed authentication: stdout contained the error and stderr was empty.
Abnormal subprocess callbacks now include actor, exit code, and bounded stdout
and stderr with credential masking; successful callbacks still contain only the
final answer. After restart, the authorized dot Claude Code Job
`conduit-dot-claude-code-e2e-20261213-001` exited 0 and logged
`DOT_CLAUDE_CODE_OK`. ChatGPT independently verified the Slack Job timestamp
`1797104303.516379` and reply timestamp `1797104310.965309`. The staged Drive
input Claude Code Job `conduit-claude-code-drive-e2e-20261213-001` exited 0;
the callback completed and reported 143945 bytes and SHA-256
`906537b22965f05412050783d989187fd9f33467386d7298dd792c36cc083572`,
both matching expected values. Its temporary directory
`.conduit-tmp/job-6nd8uk5f` was absent after completion. The live error
callback remains untested.
