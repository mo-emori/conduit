"""Minimal Slack-to-Codex worker for conduit v0.3."""

import base64
import binascii
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import tomllib
from logging.handlers import RotatingFileHandler
from pathlib import Path
from pathlib import PurePosixPath, PureWindowsPath

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

from callback import CALLBACK_JOB_ID, CALLBACK_SOURCE_SHA256, GUARD_VERSION, notify_chatgpt
from drive_store import upload_files, download_inputs


CONFIG_PATH = Path(__file__).with_name("config.toml")


def load_workspaces(path: Path = CONFIG_PATH) -> dict[str, dict[str, str | bool]]:
    if not path.is_file():
        raise ValueError(f"config.toml not found: {path}")
    with path.open("rb") as config_file:
        config = tomllib.load(config_file)
    workspaces = config.get("workspaces", {})
    if not isinstance(workspaces, dict):
        raise ValueError("config.toml: workspaces must be a table")
    for name, workspace in workspaces.items():
        if not isinstance(workspace, dict) or not workspace.get("path"):
            raise ValueError(f"config.toml: workspace '{name}' has no path")
        if set(workspace) - {"path", "skip_git_repo_check", "codex_profile"}:
            raise ValueError(f"config.toml: workspace '{name}' has invalid fields")
        profile = workspace.get("codex_profile")
        if profile is not None and (
            not isinstance(profile, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", profile)
        ):
            raise ValueError(f"config.toml: workspace '{name}' has invalid codex_profile")
        if not isinstance(workspace.get("skip_git_repo_check", False), bool):
            raise ValueError(f"config.toml: workspace '{name}' skip_git_repo_check must be a boolean")
    return workspaces


def load_senders(path: Path = CONFIG_PATH) -> dict[str, dict[str, str]]:
    with path.open("rb") as config_file:
        senders = tomllib.load(config_file).get("senders", {})
    if not isinstance(senders, dict):
        raise ValueError("config.toml: senders must be a table")
    for name, sender in senders.items():
        if not isinstance(sender, dict) or sender.get("callback_type", "browser") not in ("browser", "slack"):
            raise ValueError(f"config.toml: sender '{name}' has invalid callback_type")
        if (sender.get("callback_type", "browser") == "browser"
                and (not isinstance(sender.get("callback_url"), str) or not sender["callback_url"])):
            raise ValueError(f"config.toml: sender '{name}' has no callback_url")
        if (set(sender) - {"callback_url", "callback_type", "browser_provider"}
                or (sender.get("callback_type") == "slack" and ("callback_url" in sender or "browser_provider" in sender))
                or sender.get("browser_provider", "chatgpt") not in ("chatgpt", "claude")):
            raise ValueError(f"config.toml: sender '{name}' has invalid fields")
    return senders


def load_job_path_prepend(path: Path = CONFIG_PATH) -> list[str]:
    with path.open("rb") as config_file:
        entries = tomllib.load(config_file).get("job_path_prepend", [])
    if not isinstance(entries, list) or not all(isinstance(entry, str) for entry in entries):
        raise ValueError("config.toml: job_path_prepend must be a list of strings")
    return entries


WORKSPACES = load_workspaces()
SENDERS = load_senders()
JOB_PATH_PREPEND = load_job_path_prepend()
with CONFIG_PATH.open("rb") as _config_file:
    _identity_config = tomllib.load(_config_file)
    if any(key in _identity_config for key in ("dot", "chatgpt", "claude")):
        raise ValueError("config.toml: legacy identity tables conflict with [slack.identities]")
    SLACK = _identity_config.get("slack")
    if not isinstance(SLACK, dict) or set(SLACK) != {"channels", "identities"}:
        raise ValueError("config.toml: slack requires channels and identities tables")
    channels = SLACK["channels"]
    identities = SLACK["identities"]
    if (not isinstance(channels, dict) or set(channels) != {"codex", "dot"}
            or not all(isinstance(item, str) and item.strip() for item in channels.values())
            or channels["codex"] == channels["dot"]):
        raise ValueError("config.toml: slack.channels requires distinct nonempty codex and dot IDs")
    required = {"chatgpt": {"user_id", "attribution_user_id"},
                "claude": {"user_id", "mcp_app_id"}, "dot": {"user_id"}}
    if (not isinstance(identities, dict) or set(identities) != set(required)
            or any(not isinstance(identities[name], dict) or set(identities[name]) != fields
                   or not all(isinstance(v, str) and v.strip() for v in identities[name].values())
                   for name, fields in required.items())):
        raise ValueError("config.toml: invalid slack.identities")
    SLACK = _identity_config["slack"]
    CHANNELS = SLACK["channels"]
    DOT = {**SLACK["identities"]["dot"], "channel_id": CHANNELS["dot"]}
    CHATGPT = SLACK["identities"]["chatgpt"]
    CLAUDE = {**SLACK["identities"]["claude"], "channel_id": CHANNELS["codex"]}

PING = "LOCAL-AGENT PING"
PONG = "LOCAL-AGENT PONG — Worker ready"
JOB_FIELDS = {"job_id", "workspace", "sender", "instruction_base64"}
CODEX_JOB_TOKENS = {
    "model": r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}",
    "reasoning_effort": r"[a-z][a-z0-9_-]{0,31}",
}
JOB_OPTIONAL_FIELDS = {"actor", "drive_inputs", *CODEX_JOB_TOKENS}
JOB_ACTORS = {"codex", "claude-code"}
UPLOAD_FIELDS = {"operation", "job_id", "workspace", "sender", "paths"}
MESSAGE_FIELDS = {"operation", "message_id", "sender", "receiver", "content_base64"}
ENV_KEYS = ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN")
DOTENV_KEYS = ENV_KEYS + ("SLACK_CHANNEL_ID",)
CHATGPT_ATTRIBUTION = re.compile(
    r"\s+\*使用して送信されました\*\s+<@(U[A-Z0-9]+)>\s*\Z"
)
_job_lock = threading.Lock()
logger = logging.getLogger("conduit")
logger.addHandler(logging.NullHandler())


