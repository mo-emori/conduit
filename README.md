# conduit

## Job execution actor

Job JSON requires `job_id`, `workspace`, `sender`, and `instruction_base64`,
with optional `actor` and `drive_inputs`. Codex also accepts two independent
optional fields, `model` and `reasoning_effort`. `actor` is
`"codex"` or `"claude-code"`; omission selects Codex. For example:

```json
{"job_id":"example-1","workspace":"conduit","sender":"conduit","actor":"claude-code","instruction_base64":"<UTF-8 Base64>"}
```

The existing four-field Job and five-field Job with `drive_inputs` still work.
Unknown fields and actor values are rejected. `drive_inputs` retains its
nonempty array of up to eight exact `{file_id,name}` entries and is staged
before either CLI starts. Upload remains a separate exact five-field operation.
The `workspace` and `sender` registries and Slack identity checks do not depend
on actor: ChatGPT and authorized dot can select either CLI through their
existing Job routes. Claude.ai messages have no Job permission.

For example, these Jobs request a model alone and both options respectively.
The identifiers are illustrative.

```json
{"job_id":"example-2","workspace":"conduit","sender":"conduit","instruction_base64":"SGVsbG8=","model":"future-2.1"}
```

```json
{"job_id":"example-3","workspace":"conduit","sender":"conduit","instruction_base64":"SGVsbG8=","actor":"codex","model":"future-2.1","reasoning_effort":"high"}
```

Either field may be omitted, including when using Drive inputs or a workspace
profile. Claude Code rejects either field. Values must be ASCII strings
matching the entire pattern, with no padding or nulls.

| Field | Pattern | Codex arguments |
| --- | --- | --- |
| `model` | `[A-Za-z0-9][A-Za-z0-9._-]{0,127}` | `--model VALUE` |
| `reasoning_effort` | `[a-z][a-z0-9_-]{0,31}` | `-c model_reasoning_effort=VALUE` |

Conduit passes only supplied options. The installed CLI determines availability
and compatibility. Deprecated options or identifiers may warn, change behavior
or fail after upgrades. Check CLI diagnostics before relying on a combination.
Conduit adds no defaults and never retries with a fallback.

Codex runs as before with `codex exec -C <workspace> -s workspace-write -o
<temporary-output> -`. Claude Code uses the installed `claude` executable with
`--print --permission-mode acceptEdits --permission-prompts none --output-format
text`, working directory set to the selected workspace, and instruction on
stdin. Claude Code can make edits allowed by `acceptEdits`; tools needing
interactive approval are denied. This differs from Codex's `workspace-write`
sandbox and is not an equivalent filesystem sandbox. CLI authentication and
availability must be prepared independently; the worker does not install or
sign in. Both CLIs share stdout/stderr logging, exit handling, cleanup, and
the registered sender callback. Set `skip_git_repo_check = true` in a
`[workspaces.<name>]` table to allow Codex jobs in that workspace outside Git;
the strict boolean defaults to false and does not affect Claude Code.

Optional workspace key `codex_profile = "blender"` adds `--profile blender`
to Codex exec only. Names use ASCII letters, digits, underscores and hyphens
and cannot start with a hyphen. Slack jobs cannot select a profile.

The character3d workspace sets both `codex_profile = "blender"` and
`skip_git_repo_check = true`. Its worker account
needs the existing Blender server in the base config and this separate
`%USERPROFILE%\.codex\blender.config.toml` file:

```toml
[mcp_servers.blender]
default_tools_approval_mode = "approve"
disabled_tools = ["generate_3d", "generate_gaussian_world", "generate_image", "generate_video", "render_cloud", "rig_model"]
```

Blender Python runs with the Blender process's privileges, outside the
Codex workspace sandbox. Never use paid services, including indirectly
through Python. The disabled tool list cannot enforce that restriction
against arbitrary Python code.

Abnormal subprocess callbacks include actor, exit code, and bounded stdout and
stderr diagnostics. Known local Slack tokens and common credential assignments
are masked. Successful callbacks contain the CLI's final answer only.

Claude Code E2E succeeded after OAuth reauthentication. The first attempt
failed authentication with the error on stdout and empty stderr; this prompted
the shared diagnostic change. The successful attempt confirmed the ChatGPT
browser callback. The authorized dot Claude Code Job
`conduit-dot-claude-code-e2e-20261213-001` exited 0 with
`DOT_CLAUDE_CODE_OK`; ChatGPT independently verified its Slack Job at
`1797104303.516379` and reply at `1797104310.965309`. The Drive input Claude
Code Job `conduit-claude-code-drive-e2e-20261213-001` exited 0 and its callback
completed. The callback reported 143945 bytes and SHA-256
`906537b22965f05412050783d989187fd9f33467386d7298dd792c36cc083572`,
matching the expected values. Its temporary directory
`.conduit-tmp/job-6nd8uk5f` was absent after completion. A live error callback
remains untested.

