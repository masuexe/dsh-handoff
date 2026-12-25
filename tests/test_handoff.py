import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import subprocess
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import handoff
from websockets.sync.server import unix_serve


class HandoffTests(unittest.TestCase):
    def test_terminal_report_accepts_preamble_but_not_incomplete_json(self):
        self.assertEqual(handoff.parse_report('Done.{"status":"blocked"}')["status"], "blocked")
        self.assertEqual(handoff.parse_report('Verification complete.\n{"status":"completed","tests":[]}')["status"], "completed")
        self.assertEqual(handoff.parse_report('Checked {"a":1} ok.\n{"status":"completed"}')["status"], "completed")
        self.assertEqual(handoff.parse_report('```json\n{"status":"blocked"}\n```')["status"], "blocked")
        with self.assertRaises(ValueError):
            handoff.parse_report('[{"status":"completed"}')
        with self.assertRaises(ValueError):
            handoff.parse_report('{"details":{"status":"completed"}')
        with self.assertRaises(ValueError):
            handoff.parse_report('Text\n{"status":"completed"')
        with self.assertRaises(ValueError):
            handoff.parse_report('{"status":"completed"} additional prose')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state_patch = patch.object(handoff, "STATE", self.root / "state")
        self.state_patch.start()
        self.addCleanup(self.state_patch.stop)
        self.job_id = str(uuid.uuid4())
        self.parent = str(uuid.uuid4())
        self.folder = handoff.job_dir(self.job_id)
        self.folder.mkdir(parents=True)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.folder / "plan.md").write_text("Create one greeting file.")
        handoff.write_json(self.folder / "job.json", {
            "id": self.job_id, "parent_thread": self.parent, "cwd": str(self.workspace),
            "status": "queued", "notification": "pending", "timeout_seconds": 5,
            "notify_timeout_seconds": 5, "hold_notification": False})

    def fake_dsh(self, body):
        script = self.root / "fake-dsh"
        script.write_text(f"#!{sys.executable}\n" + body)
        script.chmod(0o700)
        handoff.update(self.folder, dsh_bin=str(script))
        (self.folder / "overlay.yml").write_text("[]")

    def server(self, handler):
        sock = self.root / "rpc.sock"
        server = unix_serve(handler, path=str(sock))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        patcher = patch.object(handoff, "SOCKET", sock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_execute_files_and_structured_report(self):
        self.fake_dsh("""import sys,json
from pathlib import Path
sys.stdin.read()
Path('hello.txt').write_text('hello')
print(json.dumps({'type':'final','text':json.dumps({'status':'completed','summary':'Created hello.txt','tests':[]})}))
""")
        job = handoff.execute(self.folder)
        self.assertEqual(job["status"], "completed")
        self.assertEqual((self.workspace / "hello.txt").read_text(), "hello")
        self.assertEqual(json.loads((self.folder / "answer.txt").read_text())["status"], "completed")

    def test_zero_exit_without_report_is_failure(self):
        self.fake_dsh("import json\nprint(json.dumps({'type':'final','text':'unverified'}))\n")
        self.assertEqual(handoff.execute(self.folder)["status"], "failed")

    def test_nonzero_exit_overrides_success_claim(self):
        self.fake_dsh("import json\nprint(json.dumps({'type':'final','text':json.dumps({'status':'completed'})}))\nraise SystemExit(3)\n")
        self.assertEqual(handoff.execute(self.folder)["status"], "failed")
        self.assertEqual(json.loads((self.folder / "result.json").read_text())["status"], "failed")

    def test_worker_survives_launcher_exit(self):
        self.fake_dsh("import sys,json,time\nsys.stdin.read()\ntime.sleep(0.15)\nprint(json.dumps({'type':'final','text':json.dumps({'status':'completed'})}))\n")
        handoff.update(self.folder, hold_notification=True)
        env = os.environ.copy()
        env["DSH_HANDOFF_HOME"] = str(handoff.STATE)
        code = f"import sys; sys.path.insert(0, {str(handoff.ROOT)!r}); import handoff; handoff.launch(handoff.job_dir({self.job_id!r}))"
        subprocess.run([sys.executable, "-c", code], env=env, check=True, timeout=5)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if handoff.read_job(self.folder)["status"] == "completed":
                break
            time.sleep(0.05)
        self.assertEqual(handoff.read_job(self.folder)["status"], "completed")

    def test_timeout_stops_process(self):
        self.fake_dsh("import time\ntime.sleep(30)\n")
        handoff.update(self.folder, timeout_seconds=0.1)
        started = time.monotonic()
        self.assertEqual(handoff.execute(self.folder)["status"], "failed")
        self.assertLess(time.monotonic() - started, 5)

    def test_blocked_is_not_reported_as_completed(self):
        self.fake_dsh(f"""import sys,json
from pathlib import Path
sys.stdin.read()
print(json.dumps({{'type':'final','text':json.dumps({{'status':'blocked','unresolved':['Need a decision']}})}}))
""")
        self.assertEqual(handoff.execute(self.folder)["status"], "blocked")

    def test_notification_waits_for_idle_and_delivers_once(self):
        started_turns = []
        states = iter(["active", "idle"])
        def handler(ws):
            for raw in ws:
                message = json.loads(raw)
                method = message.get("method")
                if method == "initialized":
                    continue
                if method == "initialize":
                    result = {}
                elif method == "thread/read":
                    result = {"thread": {"id": self.parent, "status": {"type": next(states)}}}
                elif method == "turn/start":
                    started_turns.append(message["params"])
                    result = {"turn": {"id": "test-turn"}}
                else:
                    raise AssertionError(method)
                ws.send(json.dumps({"id": message["id"], "result": result}))
        self.server(handler)
        handoff.update(self.folder, status="completed")
        with patch.object(handoff.time, "sleep") as sleep:
            self.assertEqual(handoff.notify(self.folder)["notification"], "delivered")
            sleep.assert_called_once()
        handoff.notify(self.folder)
        self.assertEqual(len(started_turns), 1)
        self.assertEqual(started_turns[0]["threadId"], self.parent)
        self.assertIn(self.job_id, started_turns[0]["input"][0]["text"])

    def test_standalone_writer_receives_one_queued_callback(self):
        requests = []
        def handler(ws):
            for raw in ws:
                msg = json.loads(raw)
                method = msg["method"]
                if method == "initialized":
                    continue
                requests.append(method)
                if method == "initialize":
                    result = {}
                elif method == "thread/read":
                    result = {"thread": {"status": {"type": "notLoaded"}}}
                elif method == "thread/queue/add":
                    self.assertEqual(msg["params"]["threadId"], self.parent)
                    self.assertEqual(msg["params"]["clientUserMessageId"], self.job_id)
                    result = {"queuedSubmission": {"id": "q", "clientUserMessageId": self.job_id}}
                elif method == "thread/turns/list":
                    self.assertEqual(handoff.read_job(self.folder)["notification"], "queued")
                    result = {"data": [{"id": "t", "items": [{"type": "userMessage", "clientId": self.job_id}]}]}
                else:
                    raise AssertionError(method)
                ws.send(json.dumps({"id": msg["id"], "result": result}))
        self.server(handler)
        handoff.update(self.folder, status="failed")
        with patch.object(handoff.time, "sleep"):
            job = handoff.notify(self.folder)
        self.assertEqual(job["callback_turn"], "t")
        self.assertEqual(job["queue_id"], "q")
        self.assertEqual(job["notification"], "delivered")
        self.assertEqual(handoff.notify(self.folder), job)
        self.assertEqual(requests, ["initialize", "thread/read", "thread/queue/add", "thread/turns/list"])

    def test_unconfirmed_queue_receipt_blocks_recovery_and_retries(self):
        handoff.update(self.folder, status="completed", backend="web-host")
        with patch.object(handoff, "Codex") as mock, patch.object(handoff.time, "sleep"):
            c = mock.return_value.__enter__.return_value
            c.delivery_method.return_value = "thread/queue/add"
            c.rpc.return_value = {"queuedSubmission": {"id": "qid", "clientUserMessageId": self.job_id}}
            c.callback_turn.side_effect = TimeoutError("lost connection")
            handoff.worker(self.folder, notify_only=True)
            self.assertEqual(handoff.notify(self.folder)["notification"], "queued")
            c.rpc.assert_called_once()
            with self.assertRaisesRegex(RuntimeError, "already started"):
                handoff.recover(self.folder)

    def test_lost_queue_acknowledgement_is_not_retried(self):
        handoff.update(self.folder, status="completed")
        with patch.object(handoff, "Codex") as mock:
            c = mock.return_value.__enter__.return_value
            c.delivery_method.return_value = "thread/queue/add"
            c.rpc.side_effect = TimeoutError()
            handoff.worker(self.folder, notify_only=True)
            self.assertEqual(handoff.read_job(self.folder)["notification"], "sending")
            c.rpc.assert_called_once()

    def test_lost_acknowledgement_does_not_repeat_callback(self):
        accepted = []
        def handler(ws):
            for raw in ws:
                message = json.loads(raw)
                method = message.get("method")
                if method == "initialized":
                    continue
                if method == "turn/start":
                    accepted.append(message)
                    ws.close()
                    return
                result = {} if method == "initialize" else {"thread": {"status": {"type": "idle"}}}
                ws.send(json.dumps({"id": message["id"], "result": result}))
        self.server(handler)
        handoff.update(self.folder, status="completed")
        with self.assertRaises(Exception):
            handoff.notify(self.folder)
        self.assertEqual(handoff.read_job(self.folder)["notification"], "sending")
        with self.assertRaisesRegex(RuntimeError, "unknown outcome"):
            handoff.notify(self.folder)
        self.assertEqual(len(accepted), 1)

    def test_workspace_collision_does_not_run_dsh(self):
        import hashlib
        key = hashlib.sha256(str(self.workspace).encode()).hexdigest()
        handoff.update(self.folder, hold_notification=True)
        with handoff.lock(handoff.STATE / "workspace-locks" / (key + ".lock")):
            handoff.worker(self.folder)
        self.assertEqual(handoff.read_job(self.folder)["status"], "blocked")
        self.assertFalse((self.folder / "dsh.ndjson").exists())

    def test_recovery_does_not_repeat_execution(self):
        handoff.update(self.folder, status="running", dsh_pid=None)
        with patch.object(handoff, "launch", return_value=123) as launch:
            handoff.recover(self.folder)
        self.assertEqual(handoff.read_job(self.folder)["status"], "interrupted")
        launch.assert_called_once_with(self.folder, notify_only=True)

    def test_worker_refuses_duplicate_execution(self):
        handoff.update(self.folder, status="completed")
        with self.assertRaisesRegex(RuntimeError, "Refuse to repeat"):
            handoff.worker(self.folder)

    def test_web_execution_keeps_the_normal_session_identity(self):
        handoff.update(self.folder, backend="web-host", host_socket="/unused/socket",
                       model="auto/deepseek-v4.1-flash", effort="low")
        receipt = {"session_id": "session-test", "created_at": "now"}
        outcome = {**receipt, "status": "completed", "finished_at": "later", "text": "{}",
                   "report": {"status": "completed", "summary": "done"}, "events_path": "/events"}
        with patch.object(handoff, "host_rpc", side_effect=[receipt, outcome]) as rpc:
            job = handoff.execute(self.folder)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["dsh_session_id"], "session-test")
        self.assertEqual(rpc.call_args_list[0].args[0]["command"], "submit")
        self.assertEqual(rpc.call_args_list[1].args[0]["command"], "wait")

    def test_web_execution_forwards_an_explicit_continuation(self):
        handoff.update(self.folder, backend="web-host", host_socket="/unused/socket",
                       model="auto/deepseek-v4.1-flash", effort="low", continue_session="session-previous")
        receipt = {"session_id": "session-previous", "session_mode": "continue", "created_at": "now"}
        outcome = {**receipt, "status": "completed", "finished_at": "later", "text": "{}", "report": {"status": "completed"}}
        with patch.object(handoff, "host_rpc", side_effect=[receipt, outcome]) as rpc:
            job = handoff.execute(self.folder)
        self.assertEqual(job["session_mode"], "continue")
        self.assertEqual(job["dsh_session_id"], "session-previous")
        self.assertEqual(rpc.call_args_list[0].args[0]["session_id"], "session-previous")

    def test_session_listing_does_not_activate_codex(self):
        args = ["dsh-handoff", "sessions", "--cwd", str(self.workspace)]
        with patch.object(sys, "argv", args), patch.object(handoff, "host_rpc", return_value=[]) as rpc, \
                patch.object(handoff, "Codex") as codex, contextlib.redirect_stdout(io.StringIO()):
            handoff.main()
        codex.assert_not_called()
        self.assertEqual(rpc.call_args.args[0]["command"], "sessions")

    def test_new_and_continue_flags_are_mutually_exclusive(self):
        args = ["dsh-handoff", "submit", "--plan", "unused", "--cwd", str(self.workspace),
                "--new-session", "--continue-session", "session-previous"]
        with patch.object(sys, "argv", args), contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as error:
            handoff.main()
        self.assertEqual(error.exception.code, 2)

    def test_web_recovery_reconnects_without_changing_the_prompt(self):
        handoff.update(self.folder, backend="web-host", host_socket="/unused/socket", status="running")
        with patch.object(handoff, "host_rpc", return_value={"status": "running"}), \
                patch.object(handoff, "launch", return_value=123) as launch:
            handoff.recover(self.folder)
        launch.assert_called_once_with(self.folder, resume_web=True)

    def test_resolve_client_auto_and_explicit(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(handoff.resolve_client("auto"), "codex")
            self.assertEqual(handoff.resolve_client("agy"), "agy")
        with patch.dict(os.environ, {"ANTIGRAVITY_AGENT": "1"}, clear=True):
            self.assertEqual(handoff.resolve_client("auto"), "agy")
            self.assertEqual(handoff.resolve_client("auto", parent_thread=self.parent), "codex")
            self.assertEqual(handoff.resolve_client("codex"), "codex")
        with patch.dict(os.environ, {"ANTIGRAVITY_AGENT": "1", "CODEX_THREAD_ID": self.parent}, clear=True):
            self.assertEqual(handoff.resolve_client("auto"), "codex")

    def test_agy_probe_skips_codex_and_checks_web_host(self):
        args = ["dsh-handoff", "probe", "--client", "agy", "--host-socket", "/tmp/test.sock"]
        buf = io.StringIO()
        with patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-123"}, clear=True), \
                patch.object(sys, "argv", args), \
                patch.object(handoff, "Codex") as codex, \
                patch.object(handoff, "host_rpc", return_value={"protocol": 1, "backend": "web-host"}) as rpc, \
                contextlib.redirect_stdout(buf):
            handoff.main()
        codex.assert_not_called()
        rpc.assert_called_once_with({"command": "probe"}, Path("/tmp/test.sock"))
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["client"], "agy")
        self.assertEqual(payload["conversation_id"], "conv-123")
        self.assertEqual(payload["dsh_web_host"]["backend"], "web-host")

    def test_agy_submit_validation_and_manual_mode(self):
        plan = self.root / "plan.md"
        plan.write_text("Implement AGY feature.")
        args = ["dsh-handoff", "submit", "--client", "agy", "--plan", str(plan),
                "--cwd", str(self.workspace), "--new-session"]
        buf = io.StringIO()
        with patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-abc"}, clear=True), \
                patch.object(sys, "argv", args), \
                patch.object(handoff, "Codex") as codex, \
                patch.object(handoff, "host_rpc", return_value={"protocol": 1}), \
                patch.object(handoff, "launch", return_value=456) as launch, \
                contextlib.redirect_stdout(buf):
            handoff.main()
        codex.assert_not_called()
        launch.assert_called_once()
        receipt = json.loads(buf.getvalue())
        self.assertEqual(receipt["client"], "agy")
        saved = handoff.read_job(handoff.job_dir(receipt["job_id"]))
        self.assertEqual(saved["parent_kind"], "agy")
        self.assertIsNone(saved["parent_thread"])
        self.assertEqual(saved["parent_conversation"], "conv-abc")
        self.assertEqual(saved["notification"], "manual")
        self.assertIn("parent AGY agent", handoff.execution_prompt(handoff.job_dir(receipt["job_id"])))

        # Reject invalid option combinations.
        for bad_args, pattern in [
            (["dsh-handoff", "submit", "--client", "codex", "--wake", "--plan", str(plan), "--cwd", str(self.workspace)], "--wake"),
            (["dsh-handoff", "submit", "--client", "agy", "--parent-thread", self.parent, "--plan", str(plan), "--cwd", str(self.workspace)], "--parent-thread"),
            (["dsh-handoff", "submit", "--client", "agy", "--wake", "--hold-notification", "--plan", str(plan), "--cwd", str(self.workspace)], "hold-notification"),
        ]:
            with patch.object(sys, "argv", bad_args), self.assertRaisesRegex(ValueError, pattern):
                handoff.main()

    def test_agy_submit_wake_runs_detached_worker_and_emits_result(self):
        plan = self.root / "wake-plan.md"
        plan.write_text("Create greeting via AGY wake.")
        fake_dsh = self.root / "fake-dsh-wake"
        fake_dsh.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "sys.stdin.read()\n"
            "assert 'ANTIGRAVITY_CSRF_TOKEN' not in os.environ\n"
            "assert 'CODEX_THREAD_ID' not in os.environ\n"
            "Path('from_agy.txt').write_text('ok')\n"
            "print(json.dumps({'type':'final','text':json.dumps({'status':'completed','summary':'AGY ok','tests':[]})}))\n"
        )
        fake_dsh.chmod(0o700)
        env = os.environ.copy()
        env.update({
            "DSH_HANDOFF_HOME": str(handoff.STATE),
            "ANTIGRAVITY_AGENT": "1",
            "ANTIGRAVITY_CONVERSATION_ID": "conv-wake",
            "ANTIGRAVITY_CSRF_TOKEN": "secret-should-not-leak",
            "CODEX_THREAD_ID": self.parent,
        })
        # Write minimal headless profile for overlay validation.
        dsh_home = self.root / "dsh-home"
        (dsh_home / "profiles/headless").mkdir(parents=True)
        (dsh_home / "profiles/headless/cordis.patch.yml").write_text(
            "- id: llm-pi-ai\n"
            "  config:\n"
            "    providers:\n"
            "      magpie:\n"
            "        models:\n"
            "          - id: auto/deepseek-v4.1-flash\n"
            "            reasoningEfforts:\n"
            "              low: low\n"
        )
        env["DSH_HOME"] = str(dsh_home)
        # Put fake_dsh on PATH as 'dsh'.
        bin_dir = self.root / "fake-bin"
        bin_dir.mkdir()
        (bin_dir / "dsh").symlink_to(fake_dsh)
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"

        proc = subprocess.run(
            [sys.executable, str(handoff.ROOT / "handoff.py"),
             "submit", "--client", "agy", "--wake", "--backend", "headless",
             "--plan", str(plan), "--cwd", str(self.workspace)],
            env=env, text=True, capture_output=True, timeout=15
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.splitlines()
        receipt = json.loads(lines[0])
        self.assertEqual(receipt["event"], "submitted")
        self.assertEqual(receipt["client"], "agy")
        self.assertIn(f"[DSH_HANDOFF_RESULT {receipt['job_id']}]", proc.stdout)
        self.assertIn("dsh-handoff submit --client agy --wake", proc.stdout)
        self.assertEqual((self.workspace / "from_agy.txt").read_text(), "ok")

    def test_agy_worker_skips_codex_notify_and_writes_fallback_report(self):
        import hashlib
        key = hashlib.sha256(str(self.workspace).encode()).hexdigest()
        handoff.update(self.folder, parent_kind="agy", parent_thread=None, notification="native")
        with patch.object(handoff, "Codex") as codex, \
                handoff.lock(handoff.STATE / "workspace-locks" / (key + ".lock")):
            handoff.worker(self.folder)
        codex.assert_not_called()
        self.assertEqual(handoff.read_job(self.folder)["status"], "blocked")
        self.assertTrue((self.folder / "result.json").exists())
        self.assertEqual(json.loads((self.folder / "result.json").read_text())["status"], "blocked")
        with self.assertRaisesRegex(RuntimeError, "AGY jobs do not use Codex callbacks"):
            handoff.notify(self.folder)

    def test_wait_job_returns_status_exit_code_and_detects_dead_worker(self):
        handoff.update(self.folder, parent_kind="agy", parent_thread=None, status="completed")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = handoff.wait_job(self.folder)
        self.assertEqual(code, 0)
        self.assertIn(f"[DSH_HANDOFF_RESULT {self.job_id}]", buf.getvalue())

        handoff.update(self.folder, status="failed", error="boom")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = handoff.wait_job(self.folder)
        self.assertEqual(code, 1)
        self.assertIn("status failed", buf.getvalue())

        handoff.update(self.folder, status="running", worker_pid=99999999)
        with patch.object(handoff, "process_alive", return_value=False), \
                self.assertRaisesRegex(RuntimeError, "no longer running"):
            handoff.wait_job(self.folder)

    def test_agy_recover_handles_terminal_web_job_and_rejects_codex_wake(self):
        # Codex job rejects --wake on recover.
        with self.assertRaisesRegex(ValueError, "AGY"):
            handoff.recover(self.folder, wake=True)

        # AGY web job with local fallback failure still queries Host to collect authoritative outcome.
        handoff.update(self.folder, parent_kind="agy", parent_thread=None,
                       backend="web-host", host_socket="/unused/socket", status="failed",
                       error="wait RPC dropped")
        handoff.write_json(self.folder / "result.json", {"status": "failed", "summary": "wait RPC dropped"})
        with patch.object(handoff, "host_rpc", return_value={"status": "completed"}) as rpc, \
                patch.object(handoff, "launch", return_value=788) as launch:
            handoff.recover(self.folder)
        rpc.assert_called_once()
        launch.assert_called_once_with(self.folder, resume_web=True)
        self.assertEqual(handoff.read_job(self.folder)["worker_pid"], 788)

        # If Host no longer knows the job, an already-persisted AGY terminal report can still be collected.
        handoff.update(self.folder, status="completed", worker_pid=None)
        with patch.object(handoff, "host_rpc", side_effect=RuntimeError("The job does not exist on this Host.")), \
                patch.object(handoff, "launch", return_value=789) as launch:
            handoff.recover(self.folder)
        launch.assert_called_once_with(self.folder, notify_only=True)

    def test_recover_refuses_to_preempt_alive_worker_and_zombie_is_not_alive(self):
        handoff.update(self.folder, status="queued", worker_pid=os.getpid())
        with self.assertRaisesRegex(RuntimeError, "worker may still be active"):
            handoff.recover(self.folder)

        # A real exited-but-unreaped child process is a zombie and must not be treated as alive.
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        try:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if not handoff.process_alive(child.pid):
                    break
                time.sleep(0.02)
            self.assertFalse(handoff.process_alive(child.pid))
        finally:
            child.wait()

    def test_status_persists_late_codex_delivery_and_hold_notification_writes_fallback(self):
        handoff.update(self.folder, status="completed", notification="queued")
        buf = io.StringIO()
        with patch.object(sys, "argv", ["dsh-handoff", "status", self.job_id]), \
                patch.object(handoff, "Codex") as mock, \
                contextlib.redirect_stdout(buf):
            mock.return_value.__enter__.return_value.callback_turn.return_value = "turn-42"
            handoff.main()
        self.assertEqual(json.loads(buf.getvalue())["notification"], "delivered")
        self.assertEqual(handoff.read_job(self.folder)["notification"], "delivered")
        self.assertEqual(handoff.read_job(self.folder)["callback_turn"], "turn-42")

        # AGY manual job with --hold-notification still writes fallback result.json on failure/collision.
        job2 = str(uuid.uuid4())
        folder2 = handoff.job_dir(job2)
        folder2.mkdir(parents=True)
        (folder2 / "plan.md").write_text("plan")
        handoff.write_json(folder2 / "job.json", {
            "id": job2, "parent_kind": "agy", "parent_thread": None, "cwd": str(self.workspace),
            "status": "queued", "notification": "manual", "timeout_seconds": 5,
            "notify_timeout_seconds": 5, "hold_notification": True})
        import hashlib
        key = hashlib.sha256(str(self.workspace).encode()).hexdigest()
        with handoff.lock(handoff.STATE / "workspace-locks" / (key + ".lock")):
            handoff.worker(folder2)
        self.assertTrue((folder2 / "result.json").exists())
        self.assertTrue((folder2 / "answer.txt").exists())


if __name__ == "__main__":
    unittest.main()