def setup_logging(log_path: Path | None = None) -> None:
    path = log_path or Path(__file__).with_name("logs") / "conduit.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    stream = logging.StreamHandler(sys.stdout)
    file = RotatingFileHandler(
        path, maxBytes=10 * 1024 * 1024, backupCount=10, encoding="utf-8"
    )
    stream.setFormatter(formatter)
    file.setFormatter(formatter)
    logger.handlers.clear()
    logger.addHandler(stream)
    logger.addHandler(file)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def load_dotenv(path: Path | None = None) -> None:
    env_path = path or Path(__file__).with_name(".env")
    if not env_path.is_file():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        key, separator, value = line.partition("=")
        key = key.strip()
        if separator and key in DOTENV_KEYS and key not in os.environ:
            os.environ[key] = value.strip()


def build_job_env(job_tmp: Path) -> dict[str, str]:
    env = os.environ.copy()
    conduit_scripts = os.path.normcase(
        os.path.normpath(str(Path(sys.prefix) / "Scripts"))
    )
    path_entries = []
    prepended = set()
    for entry in JOB_PATH_PREPEND:
        normalized = os.path.normcase(os.path.normpath(entry))
        if normalized not in prepended:
            path_entries.append(entry)
            prepended.add(normalized)
    path_entries.extend(
        entry for entry in env.get("PATH", "").split(os.pathsep)
        if os.path.normcase(os.path.normpath(entry)) not in prepended
        and os.path.normcase(os.path.normpath(entry)) != conduit_scripts
    )
    env["PATH"] = os.pathsep.join(path_entries)
    for key in ("VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME"):
        env.pop(key, None)
    env["TMPDIR"] = str(job_tmp)
    return env


def diagnostic_tail(value: str) -> str:
    for key in ENV_KEYS:
        secret = os.environ.get(key, "")
        if secret:
            value = value.replace(secret, "[REDACTED]")
    value = re.sub(
        r"(?i)\b(authorization\s*:\s*bearer\s+|(?:api[_-]?key|access[_-]?token|refresh[_-]?token|password|secret)\s*[:=]\s*)[^\s,;]+",
        r"\1[REDACTED]", value,
    )
    tail = "\n".join(value.splitlines()[-20:])
    return ("[truncated]\n" + tail[-4000:] if len(tail) > 4000 else tail) or "(empty)"


def error_message(job_id: object, actor: str, exit_code: int,
                  stdout: str, stderr: str) -> str:
    return (f"job_id: {job_id}\nactor: {actor}\nexit_code: {exit_code}"
            f"\nstdout:\n{diagnostic_tail(stdout)}"
            f"\nstderr:\n{diagnostic_tail(stderr)}")


def remove_chatgpt_attribution(text: str) -> str:
    return CHATGPT_ATTRIBUTION.sub("", text)