## Claude.ai to ChatGPT message ingress

In `#codex-jobs`, Claude may send a standalone five-field JSON `message` with
`sender="claude-kairos"`, a registered ChatGPT `receiver` such as `conduit`, and
UTF-8 content encoded in `content_base64`. Encode and JSON-serialize in the
same sending tool call. Conduit verifies the exact Slack message by timestamp
through `conversations.replies`, requiring the configured channel and user,
Claude's Slack `app_id` and `mcp_app.id`, and the connector attribution block.
It strips only that verified footer, then delivers to the registered browser
callback. No Slack reply, Codex Job, or Upload is triggered. A JSON sender or
visible `Claude` text by itself grants no authority. If Slack omits this MCP
metadata, delivery is intentionally skipped.

For E2E: send a valid wire from Claude.ai to `#codex-jobs`, then verify one
ChatGPT callback containing the message ID, Slack thread, and decoded content.
Repeat with a human-authored copy of the same text and confirm no callback.
Check the conduit log for `CLAUDE MESSAGE` and no Job or Upload entry.

For dot replies, set `[slack.channels].dot = "C0C8ABT93J7"` and `[slack.identities.dot].user_id = "U0C6B7D0M51"`. Add the Slack app bot to `#dot-jobs` and enable message event subscription for that channel; verify Socket Mode delivery after restarting the Worker.

Dot replies in `#dot-jobs` use exactly `{"operation":"message","message_id":"...","sender":"dot","receiver":"conduit","content_base64":"<UTF-8 Base64>"}`. Dot must generate the Base64 with a tool or programmatic conversion and verify it by reverse decoding; never guess it manually. The Worker strictly decodes the field and forwards the original text to the registered ChatGPT callback. The old `content` field is rejected. ChatGPT-to-dot instructions still mention dot normally; this change does not alter outbound Slack text.

v0.3 adds an explicit Google Drive upload operation. The current wire requires a sender for both Codex Jobs and Uploads.

`workspace` selects the local execution path. `sender` independently selects the registered ChatGPT callback URL. Both names must be configured, and legacy messages without `sender` are rejected. The wire never contains a callback URL.

Route 3 uses the existing Job and Upload JSON shapes in `#dot-jobs`. Register dot with:

```toml
[senders.dot]
callback_type = "slack"
```

`callback_type` defaults to `browser` for existing senders, which retain `callback_url`. Slack results for authorized dot messages go to the original channel and parent thread. Codex and Drive success or failure, and recoverable `INVALID_JOB` errors, are posted once as the thread reply; the worker does not add a second acknowledgment. Only Slack events from the configured `[slack.identities.dot]` user with JSON `sender = "dot"` may run dot jobs in `#dot-jobs` or the configured `#codex-jobs` channel. Bot messages must carry that exact Slack user ID; `bot_id` or JSON sender alone does not authorize a request. Ordinary conversation in `#dot-jobs` is ignored; JSON and `CONDUIT-JOB`/`CONDUIT-UPLOAD` attempts retain validation errors. `channel_join` events are ignored. Activating these changes requires restarting the worker; no restart is done by this change.

Browser senders default to `browser_provider = "chatgpt"`. The local `claude-kairos` sender uses `callback_type = "browser"`, `browser_provider = "claude"`, and its registered Claude chat URL. The callback uses the existing Chrome CDP session and requires exactly one tab at that URL, an empty visible Claude composer, and an enabled send button. No new wire fields or Claude Slack message ingress are included. A worker restart is required to load sender config and code changes.

Step 2 ChatGPT-to-Claude ingress uses the existing `#codex-jobs` channel (`[slack.channels].codex = "C0C4J6WMLJH"`). `[slack.identities.chatgpt]` in `config.toml` records the observed Slack event `user_id = "U0C4J6R3221"` and ChatGPT attribution `attribution_user_id = "U0C4T02QR9A"`. Both must match. Send a standalone JSON object with exactly `{"operation":"message","message_id":"chatgpt-claude-001","sender":"conduit","receiver":"claude-kairos","content_base64":"<UTF-8 Base64>"}` followed by the normal ChatGPT Slack attribution suffix. Generate Base64 programmatically and verify its reverse decoding. The worker resolves `claude-kairos` through `config.toml` and delivers decoded text with Slack thread attribution to its registered Claude browser callback. The message route ignores malformed or unauthorized messages, sends no automatic Slack reply, and does not accept Claude-origin ingress. A worker restart is required before E2E; this change does not perform one.

Configure the existing `My Drive/chatgpt/jobs` folder ID and external OAuth files in `config.toml`:

