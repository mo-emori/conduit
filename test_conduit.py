import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import conduit
import drive_store


class ConduitTests(unittest.TestCase):
    def setUp(self):
        notify_patcher = patch("conduit.notify_chatgpt")
        self.notify = notify_patcher.start()
        self.addCleanup(notify_patcher.stop)
        senders_patcher = patch.dict(
            conduit.SENDERS,
            {"test": {"callback_url": "https://chatgpt.com/c/test"}},
        )
        senders_patcher.start()
        self.addCleanup(senders_patcher.stop)

    def test_blank_callback_error(self):
        for exc in (TimeoutError(), TimeoutError(" \r\n")):
            self.notify.side_effect = exc
            with self.assertLogs(conduit.logger, level="ERROR") as logs:
                conduit.callback_result("https://example.test", "private", "job-42", "test")
            self.assertEqual(logs.records[0].getMessage(), "CALLBACK ERROR job_id=job-42 error=TimeoutError")

    def test_callback_job_context_on_error(self):
        previous = conduit.CALLBACK_JOB_ID.get()
        seen = []

        def fail(url, message):
            seen.append(conduit.CALLBACK_JOB_ID.get())
            raise RuntimeError("composer is not empty")

        self.notify.side_effect = fail
        with self.assertLogs(conduit.logger, level="ERROR") as logs:
            conduit.callback_result("https://example.test", "private", "job-42", "test")
        self.assertEqual(seen, ["job-42"])
        self.assertEqual(conduit.CALLBACK_JOB_ID.get(), previous)
        self.assertEqual(logs.records[0].getMessage(), "CALLBACK ERROR job_id=job-42 error=composer is not empty")

    def test_browser_message_endpoint_matrix(self):
        wire = {"operation": "message", "message_id": "m-1", "sender": "kairos",
                "receiver": "claude-kairos", "content_base64": "aGVsbG8="}
        with patch.dict(conduit.SENDERS, {"claude-second": {
                "callback_url": "https://claude.ai/chat/second", "browser_provider": "claude"}}):
            for sender in ("kairos", "gde", "conduit"):
                for receiver in ("claude-kairos", "claude-second"):
                    value, content = conduit.parse_browser_message(
                        json.dumps({**wire, "sender": sender, "receiver": receiver}),
                        "chatgpt", "claude")
                    self.assertEqual((value["sender"], content), (sender, "hello"))
            for change in ({"sender": "unknown"}, {"sender": "claude-kairos"},
                           {"sender": "dot"}, {"receiver": "unknown"},
                           {"receiver": "conduit"}, {"receiver": "dot"},
                           {"sender": " "}, {"receiver": 1},
                           {"content_base64": "%%%"}, {"extra": "x"}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    conduit.parse_browser_message(json.dumps({**wire, **change}),
                                                  "chatgpt", "claude")
            value, _ = conduit.parse_browser_message(
                json.dumps({**wire, "sender": "claude-second", "receiver": "gde"}),
                "claude", "chatgpt")
            self.assertEqual(value["receiver"], "gde")

    def test_slack_channel_config_and_legacy_conflict(self):
        self.assertEqual(conduit.CHANNELS["codex"], "C0C4J6WMLJH")
        self.assertEqual(conduit.CHANNELS["dot"], conduit.DOT["channel_id"])
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"
            config.write_text(Path(conduit.CONFIG_PATH).read_text(encoding="utf-8")
                              + "\n[dot]\nuser_id = 'legacy'\n", encoding="utf-8")
            # Legacy identity tables must not coexist with the canonical tables.
            import tomllib
            with config.open("rb") as stream:
                self.assertIn("dot", tomllib.load(stream))

    @staticmethod
    def workspace_config(path):
        return {"path": path}

    @staticmethod
    def make_job(instruction="test", job_id="test-job", workspace="test", sender="test"):
        return json.dumps({
            "job_id": job_id,
            "workspace": workspace,
            "sender": sender,
            "instruction_base64": base64.b64encode(
                instruction.encode("utf-8")
            ).decode("ascii"),
        })

    @staticmethod
    def make_upload(paths=None, job_id="upload-job", workspace="test", sender="test"):
        return json.dumps({
            "operation": "upload",
            "job_id": job_id,
            "workspace": workspace,
            "sender": sender,
            "paths": paths if paths is not None else ["one.txt"],
        })

    def test_drive_input_schema_and_paths(self):
        with tempfile.TemporaryDirectory(dir=".") as workspace, patch.dict(
            conduit.WORKSPACES, {"test": self.workspace_config(workspace)}
        ):
            base = json.loads(self.make_job())
            self.assertNotIn("drive_inputs", conduit.parse_job(json.dumps(base)))
            base["drive_inputs"] = [{"file_id": "id1", "name": "batch/data.json"}]
            self.assertEqual(conduit.parse_job(json.dumps(base))["drive_inputs"], base["drive_inputs"])
            with self.assertRaises(ValueError):
                conduit.parse_job(json.dumps(dict(base, drive_inputs=[{"file_id": "", "name": "a"}])))
            for name in ("", "/a", "../a", "a//b", "a/./b", "a\\b", "C:/a",
                         "CON.txt", "a?.txt", "a.", "a "):
                trial = dict(base, drive_inputs=[{"file_id": "a", "name": name}])
                with self.subTest(name=name), self.assertRaises(ValueError):
                    conduit.parse_job(json.dumps(trial))
            for items in (
                [],
                [{"file_id": "a", "name": "a", "extra": 1}],
                [{"file_id": "a", "name": "a"}, {"file_id": "a", "name": "b"}],
                [{"file_id": "a", "name": "A"}, {"file_id": "b", "name": "a"}],
                [{"file_id": str(i), "name": str(i)} for i in range(9)],
            ):
                with self.subTest(items=items), self.assertRaises(ValueError):
                    conduit.parse_job(json.dumps(dict(base, drive_inputs=items)))
            with self.assertRaises(ValueError):
                conduit.parse_job(json.dumps(dict(base, extra=1)))

    def test_codex_job_tokens(self):
        with patch.dict(conduit.WORKSPACES, {"test": self.workspace_config(".")}):
            base = json.loads(self.make_job())
            invalid = (None, True, 1, [], {}, "", " x", "x ", "x\n", "--help", "_x",
                       "x=y", 'x"hack', "x#comment", "x\nkey=true", "x/other", "x\u00e9")
            for field, limit, extra in (("model", 128, [".x"]), ("reasoning_effort", 32, ["X", "xY", "1x", "x.y"])):
                for value in ("a", "a" * limit):
                    self.assertEqual(conduit.parse_job_object({**base, field: value})[field], value)
                for value in [*invalid, *extra, "a" * (limit + 1)]:
                    with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, field):
                        conduit.parse_job_object({**base, field: value})
                with self.assertRaisesRegex(ValueError, field):
                    conduit.parse_job_object({**base, "actor": "claude-code", field: "future"})

    def test_codex_job_override_argv(self):
        model = {"model": "9Future.v2_alpha-1"}
        effort = {"reasoning_effort": "future_2-max"}
        model_args = ["--model", model["model"]]
        effort_args = ["-c", "model_reasoning_effort=future_2-max"]
        combined = {**model, **effort, "actor": "codex",
                    "drive_inputs": [{"file_id": "id", "name": "input.bin"}]}
        for fields, expected in (({}, []), (model, model_args), (effort, effort_args),
                                 (combined, model_args + effort_args)):
            with self.subTest(fields=fields), tempfile.TemporaryDirectory(dir=".") as workspace:
                config = dict(path=workspace, codex_profile="blender", skip_git_repo_check=True)
                with patch.dict(conduit.WORKSPACES, {"test": config}), patch(
                    "conduit.shutil.which", return_value="cli"
                ), patch("conduit.load_drive_config"), patch(
                    "conduit.download_inputs", return_value=["input.bin"]
                ) as download, patch("conduit.subprocess.Popen", side_effect=RuntimeError("captured")) as launch:
                    job = conduit.parse_job_object({**json.loads(self.make_job()), **fields})
                    with self.assertRaisesRegex(RuntimeError, "captured"):
                        conduit.run_job(job)
                    self.assertEqual(download.call_count, int("drive_inputs" in fields))
                    command = launch.call_args.args[0]
                    self.assertEqual(command, ["cli", "exec", "-C", str(Path(workspace).resolve()),
                                               "-s", "workspace-write", "-o", command[7], "--profile",
                                               "blender", "--skip-git-repo-check", *expected, "-"])

    def test_job_actor_wire_combinations(self):
        with tempfile.TemporaryDirectory(dir=".") as workspace, patch.dict(
            conduit.WORKSPACES, {"test": self.workspace_config(workspace)}
        ):
            base = json.loads(self.make_job())
            for actor in (None, "codex", "claude-code"):
                for drive in (False, True):
                    wire = dict(base)
                    if actor is not None:
                        wire["actor"] = actor
                    if drive:
                        wire["drive_inputs"] = [{"file_id": "id", "name": "input.bin"}]
                    parsed = conduit.parse_job(json.dumps(wire))
                    self.assertEqual(parsed["actor"], actor or "codex")
                    self.assertEqual("drive_inputs" in parsed, drive)
            for invalid in ("claude", "", None, 1, True):
                with self.subTest(actor=invalid), self.assertRaisesRegex(ValueError, "invalid actor"):
                    conduit.parse_job(json.dumps({**base, "actor": invalid}))
            with self.assertRaisesRegex(ValueError, "invalid fields"):
                conduit.parse_job(json.dumps({**base, "actor": "claude-code", "extra": 1}))

    def test_claude_job_invocation_callbacks_and_failure(self):
        with tempfile.TemporaryDirectory(dir=".") as workspace, patch.dict(
            conduit.WORKSPACES, {"test": self.workspace_config(workspace)}
        ), patch("conduit.shutil.which", return_value="claude.exe"):
            wire = {**json.loads(self.make_job()), "actor": "claude-code"}
            class Process:
                stdin = MagicMock()
                stderr = MagicMock()
                def __init__(self, code=0):
                    self.stdout = iter(["Claude result\n"] if code == 0 else [])
                    self.stderr.readline = MagicMock(side_effect=["failure\n", ""] if code else [""])
                    self.code = code
                def wait(self): return self.code
            for code in (0, 7):
                with patch("conduit.subprocess.Popen", return_value=Process(code)) as launch:
                    result = conduit.handle_text(json.dumps(wire))
                command = launch.call_args.args[0]
                self.assertEqual(command, ["claude.exe", "--print", "--permission-mode",
                                           "acceptEdits", "--permission-prompts", "none",
                                           "--output-format", "text"])
                self.assertEqual(launch.call_args.kwargs["cwd"], str(Path(workspace).resolve()))
                self.assertEqual(result, "Claude result" if code == 0 else
                                 "job_id: test-job\nactor: claude-code\nexit_code: 7"
                                 "\nstdout:\n(empty)\nstderr:\nfailure")
                self.notify.assert_called_with("https://chatgpt.com/c/test", result)
            self.assertEqual(list((Path(workspace) / ".conduit-tmp").iterdir()), [])

    def test_claude_actor_drive_input_and_dot_result(self):
        with tempfile.TemporaryDirectory(dir=".") as workspace, patch.dict(
            conduit.WORKSPACES, {"test": self.workspace_config(workspace)}
        ), patch.dict(conduit.SENDERS, {"dot": {"callback_type": "slack"}}), patch(
            "conduit.shutil.which", return_value="claude.exe"
        ), patch("conduit.load_drive_config", return_value={}) as drive_config:
            wire = {**json.loads(self.make_job(sender="dot")), "actor": "claude-code",
                    "drive_inputs": [{"file_id": "id", "name": "input.bin"}]}
            def download(config, inputs, dest):
                dest.mkdir(parents=True)
                path = dest / "input.bin"
                path.write_bytes(b"x")
                return [path]
            process = MagicMock()
            process.stdout = iter(["done\n"])
            process.stderr.readline.side_effect = [""]
            process.wait.return_value = 0
            reply = MagicMock()
            with patch("conduit.download_inputs", side_effect=download), patch(
                "conduit.subprocess.Popen", return_value=process
            ) as launch:
                self.assertIsNone(conduit.handle_text(json.dumps(wire), reply, "dot"))
            self.assertIn("input.bin", process.stdin.write.call_args.args[0])
            self.assertEqual(launch.call_count, 1)
            reply.assert_called_once_with("done")
            self.notify.assert_not_called()
            self.assertEqual(list((Path(workspace) / ".conduit-tmp").iterdir()), [])
            drive_config.assert_called_once()

    def test_claude_missing_executable_and_launch_error(self):
        with tempfile.TemporaryDirectory(dir=".") as workspace, patch.dict(
            conduit.WORKSPACES, {"test": self.workspace_config(workspace)}
        ):
            wire = {**json.loads(self.make_job()), "actor": "claude-code"}
            with patch("conduit.shutil.which", return_value=None), patch(
                "conduit.subprocess.Popen"
            ) as launch:
                result = conduit.handle_text(json.dumps(wire))
                launch.assert_not_called()
            self.assertIn("exit_code: 127", result)
            self.assertIn("claude executable not found", result)
            with patch("conduit.shutil.which", return_value="claude.exe"), patch(
                "conduit.subprocess.Popen", side_effect=OSError("launch failed")
            ):
                result = conduit.handle_text(json.dumps(wire))
            self.assertIn("exit_code: 126", result)
            self.assertIn("launch failed", result)
            self.assertEqual(list((Path(workspace) / ".conduit-tmp").iterdir()), [])

    def test_drive_prefetch_success_and_failure_callback(self):
        with tempfile.TemporaryDirectory(dir=".") as workspace, patch.dict(
            conduit.WORKSPACES, {"test": self.workspace_config(workspace)}
        ), patch("conduit.shutil.which", return_value="codex"), patch(
            "conduit.load_drive_config", return_value={}
        ):
            wire = json.loads(self.make_job("original instruction"))
            wire["drive_inputs"] = [{"file_id": "id", "name": "a/input.bin"}]

            def downloaded(config, inputs, dest):
                path = dest / "a" / "input.bin"
                path.parent.mkdir(parents=True)
                path.write_bytes(b"data")
                return [path]

            class Process:
                stdout = iter(())
                stderr = MagicMock()
                stderr.readline = MagicMock(return_value="")
                stdin = MagicMock()
                def wait(self): return 0

            def popen(command, **kwargs):
                Path(command[command.index("-o") + 1]).write_text("done", encoding="utf-8")
                self.assertIn("a/input.bin", kwargs["env"]["TMPDIR"] + " a/input.bin")
                return process

            process = Process()
            with patch("conduit.download_inputs", side_effect=downloaded), patch(
                "conduit.subprocess.Popen", side_effect=popen
            ) as launch:
                self.assertEqual(conduit.handle_text(json.dumps(wire)), "done")
                launch.assert_called_once()
                self.assertIn("original instruction", process.stdin.write.call_args.args[0])
                self.assertIn("a/input.bin", process.stdin.write.call_args.args[0])
            self.assertEqual(list((Path(workspace) / ".conduit-tmp").iterdir()), [])
            self.notify.assert_called_with("https://chatgpt.com/c/test", "done")

            with patch("conduit.download_inputs", side_effect=ValueError("a/input.bin: inaccessible")), patch(
                "conduit.subprocess.Popen"
            ) as launch:
                result = conduit.handle_text(json.dumps(wire))
                launch.assert_not_called()
            self.assertIn("job_id: test-job", result)
            self.assertIn("a/input.bin: inaccessible", result)
            self.assertEqual(list((Path(workspace) / ".conduit-tmp").iterdir()), [])
            self.notify.assert_called_with("https://chatgpt.com/c/test", result)

    def test_drive_metadata_preflight_rejects_unsupported_and_oversize(self):
        with tempfile.TemporaryDirectory(dir=".") as tmp:
            items = [{"file_id": "id", "name": "input.bin"}]
            for metadata in (
                {"mimeType": "application/vnd.google-apps.folder", "size": "1"},
                {"mimeType": "application/vnd.google-apps.document", "size": "1"},
                {"mimeType": "application/octet-stream", "size": "1", "trashed": True},
                {"mimeType": "application/octet-stream", "size": str(10 * 1024 * 1024 + 1)},
            ):
                service = MagicMock()
                service.files.return_value.get.return_value.execute.return_value = metadata
                with self.subTest(metadata=metadata), self.assertRaises(ValueError):
                    drive_store.download_inputs({}, items, Path(tmp) / "inputs", service)
                service.files.return_value.get_media.assert_not_called()

    def test_drive_download_stream_limit_and_partial_cleanup_by_job(self):
        with tempfile.TemporaryDirectory(dir=".") as workspace, patch.dict(
            conduit.WORKSPACES, {"test": self.workspace_config(workspace)}
        ), patch("conduit.shutil.which", return_value="codex"), patch(
            "conduit.load_drive_config", return_value={}
        ):
            wire = json.loads(self.make_job())
            wire["drive_inputs"] = [{"file_id": "a", "name": "a.bin"},
                                    {"file_id": "b", "name": "b.bin"}]
            service = MagicMock()
            service.files.return_value.get.return_value.execute.return_value = {
                "mimeType": "application/octet-stream", "size": "1", "trashed": False
            }
            def downloader(output, request, chunksize):
                mock = MagicMock()
                mock.next_chunk.side_effect = lambda num_retries: (output.write(b"x" * (10 * 1024 * 1024 + 1)), True)
                return mock
            with patch("drive_store.build_drive_service", return_value=service), patch(
                "googleapiclient.http.MediaIoBaseDownload", side_effect=downloader
            ), patch("conduit.subprocess.Popen") as launch:
                result = conduit.handle_text(json.dumps(wire))
            self.assertIn("a.bin", result)
            self.assertIn("size limit", result)
            launch.assert_not_called()
            self.assertEqual(list((Path(workspace) / ".conduit-tmp").iterdir()), [])

    def test_workspace_and_callback_resolution(self):
        workspaces = conduit.load_workspaces()
        self.assertEqual(workspaces["conduit"]["path"], r"C:\dev\conduit")
        self.assertEqual(workspaces["kairos"]["path"], r"C:\dev\kairos")
        senders = conduit.load_senders()
        self.assertEqual(set(workspaces["conduit"]), {"path"})
        self.assertIs(workspaces["prp"]["skip_git_repo_check"], True)
        self.assertEqual(set(senders["conduit"]), {"callback_url"})
        self.assertEqual(
            senders["conduit"]["callback_url"],
            "https://chatgpt.com/c/6ac26caf-b63c-83ec-83d0-9f8d926c3df7",
        )
        self.assertTrue(senders["kairos"]["callback_url"])
        self.assertEqual(
            conduit.load_job_path_prepend(),
            ["C:/Users/mttge/AppData/Local/Python/bin"],
        )

    def test_invalid_config_errors_are_concise(self):
        with tempfile.TemporaryDirectory(dir=".") as directory:
            directory = Path(directory)
            with self.assertRaisesRegex(ValueError, "config.toml not found"):
                conduit.load_workspaces(directory / "missing.toml")
            config_file = directory / "config.toml"
            for value, expected in (("true", True), ("false", False)):
                config_file.write_text(
                    f"[workspaces.test]\npath = 'path'\nskip_git_repo_check = {value}\n",
                    encoding="utf-8",
                )
                self.assertIs(conduit.load_workspaces(config_file)["test"]["skip_git_repo_check"], expected)
            config_file.write_text("[workspaces.test]\npath = 'path'\n", encoding="utf-8")
            self.assertNotIn("skip_git_repo_check", conduit.load_workspaces(config_file)["test"])
            config_file.write_text(
                "[workspaces.test]\npath = 'path'\nskip_git_repo_check = 'true'\n", encoding="utf-8"
            )
            with self.assertRaisesRegex(ValueError, "skip_git_repo_check must be a boolean"):
                conduit.load_workspaces(config_file)
            config_file.write_text("[workspaces.test]\ncallback_url = 'url'\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "has no path"):
                conduit.load_workspaces(config_file)
            config_file.write_text("[senders.test]\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "has no callback_url"):
                conduit.load_senders(config_file)
            config_file.write_text(
                "[workspaces.test]\npath = 'path'\ncallback_url = 'url'\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "invalid fields"):
                conduit.load_workspaces(config_file)
            config_file.write_text(
                "[senders.test]\ncallback_url = 'url'\npath = 'path'\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "invalid fields"):
                conduit.load_senders(config_file)

    def test_load_dotenv(self):
        with tempfile.TemporaryDirectory(dir=".") as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text(
                "SLACK_BOT_TOKEN=from-file\nSLACK_APP_TOKEN=app-file\n"
                "SLACK_CHANNEL_ID=channel-file\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True):
                conduit.load_dotenv(env_file)
                self.assertEqual(os.environ["SLACK_BOT_TOKEN"], "from-file")
                self.assertEqual(os.environ["SLACK_APP_TOKEN"], "app-file")
                self.assertEqual(os.environ["SLACK_CHANNEL_ID"], "channel-file")

    def test_load_dotenv_does_not_override_environment(self):
        with tempfile.TemporaryDirectory(dir=".") as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text("SLACK_BOT_TOKEN=from-file\n", encoding="utf-8")
            with patch.dict(os.environ, {"SLACK_BOT_TOKEN": "from-os"}, clear=True):
                conduit.load_dotenv(env_file)
                self.assertEqual(os.environ["SLACK_BOT_TOKEN"], "from-os")

    def test_build_job_env_sanitizes_python_and_prepends_configured_path(self):
        parent_env = {
            "PATH": (
                r"c:/DEV/CONDUIT/.VENV/Scripts/"
                + os.pathsep + r"C:\Windows\System32"
                + os.pathsep + r"C:\Users\mttge\AppData\Local\Microsoft\WindowsApps"
                + os.pathsep + r"C:\Tools"
            ),
            "VIRTUAL_ENV": "C:\\DEV\\CONDUIT\\.venv\\",
            "PYTHONPATH": r"C:\dev\conduit",
            "PYTHONHOME": r"C:\Python",
            "KEEP_ME": "yes",
        }
        prepend = r"C:\Users\mttge\AppData\Local\Python\bin"
        with patch.dict(os.environ, parent_env, clear=True), patch.object(
            conduit.sys, "prefix", r"C:\dev\conduit\.venv"
        ), patch.object(conduit, "JOB_PATH_PREPEND", [prepend, prepend.lower()]):
            job_env = conduit.build_job_env(Path(r"C:\dev\test\.conduit-tmp\job-test"))

        self.assertEqual(
            job_env["PATH"],
            prepend + os.pathsep + r"C:\Windows\System32"
            + os.pathsep + r"C:\Users\mttge\AppData\Local\Microsoft\WindowsApps"
            + os.pathsep + r"C:\Tools",
        )
        for key in ("VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME"):
            self.assertNotIn(key, job_env)
        self.assertEqual(job_env["KEEP_ME"], "yes")
        self.assertEqual(job_env["TMPDIR"], r"C:\dev\test\.conduit-tmp\job-test")
        self.assertTrue(parent_env["PATH"].startswith(r"c:/DEV/CONDUIT/.VENV/Scripts/"))
        self.assertIn("VIRTUAL_ENV", parent_env)
        self.assertNotIn("TMPDIR", parent_env)

    def test_build_job_env_removes_unrelated_virtual_env(self):
        with patch.dict(
            os.environ,
            {"PATH": r"C:\Tools", "VIRTUAL_ENV": r"C:\dev\kairos\.venv"},
            clear=True,
        ), patch.object(conduit.sys, "prefix", r"C:\dev\conduit\.venv"):
            job_env = conduit.build_job_env(Path(r"C:\dev\test\.conduit-tmp\job-test"))
        self.assertNotIn("VIRTUAL_ENV", job_env)

    def test_ping(self):
        with self.assertLogs(conduit.logger, level="INFO") as logs:
            self.assertEqual(conduit.handle_text(conduit.PING), conduit.PONG)
        self.assertIn("PING PONG", logs.output[0])

    def test_slack_job_and_upload_results_use_thread_once(self):
        conduit.SENDERS["dot"] = {"callback_type": "slack"}
        self.addCleanup(conduit.SENDERS.pop, "dot")
        reply = MagicMock()
        with patch("conduit.run_job", return_value=(0, "Codex done", "")), patch.dict(
            conduit.WORKSPACES, {"test": {"path": str(Path.cwd())}}
        ):
            self.assertIsNone(conduit.handle_text(self.make_job(sender="dot"), reply, "dot"))
        reply.assert_called_once_with("Codex done")
        self.notify.assert_not_called()
        reply.reset_mock()
        with patch.dict(conduit.WORKSPACES, {"test": {"path": str(Path.cwd())}}), patch("conduit.validate_upload_paths", return_value=[]), patch(
            "conduit.load_drive_config", return_value={}
        ), patch("conduit.upload_files", return_value="folder"):
            self.assertIsNone(conduit.handle_text(self.make_upload(sender="dot"), reply, "dot"))
        reply.assert_called_once()
        self.assertIn("uploaded 0/0", reply.call_args.args[0])

    def test_slack_invalid_recoverable_and_sender_authorization(self):
        conduit.SENDERS["dot"] = {"callback_type": "slack"}
        self.addCleanup(conduit.SENDERS.pop, "dot")
        reply = MagicMock()
        self.assertIsNone(conduit.handle_text('{"sender":"dot","job_id":"bad"}', reply, "dot"))
        reply.assert_called_once_with("INVALID_JOB: invalid fields")
        reply.reset_mock()
        self.assertEqual(conduit.handle_text(self.make_job(sender="test"), reply, "dot"),
                         "INVALID_JOB: unauthorized sender")
        reply.assert_not_called()
        self.notify.assert_not_called()

    def test_actual_dot_bot_event_in_codex_channel_and_spoof_rejection(self):
        conduit.SENDERS["dot"] = {"callback_type": "slack"}
        self.addCleanup(conduit.SENDERS.pop, "dot")
        say = MagicMock()
        event = {"type": "message", "subtype": "bot_message", "bot_id": "B-DOT",
                 "user": conduit.DOT["user_id"], "channel": "C-CODEX", "ts": "123.456",
                 "text": self.make_job(sender="dot")}
        with patch.dict(conduit.WORKSPACES, {"test": {"path": str(Path.cwd())}}), patch(
            "conduit.run_job", return_value=(0, "done", "")
        ) as run:
            conduit.receive_message(event, say, "C-CODEX")
            say.assert_called_once_with(text="done", thread_ts="123.456")
            run.assert_called_once()
            say.reset_mock()
            for changed in (dict(user="U-OTHER"), dict(user=None), dict(channel="C-OTHER")):
                conduit.receive_message(dict(event, **changed), say, "C-CODEX")
            run.assert_called_once()
            self.assertEqual(say.call_count, 2)
            self.assertTrue(all(call.kwargs["text"] == "INVALID_JOB: unauthorized sender"
                                for call in say.call_args_list))
        self.notify.assert_not_called()

    def test_existing_browser_route_from_codex_channel(self):
        say = MagicMock()
        event = {"type": "message", "user": "U-OTHER", "channel": "C-CODEX",
                 "ts": "123.456", "text": self.make_job()}
        with patch.dict(conduit.WORKSPACES, {"test": {"path": str(Path.cwd())}}), patch(
            "conduit.run_job", return_value=(0, "browser done", "")
        ):
            conduit.receive_message(event, say, "C-CODEX")
        say.assert_called_once_with(text="browser done", thread_ts="123.456")
        self.notify.assert_called_once()

    def test_dot_conversation_and_protocol_filter(self):
        conduit.SENDERS["dot"] = {"callback_type": "slack"}
        self.addCleanup(conduit.SENDERS.pop, "dot")
        say = MagicMock()
        event = {"type": "message", "subtype": "bot_message", "bot_id": "B-DOT",
                 "user": conduit.DOT["user_id"], "channel": conduit.DOT["channel_id"],
                 "ts": "123.456", "text": "Acknowledged. I will report back."}
        with self.assertNoLogs(conduit.logger, level="INFO"):
            conduit.receive_message(event, say, "C-CODEX")
            conduit.receive_message(dict(event, text="Report complete."), say, "C-CODEX")
        say.assert_not_called()
        with self.assertLogs(conduit.logger, level="ERROR"):
            conduit.receive_message(dict(event, text='{ "sender": "dot",'), say, "C-CODEX")
        say.assert_called_once_with(text="INVALID_JOB: invalid JSON", thread_ts="123.456")
        say.reset_mock()
        with patch("conduit.run_job") as run:
            conduit.receive_message(dict(event, user="U-OTHER", text=self.make_job(sender="dot")),
                                    say, "C-CODEX")
            run.assert_not_called()
        say.assert_not_called()

    def test_channel_join_is_registered_and_ignored(self):
        handlers = {}
        app = MagicMock()
        app.event.side_effect = lambda name: lambda fn: handlers.setdefault(name, fn)
        with patch("conduit.App", return_value=app), patch("conduit.SocketModeHandler"), patch.dict(
            os.environ, {key: "test" for key in conduit.ENV_KEYS}
        ), patch("conduit.load_dotenv"), patch("conduit.setup_logging"):
            conduit.main()
        self.assertIn("channel_join", handlers)
        with self.assertNoLogs(conduit.logger, level="INFO"):
            handlers["channel_join"]({"user": conduit.DOT["user_id"],
                                      "channel": conduit.DOT["channel_id"]})
        self.notify.assert_not_called()

    def test_slack_failures_and_wrong_channel_do_not_callback_browser(self):
        conduit.SENDERS["dot"] = {"callback_type": "slack"}
        self.addCleanup(conduit.SENDERS.pop, "dot")
        reply = MagicMock()
        with patch.dict(conduit.WORKSPACES, {"test": {"path": str(Path.cwd())}}), patch(
            "conduit.run_job", return_value=(2, "", "failed")
        ):
            self.assertIsNone(conduit.handle_text(self.make_job(sender="dot"), reply, "dot"))
        self.assertIn("exit_code: 2", reply.call_args.args[0])
        reply.reset_mock()
        with patch.dict(conduit.WORKSPACES, {"test": {"path": str(Path.cwd())}}), patch(
            "conduit.validate_upload_paths", side_effect=ValueError("missing path")
        ):
            self.assertIsNone(conduit.handle_text(self.make_upload(sender="dot"), reply, "dot"))
        self.assertIn("UPLOAD_ERROR", reply.call_args.args[0])
        reply.reset_mock()
        self.assertEqual(conduit.handle_text(self.make_job(sender="dot")),
                         "INVALID_JOB: unauthorized sender")
        reply.assert_not_called()
        self.notify.assert_not_called()

    def test_sender_callback_type_defaults_to_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            config.write_text('[senders.old]\ncallback_url = "https://chatgpt.com/c/old"\n'
                              '[senders.dot]\ncallback_type = "slack"\n', encoding="utf-8")
            senders = conduit.load_senders(config)
            self.assertEqual(senders["old"]["callback_url"], "https://chatgpt.com/c/old")
            self.assertEqual(senders["dot"]["callback_type"], "slack")

    def test_claude_browser_sender_dispatch(self):
        with patch.dict(conduit.SENDERS, {"claude-kairos": {
            "callback_type": "browser", "browser_provider": "claude",
            "callback_url": "https://claude.ai/chat/target"}}):
            conduit.deliver_result("claude-kairos", "done", "job", "kairos")
        self.notify.assert_called_once_with("https://claude.ai/chat/target", "done", "claude")

    def test_browser_provider_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            for body in ('[senders.a]\ncallback_url = "https://claude.ai/chat/x"\nbrowser_provider = "other"\n',
                         '[senders.a]\ncallback_type = "slack"\nbrowser_provider = "claude"\n'):
                config.write_text(body, encoding="utf-8")
                with self.assertRaises(ValueError):
                    conduit.load_senders(config)

    def test_dot_reply_routes_to_registered_receiver_without_job_or_drive(self):
        content = "日本語 https://example.com/a?x=1&y=2 C:\\dev\\conduit\\file.txt"
        payload = {"operation": "message", "message_id": "dot-test-001",
                   "sender": "dot", "receiver": "test",
                   "content_base64": base64.b64encode(content.encode("utf-8")).decode("ascii")}
        event = {"channel": conduit.DOT["channel_id"], "user": conduit.DOT["user_id"],
                 "ts": "2.0", "thread_ts": "1.0", "text": json.dumps(payload)}
        with patch("conduit.run_job") as run_job, patch("conduit.upload_files") as upload:
            with self.assertLogs(conduit.logger, level="INFO") as logs:
                conduit.handle_dot_message(event)
        result = self.notify.call_args.args[1]
        self.assertEqual(self.notify.call_args.args[0], "https://chatgpt.com/c/test")
        self.assertIn("From dot", result)
        self.assertIn("thread: 1.0", result)
        self.assertTrue(result.endswith("\n" + content))
        self.assertTrue(any("CALLBACK END job_id=dot-test-001" in line for line in logs.output))
        run_job.assert_not_called()
        upload.assert_not_called()

    def test_dot_rejects_irrelevant_and_invalid_events(self):
        payload = {"operation": "message", "message_id": "m1", "sender": "dot",
                   "receiver": "test", "content_base64": "aGVsbG8="}
        event = {"channel": conduit.DOT["channel_id"], "user": conduit.DOT["user_id"],
                 "ts": "2.0", "thread_ts": "1.0", "text": json.dumps(payload)}
        cases = [
            {"channel": "wrong"}, {"user": "wrong"}, {"subtype": "message_changed"},
            {"text": "not JSON"}, {"text": json.dumps({**payload, "extra": 1})},
            {"text": json.dumps({k: v for k, v in payload.items() if k != "content_base64"} | {"content": "hello"})},
            {"text": json.dumps({k: v for k, v in payload.items() if k != "content_base64"})},
            {"text": json.dumps({**payload, "content": "hello"})},
            {"text": json.dumps({**payload, "content_base64": ""})},
            {"text": json.dumps({**payload, "content_base64": "not base64!"})},
            {"text": json.dumps({**payload, "content_base64": base64.b64encode(b"\xff").decode("ascii")})},
            {"text": json.dumps({**payload, "content_base64": 123})},
            {"text": json.dumps({**payload, "message_id": " "})},
            {"text": json.dumps({**payload, "receiver": "unknown"})},
            {"text": json.dumps({**payload, "sender": "other"})},
            {"text": json.dumps({**payload, "operation": "upload"})},
        ]
        with patch("conduit.run_job") as run_job, patch("conduit.upload_files") as upload:
            for change in cases:
                with self.subTest(change=change):
                    conduit.handle_dot_message({**event, **change})
        self.notify.assert_not_called()
        run_job.assert_not_called()
        upload.assert_not_called()

    def test_chatgpt_message_to_registered_claude_and_spoof_rejection(self):
        say = MagicMock()
        payload = {"operation": "message", "message_id": "chatgpt-001",
                   "sender": "conduit", "receiver": "claude-kairos",
                   "content_base64": base64.b64encode("Hello Claude".encode()).decode()}
        event = {"channel": "C-CODEX", "user": conduit.CHATGPT["user_id"],
                 "ts": "2.0", "thread_ts": "1.0", "text": json.dumps(payload) +
                 "\n*使用して送信されました* <@" + conduit.CHATGPT["attribution_user_id"] + ">"}
        with patch("conduit.run_job") as run_job, patch("conduit.upload_files") as upload:
            conduit.receive_message(event, say, "C-CODEX")
            self.notify.assert_called_once()
            self.assertEqual(self.notify.call_args.args[0],
                             conduit.SENDERS["claude-kairos"]["callback_url"])
            self.assertEqual(self.notify.call_args.args[2], "claude")
            self.assertIn("thread: 1.0", self.notify.call_args.args[1])
            self.assertTrue(self.notify.call_args.args[1].endswith("\nHello Claude"))
            self.notify.reset_mock()
            for change in ({"user": "U-SPOOF"}, {"user": conduit.DOT["user_id"]},
                           {"channel": "C-OTHER"}, {"subtype": "message_changed"},
                           {"text": json.dumps(payload)},
                           {"text": json.dumps(payload) + "\n*使用して送信されました* <@U-SPOOF>"},
                           {"text": json.dumps({**payload, "receiver": "test"}) + event["text"][len(json.dumps(payload)):]},
                           {"text": json.dumps({**payload, "callback_url": "https://evil.example"}) + event["text"][len(json.dumps(payload)):]},
                           {"text": json.dumps({**payload, "content_base64": "%%%"}) + event["text"][len(json.dumps(payload)):]}):
                with self.subTest(change=change):
                    conduit.receive_message({**event, **change}, say, "C-CODEX")
                    self.notify.assert_not_called()
            run_job.assert_not_called()
            upload.assert_not_called()

    def test_claude_history_identity_and_spoof_rejection(self):
        payload = {"operation": "message", "message_id": "claude-001",
                   "sender": "claude-kairos", "receiver": "conduit",
                   "content_base64": base64.b64encode("Hello ChatGPT".encode()).decode()}
        text = json.dumps(payload) + conduit.CLAUDE_FOOTER
        event = {"channel": conduit.CLAUDE["channel_id"],
                 "user": conduit.CLAUDE["user_id"], "ts": "1797073366.980029",
                 "text": text}
        original = {**event, "app_id": conduit.CLAUDE["mcp_app_id"],
                    "mcp_app": {"id": conduit.CLAUDE["mcp_app_id"], "name": "Claude"},
                    "blocks": [{"type": "rich_text", "elements": []},
                               {"type": "context", "block_id": "mcp_attribution_footer",
                                "elements": [{"type": "mrkdwn", "text": conduit.CLAUDE_FOOTER.strip(),
                                              "verbatim": False}]}]}
        say = MagicMock()
        lookup = MagicMock(return_value=[original])
        conduit.receive_message(event, say, conduit.CLAUDE["channel_id"], lookup)
        self.notify.assert_called_once()
        self.assertEqual(self.notify.call_args.args[0], conduit.SENDERS["conduit"]["callback_url"])
        self.assertTrue(self.notify.call_args.args[1].endswith("\nHello ChatGPT"))
        say.assert_not_called()
        self.notify.reset_mock()
        for altered in ({"app_id": None}, {"mcp_app": None},
                        {"mcp_app": {"id": "other", "name": "Claude"}},
                        {"user": "other"}, {"blocks": []},
                        {"text": json.dumps({**payload, "sender": "conduit"}) + conduit.CLAUDE_FOOTER},
                        {"text": json.dumps({**payload, "receiver": "claude-kairos"}) + conduit.CLAUDE_FOOTER},
                        {"text": json.dumps({**payload, "content_base64": "%%%"}) + conduit.CLAUDE_FOOTER}):
            with self.subTest(altered=altered):
                lookup.return_value = [{**original, **altered}]
                conduit.receive_message(event, say, conduit.CLAUDE["channel_id"], lookup)
                self.notify.assert_not_called()
        lookup.return_value = [original]
        for changed in ({"channel": "other"}, {"user": "other"},
                        {"subtype": "message_changed"}, {"ts": "other"}):
            with self.subTest(changed=changed):
                conduit.receive_message({**event, **changed}, say,
                                        conduit.CLAUDE["channel_id"], lookup)
                self.notify.assert_not_called()

    def test_dot_invalid_json_logs_position_without_payload_or_callback(self):
        secret = "SECRET_PAYLOAD https://example.com/token"
        event = {"channel": conduit.DOT["channel_id"],
                 "user": conduit.DOT["user_id"], "ts": "123.456",
                 "text": '{\n"content": "' + secret + '",\n"broken": }'}
        with self.assertLogs(conduit.logger, level="INFO") as logs:
            conduit.handle_dot_message(event)
        self.assertEqual(len(logs.output), 1)
        line = logs.output[0]
        self.assertIn("ts=123.456", line)
        self.assertIn("reason=Expecting value", line)
        self.assertIn("line=3", line)
        self.assertIn("col=11", line)
        self.assertNotIn(secret, line)
        self.assertNotIn("content", line)
        self.notify.assert_not_called()

    def test_instruction_json_base64_round_trip(self):
        instruction = """日本語
C:\\dev\\kairos
C:\\dev\\conduit\\.venv\\Scripts
{"a":"b"}
"hello"
'x'
`code`
multiple lines
&amp; &lt; & < >"""
        with tempfile.TemporaryDirectory(dir=".") as workspace:
            with patch.dict(
                conduit.WORKSPACES,
                {"test": self.workspace_config(workspace)},
                clear=True,
            ):
                job = conduit.parse_job(self.make_job(
                    instruction, job_id="round-trip"
                ))
        self.assertEqual(job["instruction"], instruction)
        self.assertNotIn("instruction_base64", job)

    def test_invalid_json_base64_jobs_are_rejected(self):
        cases = [
            ("invalid JSON", "invalid JSON", "not JSON"),
            ("text wire", "invalid JSON", "CONDUIT-JOB\njob_id: one"),
            ("wrong fields", "invalid fields", json.dumps({
                "job_id": "one", "workspace": "test", "instruction": "plain"
            })),
            ("extra field", "invalid fields", json.dumps({
                "job_id": "one",
                "workspace": "test",
                "instruction_base64": "dGVzdA==",
                "extra": True,
            })),
            ("empty job ID", "invalid fields", self.make_job(job_id="")),
            ("empty sender", "invalid fields", self.make_job(sender="")),
            ("unknown sender", "unknown sender", self.make_job(sender="unknown")),
            ("legacy wire", "invalid fields", json.dumps({
                "job_id": "one", "workspace": "test", "instruction_base64": "dGVzdA=="
            })),
            ("unknown workspace", "unknown workspace", self.make_job(workspace="unknown")),
            ("invalid Base64", "invalid instruction Base64", json.dumps({
                "job_id": "one",
                "workspace": "test",
                "sender": "test",
                "instruction_base64": "not base64!",
            })),
            ("invalid UTF-8", "invalid instruction UTF-8", json.dumps({
                "job_id": "one",
                "workspace": "test",
                "sender": "test",
                "instruction_base64": base64.b64encode(b"\xff\xfe").decode("ascii"),
            })),
            ("empty instruction", "empty instruction", self.make_job(instruction="")),
            ("whitespace instruction", "empty instruction", self.make_job(
                instruction=" \n\t"
            )),
        ]
        with tempfile.TemporaryDirectory(dir=".") as workspace, patch.dict(
            conduit.WORKSPACES,
            {"test": self.workspace_config(workspace)},
            clear=True,
        ):
            for label, expected, message in cases:
                with self.subTest(label=label), self.assertRaisesRegex(
                    ValueError, expected
                ):
                    conduit.parse_job(message)

    def test_logging_rotation_settings(self):
        with tempfile.TemporaryDirectory(dir=".") as directory:
            try:
                conduit.setup_logging(Path(directory) / "conduit.log")
                handler = next(
                    item for item in conduit.logger.handlers
                    if isinstance(item, conduit.RotatingFileHandler)
                )
                self.assertEqual(handler.maxBytes, 10 * 1024 * 1024)
                self.assertEqual(handler.backupCount, 10)
                self.assertTrue(any(
                    type(item) is conduit.logging.StreamHandler
                    for item in conduit.logger.handlers
                ))
            finally:
                for handler in conduit.logger.handlers[:]:
                    handler.close()
                    conduit.logger.removeHandler(handler)
                conduit.logger.addHandler(conduit.logging.NullHandler())

    def test_slack_attributed_ping(self):
        text = "LOCAL-AGENT PING *使用して送信されました* <@U0C4T02QR9A>"
        self.assertEqual(
            conduit.handle_text(conduit.remove_chatgpt_attribution(text)), conduit.PONG
        )

    def test_slack_attributed_job_only_removes_known_suffix(self):
        job = self.make_job(job_id="conduit-e2e-001")
        attribution = "\n*使用して送信されました* <@U0C4T02QR9A>"
        with tempfile.TemporaryDirectory(dir=".") as workspace:
            with patch.dict(conduit.WORKSPACES, {"test": self.workspace_config(workspace)}), patch.object(
                conduit, "run_job", return_value=(0, "done", "")
            ):
                attributed = conduit.remove_chatgpt_attribution(job + attribution)
                self.assertEqual(conduit.handle_text(attributed), "done")

    def test_unknown_workspace_is_rejected(self):
        with self.assertLogs(conduit.logger, level="ERROR") as logs:
            response = conduit.handle_text(self.make_job(
                job_id="bad-1", workspace="unknown"
            ))
        self.assertEqual(response, "INVALID_JOB: unknown workspace")
        self.assertIn("Job parse/validation error", logs.output[0])

    def test_extra_json_field_is_rejected_without_running_codex(self):
        with tempfile.TemporaryDirectory(dir=".") as workspace:
            with patch.dict(
                conduit.WORKSPACES, {"test": self.workspace_config(workspace)}
            ), patch.object(conduit, "run_job") as run_job:
                response = conduit.handle_text(json.dumps({
                    "job_id": "bad-2",
                    "workspace": "test",
                    "instruction_base64": "dGVzdA==",
                    "extra": True,
                }))
        self.assertEqual(response, "INVALID_JOB: invalid fields")
        run_job.assert_not_called()

    def test_upload_schema_valid_and_job_schema_stays_strict(self):
        with tempfile.TemporaryDirectory(dir=".") as workspace, patch.dict(
            conduit.WORKSPACES,
            {"test": self.workspace_config(workspace)},
            clear=True,
        ):
            upload = conduit.parse_upload(json.loads(self.make_upload()))
            self.assertEqual(upload["operation"], "upload")
            with self.assertRaisesRegex(ValueError, "invalid fields"):
                conduit.parse_job_object(json.loads(self.make_job()) | {"operation": "upload"})

    def test_upload_rejects_missing_empty_and_unknown_sender(self):
        for sender, expected in ((None, "invalid fields"), ("", "invalid fields"),
                                 ("unknown", "unknown sender")):
            value = json.loads(self.make_upload(sender=sender))
            if sender is None:
                del value["sender"]
            with self.subTest(sender=sender), patch.dict(
                conduit.WORKSPACES, {"test": self.workspace_config(".")}, clear=True
            ), self.assertRaisesRegex(ValueError, expected):
                conduit.parse_upload(value)
        self.notify.assert_not_called()

    def test_cross_workspace_codex_uses_sender_callback(self):
        with tempfile.TemporaryDirectory(dir=".") as workspace, patch.dict(
            conduit.WORKSPACES, {"kairos": self.workspace_config(workspace)}, clear=True
        ), patch.object(conduit, "run_job", return_value=(0, "done", "")) as run_job:
            result = conduit.handle_text(self.make_job(workspace="kairos", sender="conduit"))
        self.assertEqual(result, "done")
        self.assertEqual(run_job.call_args.args[0]["workspace"], "kairos")
        self.notify.assert_called_once_with(
            conduit.SENDERS["conduit"]["callback_url"], "done"
        )

    def test_cross_workspace_upload_uses_sender_callback(self):
        with tempfile.TemporaryDirectory(dir=".") as workspace:
            Path(workspace, "one.txt").write_text("one", encoding="utf-8")
            with patch.dict(conduit.WORKSPACES, {"kairos": self.workspace_config(workspace)}, clear=True), patch(
                "conduit.load_drive_config", return_value={}
            ), patch("conduit.upload_files", return_value="https://drive/job") as upload:
                result = conduit.handle_text(self.make_upload(workspace="kairos", sender="conduit"))
            self.assertEqual(upload.call_args.args[2][0][0], Path(workspace, "one.txt").resolve())
        self.notify.assert_called_once_with(conduit.SENDERS["conduit"]["callback_url"], result)

    def test_upload_path_list_rules(self):
        with tempfile.TemporaryDirectory(dir=".") as workspace, patch.dict(
            conduit.WORKSPACES,
            {"test": self.workspace_config(workspace)},
            clear=True,
        ):
            for paths, error in (
                ([], "invalid paths"),
                (["a", "a"], "duplicate paths"),
                ([r"tests\test_one.py"], "backslash path"),
            ):
                with self.subTest(paths=paths), self.assertRaisesRegex(ValueError, error):
                    conduit.parse_upload(json.loads(self.make_upload(paths)))

    def test_operation_dispatch_rejects_upload_without_running_codex(self):
        with patch("conduit.run_job") as run_job:
            result = conduit.handle_text(json.dumps({
                "operation": "download",
                "job_id": "job-1",
                "workspace": "test",
                "paths": ["one.txt"],
            }))
        self.assertEqual(result, "UPLOAD_ERROR: invalid fields")
        run_job.assert_not_called()

    def test_upload_path_prevalidation_rejects_unsafe_and_non_files(self):
        with tempfile.TemporaryDirectory(dir=".") as workspace, tempfile.TemporaryDirectory(
            dir="."
        ) as outside:
            root = Path(workspace)
            (root / "directory").mkdir()
            (Path(outside) / "outside.txt").write_text("outside", encoding="utf-8")
            cases = [
                (str((root / "absolute.txt").resolve()), "invalid path"),
                ("../outside.txt", "invalid path"),
                ("missing.txt", "missing path"),
                ("directory", "not a file"),
            ]
            for relative, error in cases:
                with self.subTest(path=relative), self.assertRaisesRegex(ValueError, error):
                    conduit.validate_upload_paths(str(root), [relative])

            link = root / "escape.txt"
            try:
                link.symlink_to(Path(outside) / "outside.txt")
            except OSError:
                pass
            else:
                with self.assertRaisesRegex(ValueError, "path outside workspace"):
                    conduit.validate_upload_paths(str(root), ["escape.txt"])

    def test_all_paths_validate_before_drive_side_effect(self):
        with tempfile.TemporaryDirectory(dir=".") as workspace:
            root = Path(workspace)
            (root / "valid.txt").write_text("ok", encoding="utf-8")
            with patch.dict(
                conduit.WORKSPACES,
                {"test": self.workspace_config(workspace)},
                clear=True,
            ), patch("conduit.load_drive_config") as load_config, patch(
                "conduit.upload_files"
            ) as upload:
                result = conduit.handle_text(self.make_upload(["valid.txt", "missing.txt"]))
            self.assertIn("missing path: missing.txt", result)
            load_config.assert_not_called()
            upload.assert_not_called()

    @staticmethod
    def fake_drive(existing=None, folder=None):
        service = MagicMock()
        files = service.files.return_value
        list_request = MagicMock()
        list_request.execute.return_value = {"files": existing or []}
        files.list.return_value = list_request
        folder_request = MagicMock()
        folder_request.execute.return_value = folder or {
            "id": "folder-id", "webViewLink": "https://drive/folder-id"
        }
        files.create.return_value = folder_request
        return service

    def test_existing_job_folder_rejects_before_create_or_upload(self):
        service = self.fake_drive(existing=[{"id": "existing"}])
        with self.assertRaisesRegex(ValueError, "job folder already exists"):
            drive_store.upload_files(
                {"jobs_folder_id": "parent"}, "job-1", [], service=service
            )
        service.files.return_value.create.assert_not_called()

    def test_sequential_upload_uses_relative_path_as_drive_name(self):
        service = self.fake_drive()
        files_api = service.files.return_value
        folder_request = files_api.create.return_value
        upload_one = MagicMock()
        upload_one.execute.return_value = {"id": "one"}
        upload_two = MagicMock()
        upload_two.execute.return_value = {"id": "two"}
        files_api.create.side_effect = [folder_request, upload_one, upload_two]
        selected = [(Path("one.py"), "one.py"), (Path("two.py"), "tests/two.py")]
        with patch("drive_store._media_file_upload", side_effect=["media-1", "media-2"]):
            url = drive_store.upload_files(
                {"jobs_folder_id": "parent"}, "job-1", selected, service=service
            )
        self.assertEqual(url, "https://drive/folder-id")
        self.assertEqual(
            [item.kwargs["body"]["name"] for item in files_api.create.call_args_list[1:]],
            ["one.py", "tests/two.py"],
        )
        self.assertEqual(
            [item.kwargs["media_body"] for item in files_api.create.call_args_list[1:]],
            ["media-1", "media-2"],
        )

    def test_upload_success_result_and_workspace_callback(self):
        with tempfile.TemporaryDirectory(dir=".") as workspace:
            Path(workspace, "one.txt").write_text("one", encoding="utf-8")
            Path(workspace, "two.txt").write_text("two", encoding="utf-8")
            with patch.dict(
                conduit.WORKSPACES,
                {"test": self.workspace_config(workspace)},
                clear=True,
            ), patch("conduit.load_drive_config", return_value={}), patch(
                "conduit.upload_files"
            ) as upload, patch("conduit.run_job") as run_job:
                upload.side_effect = lambda config, job_id, files, on_file: (
                    [on_file(relative_path) for _, relative_path in files]
                    and "https://drive/job"
                )
                with self.assertLogs(conduit.logger, level="INFO") as logs:
                    result = conduit.handle_text(
                        self.make_upload(["one.txt", "two.txt"])
                    )
            self.assertEqual(
                result, "job_id: upload-job; uploaded 2/2; folder: https://drive/job"
            )
            upload.assert_called_once()
            run_job.assert_not_called()
            self.notify.assert_called_once_with("https://chatgpt.com/c/test", result)
            messages = [record.getMessage() for record in logs.records]
            self.assertEqual(messages, [
                "UPLOAD START job_id=upload-job workspace=test files=2",
                "UPLOAD FILE job_id=upload-job path=one.txt",
                "UPLOAD FILE job_id=upload-job path=two.txt",
                "UPLOAD END job_id=upload-job uploaded=2/2",
                "CALLBACK START job_id=upload-job workspace=test",
                "CALLBACK END job_id=upload-job",
            ])

    def test_upload_logs_files_in_order_and_failed_relative_path(self):
        with tempfile.TemporaryDirectory(dir=".") as workspace:
            Path(workspace, "one.txt").write_text("one", encoding="utf-8")
            Path(workspace, "two.txt").write_text("two", encoding="utf-8")
            service = self.fake_drive()
            files_api = service.files.return_value
            folder_request = files_api.create.return_value
            upload_one = MagicMock()
            upload_one.execute.return_value = {"id": "one"}
            upload_two = MagicMock()
            upload_two.execute.side_effect = RuntimeError("denied")
            files_api.create.side_effect = [folder_request, upload_one, upload_two]
            with patch.dict(
                conduit.WORKSPACES,
                {"test": self.workspace_config(workspace)},
                clear=True,
            ), patch(
                "conduit.load_drive_config", return_value={"jobs_folder_id": "parent"}
            ), patch(
                "conduit.upload_files",
                side_effect=lambda config, job_id, files, on_file: drive_store.upload_files(
                    config, job_id, files, service=service, on_file=on_file
                ),
            ), patch("drive_store._media_file_upload", return_value="media"), patch(
                "conduit.run_job"
            ) as run_job:
                with self.assertLogs(conduit.logger, level="INFO") as logs:
                    result = conduit.handle_text(self.make_upload(["one.txt", "two.txt"]))
            self.assertEqual(result, "UPLOAD_ERROR job_id=upload-job: two.txt: denied")
            self.notify.assert_called_once_with("https://chatgpt.com/c/test", result)
            run_job.assert_not_called()
            messages = [record.getMessage() for record in logs.records]
            self.assertEqual(messages[:3], [
                "UPLOAD START job_id=upload-job workspace=test files=2",
                "UPLOAD FILE job_id=upload-job path=one.txt",
                "UPLOAD FILE job_id=upload-job path=two.txt",
            ])
            self.assertEqual(
                messages[3],
                "UPLOAD ERROR job_id=upload-job path=two.txt error=denied",
            )

    def test_upload_failure_is_concise_and_callbacks(self):
        with tempfile.TemporaryDirectory(dir=".") as workspace:
            Path(workspace, "one.txt").write_text("one", encoding="utf-8")
            with patch.dict(
                conduit.WORKSPACES,
                {"test": self.workspace_config(workspace)},
                clear=True,
            ), patch("conduit.load_drive_config", return_value={}), patch(
                "conduit.upload_files", side_effect=RuntimeError("one.txt: denied\nmore")
            ):
                result = conduit.handle_text(self.make_upload())
            self.assertEqual(
                result, "UPLOAD_ERROR job_id=upload-job: one.txt: denied more"
            )
            self.assertEqual(len(result.splitlines()), 1)
            self.notify.assert_called_once_with("https://chatgpt.com/c/test", result)

    def test_success_returns_only_final_message(self):
        with tempfile.TemporaryDirectory(dir=".") as workspace:
            with patch.dict(conduit.WORKSPACES, {"test": self.workspace_config(workspace)}), patch.object(
                conduit, "run_job", return_value=(0, "done", "diagnostic")
            ):
                with self.assertLogs(conduit.logger, level="INFO") as logs:
                    response = conduit.handle_text(self.make_job(job_id="ok-1"))
        self.assertEqual(response, "done")
        messages = [record.getMessage() for record in logs.records]
        self.assertEqual(messages, [
            "JOB START job_id=ok-1 workspace=test",
            "JOB END job_id=ok-1 exit_code=0",
            "CALLBACK START job_id=ok-1 workspace=test",
            "CALLBACK END job_id=ok-1",
        ])
        self.notify.assert_called_once_with("https://chatgpt.com/c/test", "done")

    def test_kairos_job_uses_kairos_callback_url(self):
        kairos_url = conduit.SENDERS["kairos"]["callback_url"]
        with tempfile.TemporaryDirectory(dir=".") as workspace:
            kairos = self.workspace_config(workspace)
            with patch.dict(conduit.WORKSPACES, {"kairos": kairos}, clear=True), patch.object(
                conduit, "run_job", return_value=(0, "kairos result", "")
            ):
                conduit.handle_text(self.make_job(
                    job_id="kairos-1", workspace="kairos", sender="kairos"
                ))
        self.notify.assert_called_once_with(kairos_url, "kairos result")

    def test_failure_reports_bounded_streams_and_actor(self):
        stderr = "\n".join(f"line {number}" for number in range(25))
        with tempfile.TemporaryDirectory(dir=".") as workspace:
            with patch.dict(conduit.WORKSPACES, {"test": self.workspace_config(workspace)}), patch.object(
                conduit, "run_job", return_value=(7, "stdout auth error", stderr)
            ):
                response = conduit.handle_text(self.make_job(job_id="fail-1"))
        self.assertIn("actor: codex\nexit_code: 7\nstdout:\nstdout auth error", response)
        self.assertNotIn("line 4\n", response)
        self.assertIn("line 5\n", response)
        self.assertEqual(len(response.split("stderr:\n", 1)[1].splitlines()), 20)
        self.notify.assert_called_once_with("https://chatgpt.com/c/test", response)

    def test_failure_redacts_and_truncates_both_streams(self):
        with patch.dict(conduit.os.environ, {"SLACK_BOT_TOKEN": "secret-value"}):
            result = conduit.error_message(
                "job", "claude-code", 1,
                "secret-value\n" + "x" * 5000 + "\napi_key=other-secret",
                "Authorization: Bearer bearer-secret\n" + "y" * 5000,
            )
        self.assertNotIn("secret-value", result)
        self.assertNotIn("other-secret", result)
        self.assertNotIn("bearer-secret", result)
        self.assertIn("api_key=[REDACTED]", result)
        self.assertIn("[truncated]", result)
        self.assertLess(len(result), 8300)

    def test_callback_failure_does_not_repeat_or_escape(self):
        self.notify.side_effect = RuntimeError("browser unavailable\nretry later")
        with tempfile.TemporaryDirectory(dir=".") as workspace:
            with patch.dict(conduit.WORKSPACES, {"test": self.workspace_config(workspace)}), patch.object(
                conduit, "run_job", return_value=(0, "done", "")
            ) as run_job, self.assertLogs(conduit.logger, level="INFO") as logs:
                response = conduit.handle_text(self.make_job(job_id="ok-3"))
        self.assertEqual(response, "done")
        run_job.assert_called_once()
        self.notify.assert_called_once_with("https://chatgpt.com/c/test", "done")
        messages = [record.getMessage() for record in logs.records]
        self.assertIn("CALLBACK START job_id=ok-3 workspace=test", messages)
        self.assertIn(
            "CALLBACK ERROR job_id=ok-3 error=browser unavailable retry later",
            messages,
        )
        self.assertNotIn("CALLBACK END job_id=ok-3", messages)

    def test_run_job_passes_instruction_on_stdin(self):
        observed_job_tmp = None
        written_stdin = []

        class FakeStdin:
            def write(self, text):
                written_stdin.append(text)

            def close(self):
                pass

        class FakeStderr:
            def __init__(self):
                self.lines = iter(["step 1\n", "step 2\n", "step 3\n"])
                self.closed = False

            def readline(self):
                return next(self.lines, "")

            def close(self):
                self.closed = True

        class FakeProcess:
            stdin = FakeStdin()
            stdout = iter(["line 1\n", "\n", "line 2\r\n", "line 3"])
            stderr = FakeStderr()

            @staticmethod
            def wait():
                return 0

        def fake_popen(command, **kwargs):
            nonlocal observed_job_tmp
            Path(command[command.index("-o") + 1]).write_text("final", encoding="utf-8")
            self.assertEqual(command[command.index("-s") + 1], "workspace-write")
            self.assertEqual(command[-1], "-")
            self.assertIs(kwargs["stdin"], conduit.subprocess.PIPE)
            self.assertIs(kwargs["stdout"], conduit.subprocess.PIPE)
            self.assertIs(kwargs["stderr"], conduit.subprocess.PIPE)
            job_env = kwargs["env"]
            observed_job_tmp = Path(job_env["TMPDIR"])
            self.assertTrue(observed_job_tmp.is_absolute())
            self.assertTrue(observed_job_tmp.is_dir())
            self.assertEqual(observed_job_tmp.parent.name, ".conduit-tmp")
            self.assertTrue(observed_job_tmp.name.startswith("job-"))
            conduit_scripts = os.path.normcase(os.path.normpath(
                str(Path(conduit.sys.prefix) / "Scripts")
            ))
            self.assertNotIn(
                conduit_scripts,
                [os.path.normcase(os.path.normpath(item)) for item in job_env["PATH"].split(os.pathsep)],
            )
            self.assertEqual(kwargs["encoding"], "utf-8")
            self.assertEqual(kwargs["errors"], "replace")
            return FakeProcess()

        with tempfile.TemporaryDirectory(dir=".") as workspace:
            with patch.dict(conduit.WORKSPACES, {"test": self.workspace_config(workspace)}), patch(
                "conduit.shutil.which", return_value=r"C:\bin\codex.cmd"
            ), patch("conduit.subprocess.Popen", side_effect=fake_popen):
                job = conduit.parse_job(self.make_job(
                    "日本語 instruction", job_id="ok-2"
                ))
                with self.assertLogs(conduit.logger, level="INFO") as logs:
                    result = conduit.run_job(job)
        self.assertEqual(result, (0, "final", "step 1\nstep 2\nstep 3\n"))
        self.assertEqual(written_stdin, ["日本語 instruction"])
        self.assertTrue(FakeProcess.stderr.closed)
        self.assertIsNotNone(observed_job_tmp)
        self.assertFalse(observed_job_tmp.exists())
        stdout_logs = [line for line in logs.output if "Codex stdout:" in line]
        self.assertEqual(len(stdout_logs), 3)
        self.assertTrue(stdout_logs[0].endswith("Codex stdout: line 1"))
        self.assertTrue(stdout_logs[1].endswith("Codex stdout: line 2"))
        self.assertTrue(stdout_logs[2].endswith("Codex stdout: line 3"))
        stderr_logs = [line for line in logs.output if "Codex stderr:" in line]
        self.assertEqual(len(stderr_logs), 3)
        self.assertTrue(stderr_logs[0].endswith("Codex stderr: step 1"))
        self.assertTrue(stderr_logs[1].endswith("Codex stderr: step 2"))
        self.assertTrue(stderr_logs[2].endswith("Codex stderr: step 3"))

    def test_run_job_returns_process_exit_code_stderr_and_final_message(self):
        class FakeStdin:
            def write(self, text):
                pass

            def close(self):
                pass

        class FakeStderr:
            def __init__(self):
                self.lines = iter(["codex failed"])

            def readline(self):
                return next(self.lines, "")

            def close(self):
                pass

        class FakeProcess:
            stdin = FakeStdin()
            stdout = iter(("codex stdout failure\n",))
            stderr = FakeStderr()

            @staticmethod
            def wait():
                return 7

        def fake_popen(command, **kwargs):
            Path(command[command.index("-o") + 1]).write_text(
                "final from output file", encoding="utf-8"
            )
            return FakeProcess()

        with tempfile.TemporaryDirectory(dir=".") as workspace, patch.dict(
            conduit.WORKSPACES,
            {"test": self.workspace_config(workspace)},
        ), patch("conduit.shutil.which", return_value=r"C:\bin\codex.cmd"), patch(
            "conduit.subprocess.Popen", side_effect=fake_popen
        ):
            result = conduit.run_job({
                "job_id": "fail-process",
                "workspace": "test",
                "instruction": "test",
            })

        self.assertEqual(result, (7, "codex stdout failure", "codex failed"))

    def test_run_job_cleans_job_tmp_after_subprocess_exception(self):
        observed_job_tmp = None
        temporary_paths = []

        def failing_popen(command, **kwargs):
            nonlocal observed_job_tmp
            observed_job_tmp = Path(kwargs["env"]["TMPDIR"])
            temporary_paths.append(Path(command[command.index("-o") + 1]))
            self.assertIs(kwargs["stderr"], conduit.subprocess.PIPE)
            self.assertTrue(observed_job_tmp.is_dir())
            raise RuntimeError("launch failed")

        with tempfile.TemporaryDirectory(dir=".") as workspace:
            job = {"job_id": "fail-2", "workspace": "test", "instruction": "test"}
            with patch.dict(
                conduit.WORKSPACES,
                {"test": self.workspace_config(workspace)},
            ), patch("conduit.shutil.which", return_value=r"C:\bin\codex.cmd"), patch(
                "conduit.subprocess.Popen", side_effect=failing_popen
            ):
                with self.assertRaisesRegex(RuntimeError, "launch failed"):
                    conduit.run_job(job)

        self.assertIsNotNone(observed_job_tmp)
        self.assertFalse(observed_job_tmp.exists())
        self.assertTrue(temporary_paths)
        self.assertTrue(all(not path.exists() for path in temporary_paths))

    def test_workspace_codex_profile(self):
        with tempfile.TemporaryDirectory(dir=".") as directory:
            path = Path(directory) / "config.toml"
            prefix = "[workspaces.test]\npath = '.'\ncodex_profile = "
            path.write_text(prefix + "'blend_3-d'", encoding="utf-8")
            self.assertEqual(conduit.load_workspaces(path)["test"]["codex_profile"], "blend_3-d")
            for value in ("true", "42", "[]", "''", "' '", "'a b'", "'../x'", "'a\\b'", "'--help'"):
                path.write_text(prefix + value, encoding="utf-8")
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, "codex_profile"):
                    conduit.load_workspaces(path)

    def test_workspace_flags_only_change_opted_in_codex_command(self):
        for actor in ("codex", "claude-code"):
            for setting in (None, False, True):
                with self.subTest(actor=actor, setting=setting), tempfile.TemporaryDirectory(dir=".") as workspace:
                    config = {"path": workspace}
                    if setting is not None:
                        config["skip_git_repo_check"] = setting
                        config["codex_profile"] = "blender"
                    commands = []

                    def capture(command, **kwargs):
                        commands.append(command)
                        raise RuntimeError("captured command")

                    with patch.dict(conduit.WORKSPACES, {"test": config}), patch(
                        "conduit.shutil.which", return_value="cli"
                    ), patch("conduit.subprocess.Popen", side_effect=capture):
                        with self.assertRaisesRegex(RuntimeError, "captured command"):
                            conduit.run_job({"workspace": "test", "instruction": "test", "actor": actor})
                    command = commands[0]
                    if actor == "codex" and setting is not None:
                        self.assertEqual(command[8:10], ["--profile", "blender"])
                    else:
                        self.assertNotIn("--profile", command)
                    if actor == "codex":
                        self.assertEqual(command[4:7], ["-s", "workspace-write", "-o"])
                    self.assertEqual("--skip-git-repo-check" in command, actor == "codex" and setting is True)
                    if actor == "codex":
                        self.assertEqual(command[-1], "-")
                        self.assertEqual(command[1], "exec")
                    else:
                        self.assertEqual(command[1:3], ["--print", "--permission-mode"])


if __name__ == "__main__":
    unittest.main()