def has_trusted_chatgpt_attribution(text: str) -> bool:
    match = CHATGPT_ATTRIBUTION.search(text)
    return match is not None and match.group(1) == CHATGPT["attribution_user_id"]


def callback_result(
    target_url: str, message: str, job_id: str, workspace: str,
    browser_provider: str = "chatgpt"
) -> None:
    logger.info(
        "CALLBACK START job_id=%s workspace=%s", job_id, workspace
    )
    token = CALLBACK_JOB_ID.set(job_id)
    try:
        if browser_provider == "chatgpt":
            notify_chatgpt(target_url, message)
        else:
            notify_chatgpt(target_url, message, browser_provider)
    except Exception as exc:
        concise_error = str(exc).replace("\r", " ").replace("\n", " ").strip()
        if not concise_error:
            concise_error = re.sub(r"[^A-Za-z0-9_]", "_", type(exc).__name__)[:80] or "Exception"
        logger.error(
            "CALLBACK ERROR job_id=%s error=%s", job_id, concise_error
        )
    else:
        logger.info("CALLBACK END job_id=%s", job_id)
    finally:
        CALLBACK_JOB_ID.reset(token)


def deliver_result(sender: str, message: str, job_id: str, workspace: str,
                   slack_reply=None) -> None:
    config = SENDERS[sender]
    if config.get("callback_type", "browser") == "slack":
        if slack_reply is None:
            logger.error("SLACK RESULT ERROR job_id=%s missing authorized thread", job_id)
            return
        try:
            slack_reply(message)
        except Exception as exc:
            logger.error("SLACK RESULT ERROR job_id=%s error=%s", job_id, exc)
        return
    callback_result(config["callback_url"], message, job_id, workspace,
                    config.get("browser_provider", "chatgpt"))


def parse_json_object(text: str) -> dict:
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError("invalid JSON") from exc
    if not isinstance(value, dict):
        raise ValueError("invalid fields")
    return value


def parse_browser_message(text: str, source_provider: str, destination_provider: str) -> tuple[dict, str]:
    value = parse_json_object(text)
    if set(value) != MESSAGE_FIELDS or value.get("operation") != "message":
        raise ValueError("invalid five-field message wire")
    if not all(isinstance(value[field], str) for field in MESSAGE_FIELDS):
        raise ValueError("message fields must be strings")
    if not value["message_id"].strip() or not value["sender"].strip() or not value["receiver"].strip():
        raise ValueError("message_id, sender and receiver must be nonempty")
    for endpoint, provider in (("sender", source_provider), ("receiver", destination_provider)):
        name = value[endpoint]
        config = SENDERS.get(name)
        if not config or config.get("callback_type", "browser") != "browser":
            raise ValueError(f"{endpoint} must be a registered browser endpoint")
        if config.get("browser_provider", "chatgpt") != provider:
            raise ValueError(f"{endpoint} has wrong browser provider")
    try:
        content = base64.b64decode(value["content_base64"], validate=True).decode("utf-8", errors="strict")
    except (binascii.Error, ValueError) as exc:
        raise ValueError("invalid message content") from exc
    if not content:
        raise ValueError("empty message content")
    return value, content


def safe_message_id(value: object) -> str:
    if isinstance(value, dict) and isinstance(value.get("message_id"), str):
        candidate = value["message_id"]
        if re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", candidate):
            return candidate
    return "unavailable"


def deliver_browser_message(value: dict, content: str, source: str,
                            channel: str, thread_ts: str, workspace: str) -> None:
    result = (f"From {source} (sender: {value['sender']}, message_id: {value['message_id']}, "
              f"Slack channel: {channel}, thread: {thread_ts}):\n{content}")
    receiver = SENDERS[value["receiver"]]
    logger.info("%s MESSAGE message_id=%s sender=%s receiver=%s thread_ts=%s",
                source.upper(), value["message_id"], value["sender"], value["receiver"], thread_ts)
    callback_result(receiver["callback_url"], result, value["message_id"], workspace,
                    receiver.get("browser_provider", "chatgpt"))