```toml
[drive]
jobs_folder_id = "REPLACE_WITH_GOOGLE_DRIVE_JOBS_FOLDER_ID"
credentials_file = "C:/Users/mttge/AppData/Roaming/conduit/credentials.json"
token_file = "C:/Users/mttge/AppData/Roaming/conduit/token.json"
```

An upload message is a separate strict JSON object:

```json
{
  "operation": "upload",
  "job_id": "example-001",
  "workspace": "kairos",
  "sender": "conduit",
  "paths": ["main.py", "tests/test_llm.py"]
}
```

As with Codex Jobs, the sending tool must JSON-serialize and Slack-send this object in one programmatic tool execution; do not compose escaped JSON manually.

Slack から Job を受け取り、指定 workspace で Codex CLI を実行する v0.2 の最小 Worker です。

## セットアップと実行

```powershell
.venv\Scripts\python.exe -m pip install -r requirements.txt
python conduit.py
```

`config.toml` では workspace ごとにローカルパスを、sender ごとに ChatGPT Web callback 先を設定します。

```toml
[workspaces.conduit]
path = "C:\\dev\\conduit"

[workspaces.kairos]
path = "C:\\dev\\kairos"

[senders.conduit]
callback_url = "https://chatgpt.com/c/6ac26caf-b63c-83ec-83d0-9f8d926c3df7"

[senders.kairos]
callback_url = "https://chatgpt.com/c/6acaae4a-3010-83ec-8cfe-d1a773081a3c"
```

`.env` は従来どおり Slack の secret / local settings 専用です。

起動前にrepository rootの `.env` へ `SLACK_BOT_TOKEN`、`SLACK_APP_TOKEN`、
`SLACK_CHANNEL_ID` を設定してください。`.env` は秘密値を含むためGitへcommitしません。

Slack App では Socket Mode を有効にし、`app_token` に `connections:write`、Bot に
`channels:history`、`chat:write`（private channel なら `groups:history` も）を付与して、
対象 channel に Bot を参加させます。

疎通確認は `LOCAL-AGENT PING`、Job は次のJSONを1メッセージで送信します。

```json
{
  "job_id": "example-001",
  "workspace": "kairos",
  "sender": "conduit",
  "instruction_base64": "<UTF-8 instruction encoded as Base64>"
}
```

Optional Drive inputs use the same Job fields plus a nonempty `drive_inputs` array:

```json
{"job_id":"example-001","workspace":"kairos","sender":"conduit","instruction_base64":"<Base64>","drive_inputs":[{"file_id":"<Drive file ID>","name":"batch02/structured_events.json"}]}
```

The worker checks all file metadata before downloading, accepts at most 8 binary files (10 MiB each, 25 MiB total), and places them under the per-job workspace-local `.conduit-tmp/job-*/drive_inputs/` directory. Names must be safe relative slash-only paths. Codex starts only after all inputs arrive; the callback reports a preflight failure and partial files are removed. The job directory is removed after Codex completes.


`instruction_base64` はsender側の同一tool execution内で、元instructionをUTF-8、
Base64、JSONの順に機械的に変換して生成してください。Base64 payloadを手作業で
作成したり、LLMが生成したBase64文字列をコピーしたりしないでください。

Job は逐次実行され、返信は元メッセージの thread に投稿されます。

ChatGPT Web callbackには、Chromeをremote debugging port `9222`で起動し、ログイン済みの
ChromeでJobのsenderに設定したcallback先のチャットを1タブだけ開いておく必要があります。

実行ログは標準出力と `logs/conduit.log` に出力されます。ログファイルは最大10MB、
10世代保持です。

## Routing and Slack configuration migration

Slack channel IDs are canonical in `config.toml`: `[slack.channels]` has `codex = "C0C4J6WMLJH"` and `dot = "C0C8ABT93J7"`. The old `[dot]`, `[chatgpt]`, and `[claude]` identity values have moved unchanged to `[slack.identities.dot]`, `[slack.identities.chatgpt]`, and `[slack.identities.claude]`; remove the old tables. Keep `[workspaces]` and `[senders]` unchanged. Remove `SLACK_CHANNEL_ID` from `.env` and the process environment after migration. If it remains, the worker checks it against `[slack.channels].codex` and refuses a conflict. Tokens remain in `.env`.

ChatGPT and Claude `message` wires use any registered browser sender for the authenticated source provider and any registered browser receiver for the opposite provider. Dot remains a Slack sender and can deliver only to registered ChatGPT browser receivers. The five wire fields and strict Base64 UTF-8 content are unchanged. Slack event and attribution checks authenticate the source application, not the named individual chat; the logical `sender` appears in the callback envelope so recipients can address a reply. Claude does not gain Job or Upload authorization. Before an end-to-end check, restart the worker with the migrated config, send one controlled message in each direction, confirm the configured receiver tab and logged message ID, and check rejection cases in a test channel. No live resend or callback check was done here.