def parse_dot_message(text: str) -> tuple[dict, str]:
    value = parse_json_object(text)
    if set(value) != MESSAGE_FIELDS or value.get("operation") != "message" or value.get("sender") != "dot":
        raise ValueError("invalid dot message wire")
    if not all(isinstance(value[field], str) for field in MESSAGE_FIELDS):
        raise ValueError("message fields must be strings")
    if not value["message_id"].strip() or not value["receiver"].strip():
        raise ValueError("message_id and receiver must be nonempty")
    receiver = SENDERS.get(value["receiver"])
    if not receiver or receiver.get("callback_type", "browser") != "browser" or receiver.get("browser_provider", "chatgpt") != "chatgpt":
        raise ValueError("receiver must be a registered ChatGPT browser endpoint")
    try:
        content = base64.b64decode(value["content_base64"], validate=True).decode("utf-8", errors="strict")
    except (binascii.Error, ValueError) as exc:
        raise ValueError("invalid message content") from exc
    if not content:
        raise ValueError("empty message content")
    return value, content


def handle_dot_message(message: dict) -> None:
    if (message.get("channel") != DOT["channel_id"]
            or message.get("user") != DOT["user_id"]
            or message.get("subtype") not in (None, "bot_message")):
        return
    text = message.get("text")
    if not isinstance(text, str):
        return
    if not is_protocol_attempt(text):
        return
    try:
        value = parse_json_object(text)
        if value.get("sender") != "dot":
            raise ValueError("sender does not match authenticated dot source")
        value, content = parse_dot_message(text)
    except ValueError as exc:
        if isinstance(exc.__cause__, json.JSONDecodeError):
            cause = exc.__cause__
            logger.info("DOT MESSAGE IGNORED: invalid JSON ts=%s reason=%s line=%s col=%s",
                        message.get("ts"), cause.msg, cause.lineno, cause.colno)
        else:
            logger.info("DOT MESSAGE IGNORED message_id=%s reason=%s", safe_message_id(locals().get("value")), exc)
        return
    thread_ts = message.get("thread_ts") or message.get("ts")
    deliver_browser_message(value, content, "dot", DOT["channel_id"], thread_ts, "dot-jobs")


def handle_chatgpt_message(message: dict, channel_id: str) -> None:
    if (message.get("channel") != channel_id
            or message.get("user") != CHATGPT["user_id"]
            or message.get("subtype") not in (None, "bot_message")):
        return
    text = message.get("text")
    if not isinstance(text, str) or not has_trusted_chatgpt_attribution(text):
        return
    text = remove_chatgpt_attribution(text)
    try:
        value, content = parse_browser_message(text, "chatgpt", "claude")
    except ValueError as exc:
        logger.info("CHATGPT MESSAGE IGNORED message_id=%s reason=%s", safe_message_id(locals().get("value")), exc)
        return
    thread_ts = message.get("thread_ts") or message.get("ts")
    deliver_browser_message(value, content, "ChatGPT", channel_id, thread_ts, "codex-jobs")


CLAUDE_FOOTER = " *使用して送信されました* Claude"


def handle_claude_message(message: dict, lookup) -> None:
    if (message.get("channel") != CLAUDE["channel_id"]
            or message.get("user") != CLAUDE["user_id"]
            or message.get("subtype") is not None
            or not isinstance(message.get("ts"), str)):
        return
    # Event text and JSON are untrusted until Slack history confirms the MCP app.
    try:
        history = lookup(message["channel"], message["ts"],
                         message.get("thread_ts") or message["ts"])
        original = next((item for item in history if item.get("ts") == message["ts"]), None)
    except Exception as exc:
        logger.info("CLAUDE MESSAGE IGNORED: history lookup failed: %s", type(exc).__name__)
        return
    if (not isinstance(original, dict)
            or original.get("user") != CLAUDE["user_id"]
            or original.get("app_id") != CLAUDE["mcp_app_id"]
            or not isinstance(original.get("mcp_app"), dict)
            or original["mcp_app"].get("id") != CLAUDE["mcp_app_id"]
            or original["mcp_app"].get("name") != "Claude"):
        return
    text = original.get("text")
    blocks = original.get("blocks")
    if not isinstance(text, str) or not isinstance(blocks, list):
        return
    footer = next((block for block in blocks if isinstance(block, dict)
                   and block.get("block_id") == "mcp_attribution_footer"), None)
    if (not isinstance(footer, dict) or footer.get("type") != "context"
            or footer.get("elements") != [{"type": "mrkdwn",
                                            "text": CLAUDE_FOOTER.strip(),
                                            "verbatim": False}]
            or not text.endswith(CLAUDE_FOOTER)):
        return
    try:
        value, content = parse_browser_message(text[:-len(CLAUDE_FOOTER)], "claude", "chatgpt")
    except ValueError as exc:
        logger.info("CLAUDE MESSAGE IGNORED message_id=%s ts=%s reason=%s",
                    safe_message_id(locals().get("value")), message["ts"], exc)
        return
    thread_ts = original.get("thread_ts") or original["ts"]
    deliver_browser_message(value, content, "Claude", CLAUDE["channel_id"], thread_ts, "codex-jobs")


def validate_drive_inputs(inputs: object) -> None:
    if not isinstance(inputs, list) or not 1 <= len(inputs) <= 8:
        raise ValueError("invalid drive_inputs")
    ids, names = set(), set()
    for item in inputs:
        if not isinstance(item, dict) or set(item) != {"file_id", "name"}:
            raise ValueError("invalid drive input")
        file_id, name = item["file_id"], item["name"]
        if not isinstance(file_id, str) or not file_id.strip() or not isinstance(name, str):
            raise ValueError("invalid drive input")
        parts = name.split("/")
        if (not name or "\\" in name or PureWindowsPath(name).drive
                or name.startswith("/") or any(
                    not part or part in {".", ".."} or
                    re.search(r'[<>:"\\|?*\x00-\x1f]', part) or
                    part.rstrip(" .") != part or
                    part.split(".")[0].upper() in
                    {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                     *(f"LPT{i}" for i in range(1, 10))}
                    for part in parts)):
            raise ValueError(f"invalid drive input name: {name}")
        folded = name.casefold()
        if file_id in ids or folded in names:
            raise ValueError(f"duplicate drive input: {name}")
        ids.add(file_id)
        names.add(folded)
    if any(a.startswith(b + "/") for a in names for b in names if a != b):
        raise ValueError("drive input path collision")


def parse_job_object(job: dict) -> dict:
    job = job.copy()
    if not JOB_FIELDS <= set(job) or set(job) - JOB_FIELDS - JOB_OPTIONAL_FIELDS:
        raise ValueError("invalid fields")
    if "actor" in job and (not isinstance(job["actor"], str) or job["actor"] not in JOB_ACTORS):
        raise ValueError("invalid actor")
    for field, pattern in CODEX_JOB_TOKENS.items():
        if field in job:
            value = job[field]
            if job.get("actor") == "claude-code" or not isinstance(value, str) or not re.fullmatch(pattern, value):
                raise ValueError(f"invalid {field}")
    if "drive_inputs" in job:
        validate_drive_inputs(job["drive_inputs"])
    if not all(isinstance(job[field], str) for field in JOB_FIELDS):
        raise ValueError("invalid fields")
    if not job["job_id"] or not job["workspace"] or not job["sender"]:
        raise ValueError("invalid fields")
    try:
        instruction_bytes = base64.b64decode(
            job["instruction_base64"], validate=True
        )
    except (binascii.Error, ValueError) as exc:
        raise ValueError("invalid instruction Base64") from exc
    try:
        instruction = instruction_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValueError("invalid instruction UTF-8") from exc
    if not instruction.strip():
        raise ValueError("empty instruction")
    if job["workspace"] not in WORKSPACES:
        raise ValueError("unknown workspace")
    if job["sender"] not in SENDERS:
        raise ValueError("unknown sender")
    workspace_path = WORKSPACES[job["workspace"]]["path"]
    if not Path(workspace_path).is_dir():
        raise ValueError(f"workspace does not exist: {workspace_path}")
    del job["instruction_base64"]
    job["instruction"] = instruction
    job.setdefault("actor", "codex")
    return job


def parse_job(text: str) -> dict[str, str]:
    return parse_job_object(parse_json_object(text))


def parse_upload(value: dict) -> dict:
    if set(value) != UPLOAD_FIELDS or value.get("operation") != "upload":
        raise ValueError("invalid fields")
    if not isinstance(value.get("job_id"), str) or not value["job_id"]:
        raise ValueError("invalid fields")
    if not isinstance(value.get("workspace"), str) or not value["workspace"]:
        raise ValueError("invalid fields")
    if not isinstance(value.get("sender"), str) or not value["sender"]:
        raise ValueError("invalid fields")
    if value["workspace"] not in WORKSPACES:
        raise ValueError("unknown workspace")
    if value["sender"] not in SENDERS:
        raise ValueError("unknown sender")
    paths = value.get("paths")
    if not isinstance(paths, list) or not paths or not all(
        isinstance(item, str) and item for item in paths
    ):
        raise ValueError("invalid paths")
    if len(paths) != len(set(paths)):
        raise ValueError("duplicate paths")
    if any("\\" in item for item in paths):
        raise ValueError("backslash path")
    return value.copy()


def validate_upload_paths(workspace_path: str, paths: list[str]) -> list[tuple[Path, str]]:
    root = Path(workspace_path).resolve()
    if not root.is_dir():
        raise ValueError(f"workspace does not exist: {workspace_path}")
    validated = []
    for relative in paths:
        posix_path = PurePosixPath(relative)
        if (posix_path.is_absolute() or PureWindowsPath(relative).is_absolute()
                or PureWindowsPath(relative).drive or ".." in posix_path.parts):
            raise ValueError(f"invalid path: {relative}")
        local_path = (root / Path(*posix_path.parts)).resolve()
        try:
            local_path.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"path outside workspace: {relative}") from exc
        if not local_path.exists():
            raise ValueError(f"missing path: {relative}")
        if not local_path.is_file():
            raise ValueError(f"not a file: {relative}")
        validated.append((local_path, relative))
    return validated


def load_drive_config(path: Path = CONFIG_PATH) -> dict[str, str]:
    with path.open("rb") as config_file:
        drive = tomllib.load(config_file).get("drive")
    required = ("jobs_folder_id", "credentials_file", "token_file")
    if not isinstance(drive, dict) or not all(
        isinstance(drive.get(key), str) and drive[key] for key in required
    ):
        raise ValueError("invalid Drive config")
    for key in ("credentials_file", "token_file"):
        secret_path = Path(drive[key]).resolve()
        for workspace in WORKSPACES.values():
            try:
                secret_path.relative_to(Path(workspace["path"]).resolve())
            except ValueError:
                continue
            raise ValueError(f"Drive {key} must be outside workspaces")
    return {key: drive[key] for key in required}


def run_job(job: dict) -> tuple[int, str, str]:
    actor = job.get("actor", "codex")
    executable_name = "codex" if actor == "codex" else "claude"
    executable = shutil.which(executable_name)
    if not executable:
        return 127, "", f"{executable_name} executable not found"

    output_path = ""
    job_tmp = ""
    try:
        workspace_path = Path(WORKSPACES[job["workspace"]]["path"]).resolve()
        temp_root = workspace_path / ".conduit-tmp"
        if temp_root.is_symlink() or (temp_root.exists() and not temp_root.resolve().is_relative_to(workspace_path)):
            raise OSError("unsafe temporary directory")
        temp_root.mkdir(exist_ok=True)
        job_tmp = tempfile.mkdtemp(prefix="job-", dir=temp_root)
        instruction = job["instruction"]
        if "drive_inputs" in job:
            try:
                paths = download_inputs(load_drive_config(), job["drive_inputs"],
                                        Path(job_tmp) / "drive_inputs")
            except Exception as exc:
                return 125, "", f"Drive input: {exc}"
            instruction += "\n\nDrive input files (local paths):\n" + "\n".join(
                f"{item['name']}: {path}" for item, path in zip(job["drive_inputs"], paths)
            )
        if actor == "codex":
            with tempfile.NamedTemporaryFile(delete=False, suffix=".txt") as output:
                output_path = output.name
            command = [executable, "exec", "-C", str(workspace_path), "-s",
                       "workspace-write", "-o", output_path]
            workspace = WORKSPACES[job["workspace"]]
            if "codex_profile" in workspace:
                command.extend(["--profile", workspace["codex_profile"]])
            if workspace.get("skip_git_repo_check", False):
                command.append("--skip-git-repo-check")
            if "model" in job:
                command.extend(["--model", job["model"]])
            if "reasoning_effort" in job:
                command.extend(["-c", "model_reasoning_effort=" + job["reasoning_effort"]])
            command.append("-")
        else:
            command = [executable, "--print", "--permission-mode", "acceptEdits",
                       "--permission-prompts", "none", "--output-format", "text"]
        process = subprocess.Popen(
            command,
            **({"cwd": str(workspace_path)} if actor == "claude-code" else {}),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=build_job_env(Path(job_tmp)),
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if process.stdin is None or process.stdout is None or process.stderr is None:
            raise OSError(f"failed to open {actor} process pipes")

        stderr_lines = []

        def read_stderr() -> None:
            try:
                for line in iter(process.stderr.readline, ""):
                    stderr_lines.append(line)
                    logged_line = line.rstrip("\r\n")
                    if logged_line:
                        logger.info("%s stderr: %s", "Codex" if actor == "codex" else "Claude Code", logged_line)
            finally:
                process.stderr.close()

        stderr_thread = threading.Thread(target=read_stderr, daemon=True)
        stderr_thread.start()
        process.stdin.write(instruction)
        process.stdin.close()
        stdout_lines = []
        for line in process.stdout:
            stdout_lines.append(line)
            line = line.rstrip("\r\n")
            if line:
                logger.info("%s stdout: %s", "Codex" if actor == "codex" else "Claude Code", line)
        exit_code = process.wait()
        stderr_thread.join()
        stderr = "".join(stderr_lines)
        final_message = (Path(output_path).read_text(encoding="utf-8", errors="replace")
                         if actor == "codex" and exit_code == 0
                         else "".join(stdout_lines).strip())
        return exit_code, final_message, stderr
    except OSError as exc:
        logger.error("%s execution error job_id=%s error=%s", actor, job["job_id"], exc)
        return 126, "", str(exc)
    finally:
        if output_path:
            Path(output_path).unlink(missing_ok=True)
        if job_tmp:
            shutil.rmtree(job_tmp, ignore_errors=True)


def handle_text(text: str, slack_reply=None, authorized_sender: str | None = None) -> str | None:
    stripped = text.strip()
    if stripped == PING or stripped.startswith(f"{PING} *"):
        logger.info("PING PONG")
        return PONG

    try:
        value = parse_json_object(text)
    except ValueError as exc:
        logger.error("Job parse/validation error: %s", exc)
        return f"INVALID_JOB: {exc}"

    sender = value.get("sender")
    if authorized_sender is not None and sender != authorized_sender:
        return "INVALID_JOB: unauthorized sender"
    if (isinstance(sender, str) and sender in SENDERS
            and SENDERS[sender].get("callback_type", "browser") == "slack"
            and (slack_reply is None or authorized_sender != sender)):
        return "INVALID_JOB: unauthorized sender"

    def invalid_result(result: str) -> str | None:
        if (slack_reply is not None and isinstance(sender, str)
                and sender in SENDERS and sender == authorized_sender
                and SENDERS[sender].get("callback_type", "browser") == "slack"):
            deliver_result(sender, result, str(value.get("job_id", "")),
                           str(value.get("workspace", "")), slack_reply)
            return None
        return result

    is_upload = "operation" in value
    try:
        request = parse_upload(value) if is_upload else parse_job_object(value)
        job_id = request["job_id"]
    except ValueError as exc:
        kind = "Upload" if is_upload else "Job"
        logger.error("%s parse/validation error: %s", kind, exc)
        return invalid_result(f"{'UPLOAD_ERROR' if is_upload else 'INVALID_JOB'}: {exc}")

    with _job_lock:
        if is_upload:
            current_upload_path = None

            def log_upload_file(relative_path: str) -> None:
                nonlocal current_upload_path
                current_upload_path = relative_path
                logger.info("UPLOAD FILE job_id=%s path=%s", job_id, relative_path)

            try:
                validated = validate_upload_paths(
                    WORKSPACES[request["workspace"]]["path"], request["paths"]
                )
                logger.info(
                    "UPLOAD START job_id=%s workspace=%s files=%s",
                    job_id, request["workspace"], len(validated),
                )
                drive_config = load_drive_config()
                folder_url = upload_files(
                    drive_config, job_id, validated, on_file=log_upload_file
                )
                result = f"job_id: {job_id}; uploaded {len(validated)}/{len(validated)}"
                if folder_url:
                    result += f"; folder: {folder_url}"
                logger.info(
                    "UPLOAD END job_id=%s uploaded=%s/%s",
                    job_id, len(validated), len(validated),
                )
            except Exception as exc:
                concise_error = str(exc).replace(chr(10), " ")
                result = f"UPLOAD_ERROR job_id={job_id}: {concise_error}"
                if current_upload_path is None:
                    logger.error(
                        "UPLOAD ERROR job_id=%s error=%s", job_id, concise_error
                    )
                else:
                    log_error = concise_error.removeprefix(
                        f"{current_upload_path}: "
                    )
                    logger.error(
                        "UPLOAD ERROR job_id=%s path=%s error=%s",
                        job_id, current_upload_path, log_error,
                    )
            deliver_result(request["sender"], result, job_id, request["workspace"], slack_reply)
            return None if SENDERS[request["sender"]].get("callback_type") == "slack" else result

        job = request
        logger.info("JOB START job_id=%s workspace=%s", job_id, job["workspace"])
        exit_code, final_message, stderr = run_job(job)
        logger.info("JOB END job_id=%s exit_code=%s", job_id, exit_code)
        if exit_code != 0:
            stderr_tail = "\n".join(stderr.splitlines()[-20:]) or "(no stderr)"
            logger.error(
                "%s execution error job_id=%s exit_code=%s stderr:\n%s",
                job["actor"], job_id, exit_code, stderr_tail,
            )
        if exit_code == 0 and final_message:
            result = final_message
        else:
            if exit_code == 0:
                exit_code, stderr = 1, stderr or f"{job['actor']} produced no final message"
            result = (f"job_id: {job_id}; {stderr}" if exit_code == 125
                      else error_message(job_id, job["actor"], exit_code,
                                         final_message, stderr))
        deliver_result(job["sender"], result, job_id, job["workspace"], slack_reply)
    return None if SENDERS[job["sender"]].get("callback_type") == "slack" else result


def is_protocol_attempt(text: str) -> bool:
    stripped = text.lstrip()
    return stripped.startswith(("{", "[", "CONDUIT-JOB", "CONDUIT-UPLOAD"))


def receive_message(message: dict, say, channel_id: str, claude_lookup=None) -> None:
    channel = message.get("channel")
    if channel == DOT["channel_id"]:
        if (message.get("user") != DOT["user_id"]
                or message.get("subtype") not in (None, "bot_message")):
            return
        text = message.get("text")
        if not isinstance(text, str) or not is_protocol_attempt(text):
            return
        try:
            value = parse_json_object(text)
        except ValueError:
            value = {}
        if value.get("operation") == "message":
            handle_dot_message(message)
        else:
            thread_ts = message.get("thread_ts") or message.get("ts")
            if thread_ts:
                result = handle_text(text, lambda result: say(text=result, thread_ts=thread_ts),
                                     authorized_sender="dot")
                if result is not None:
                    say(text=result, thread_ts=thread_ts)
        return
    if channel != channel_id or message.get("subtype") not in (None, "bot_message"):
        return
    text = message.get("text")
    if not isinstance(text, str):
        return
    if (channel == CLAUDE["channel_id"] and message.get("user") == CLAUDE["user_id"]
            and (text.endswith(CLAUDE_FOOTER)
                 or message.get("app_id") == CLAUDE["mcp_app_id"])):
        if claude_lookup is not None:
            handle_claude_message(message, claude_lookup)
        return
    if (message.get("user") == CHATGPT["user_id"]
            and has_trusted_chatgpt_attribution(text)):
        stripped = remove_chatgpt_attribution(text)
        try:
            value = parse_json_object(stripped)
        except ValueError:
            value = {}
        if value.get("operation") == "message":
            handle_chatgpt_message(message, channel_id)
            return
    text = remove_chatgpt_attribution(text)
    authorized_sender = None
    if message.get("user") == DOT["user_id"] and DOT["user_id"]:
        authorized_sender = "dot"
    result = handle_text(text, authorized_sender=authorized_sender,
                         slack_reply=(lambda result: say(
                             text=result, thread_ts=message.get("thread_ts") or message.get("ts")
                         )) if authorized_sender == "dot" else None)
    if result is not None:
        say(text=result, thread_ts=message.get("thread_ts") or message.get("ts"))


def main() -> None:
    setup_logging()
    logger.info("STARTUP pid=%d callback_version=%s callback_source_sha256=%s",
                os.getpid(), GUARD_VERSION, CALLBACK_SOURCE_SHA256)
    load_dotenv()
    missing = [key for key in ENV_KEYS if not os.environ.get(key)]
    if missing:
        logger.error("Missing required settings: %s", ", ".join(missing))
        raise SystemExit(f"Missing required settings: {', '.join(missing)}")

    app = App(token=os.environ["SLACK_BOT_TOKEN"])
    legacy_channel = os.environ.get("SLACK_CHANNEL_ID")
    if legacy_channel and legacy_channel != CHANNELS["codex"]:
        raise SystemExit("SLACK_CHANNEL_ID conflicts with config.toml [slack.channels].codex")
    channel_id = CHANNELS["codex"]

    @app.event("message")
    def receive(message, say):
        def lookup(channel, ts, thread_ts):
            response = app.client.conversations_replies(
                channel=channel, ts=thread_ts, oldest=ts, latest=ts,
                inclusive=True, limit=2)
            return response["messages"]
        receive_message(message, say, channel_id, lookup)

    @app.event("channel_join")
    def ignore_channel_join(event):
        logger.debug("channel_join ignored channel=%s user=%s",
                     event.get("channel"), event.get("user"))

    SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"]).start()


if __name__ == "__main__":
    main()
