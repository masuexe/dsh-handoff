#!/usr/bin/env python3
"""Run DSH jobs without a model supervisor and return results to Codex or AGY."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid

import yaml
from websockets.exceptions import WebSocketException
from websockets.sync.client import unix_connect

ROOT = Path(__file__).resolve().parent
STATE = Path(os.environ.get("DSH_HANDOFF_HOME", str(Path.home() / ".local/state/dsh-handoff")))
CODEX_HOME = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
SOCKET = CODEX_HOME / "app-server-control/app-server-control.sock"
HOST_SOCKET = Path(os.environ.get("DSH_HANDOFF_HOST_SOCKET", str(STATE / "host.sock")))
DSH_HOME = Path(os.environ.get("DSH_HOME", str(Path.home() / ".dsh")))
NOTIFICATION_STARTED = {"sending", "queued", "delivered"}
TERMINAL = {"completed", "blocked", "failed", "cancelled", "interrupted"}
CLIENTS = ("codex", "agy")


def parent_kind(job):
    return job.get("parent_kind", "codex")


def resolve_client(explicit="auto", parent_thread=None):
    if explicit in CLIENTS:
        return explicit
    if explicit != "auto":
        raise ValueError(f"Unsupported client: {explicit}")
    if parent_thread or os.environ.get("CODEX_THREAD_ID"):
        return "codex"
    if os.environ.get("ANTIGRAVITY_AGENT") == "1" or os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "agy"
    return "codex"


def stamp():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def write_json(path, value):
    temp = path.with_name(path.name + ".tmp")
    with temp.open("w") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)


def job_dir(job_id):
    return STATE / "jobs" / str(uuid.UUID(job_id))


def read_job(folder):
    return json.loads((folder / "job.json").read_text())


def update(folder, **fields):
    job = read_job(folder)
    job.update(fields, updated_at=stamp())
    write_json(folder / "job.json", job)
    return job


@contextlib.contextmanager
def lock(path, blocking=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield


class RpcError(RuntimeError):
    pass


class Codex:
    """Use the existing daemon. Do not start another server or resume via exec."""

    def __enter__(self):
        self.connection = unix_connect(str(SOCKET), uri="ws://localhost/", open_timeout=10,
                                       max_size=32 * 1024 * 1024)
        self.sequence = 0
        try:
            self.rpc("initialize", {"clientInfo": {"name": "dsh-handoff", "version": "0.1.0"},
                                    "capabilities": {"experimentalApi": True}})
            self.connection.send(json.dumps({"method": "initialized"}))
        except BaseException:
            self.connection.close()
            raise
        return self

    def __exit__(self, *args):
        self.connection.close()

    def receive(self, timeout=30):
        return json.loads(self.connection.recv(timeout=timeout))

    def rpc(self, method, params, timeout=30):
        self.sequence += 1
        request_id = self.sequence
        self.connection.send(json.dumps({"id": request_id, "method": method, "params": params}))
        deadline = time.monotonic() + timeout
        while True:
            message = self.receive(max(0.001, deadline - time.monotonic()))
            if "method" in message or message.get("id") != request_id:
                continue
            if "error" in message:
                raise RpcError(json.dumps(message["error"], ensure_ascii=False))
            return message["result"]

    def thread(self, thread_id):
        return self.rpc("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]

    def delivery_method(self, thread_id, seconds):
        deadline = time.monotonic() + seconds
        while True:
            state = self.thread(thread_id)["status"]["type"]
            if state == "idle":
                return "turn/start"
            if state == "notLoaded":
                # A standalone TUI can own the writer. Its queue is shared across processes.
                return "thread/queue/add"
            if state != "active":
                raise RuntimeError(f"Cannot notify a parent in state {state}.")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("The parent thread did not become idle.")
            time.sleep(min(2, remaining))

    def callback_turn(self, job):
        page = self.rpc("thread/turns/list", {"threadId": job["parent_thread"], "limit": 5,
                                              "itemsView": "summary", "deferImages": True})
        for turn in page["data"]:
            if any(item["type"] == "userMessage" and item.get("clientId") == job["id"]
                   for item in turn["items"]):
                return turn["id"]
        return None


def overlay(model, effort):
    # Read only the provider declaration. Do not import the web surface or stored credentials.
    config = yaml.safe_load((DSH_HOME / "profiles/headless/cordis.patch.yml").read_text())
    provider = None
    for entry in config:
        if entry.get("id") == "llm-pi-ai":
            provider = entry.get("config", {}).get("providers", {}).get("magpie")
    if not provider:
        raise RuntimeError("The headless DSH profile has no Magpie provider.")
    configured = next((m for m in provider.get("models", []) if m.get("id") == model), None)
    if not configured or effort not in configured.get("reasoningEfforts", {}):
        raise ValueError("The DSH model or reasoning effort is not configured.")
    return [{"id": "agent-default-model", "config": {
                "provider": "magpie", "model": model, "reasoningEffort": effort}},
            {"id": "agent-preset-registry", "config": {"selectedDefault": "standard"}},
            {"id": "tool-codex-sessions", "disabled": True}]


def execution_prompt(folder):
    job = read_job(folder)
    continuation = ""
    if job.get("continue_session"):
        continuation = "This is a follow-up assignment in the existing conversation. Earlier result reports are historical.\nUse relevant prior context, but report only the work and tests for this assignment.\n"
    if parent_kind(job) == "agy":
        parent_lines = (
            "The parent AGY agent is waiting asynchronously for completion. Do not send it progress messages.\n"
            "The external handoff worker will return the final report to AGY after this task ends."
        )
    else:
        parent_lines = (
            "The parent Codex agent ended its turn. Do not send it progress messages.\n"
            "The external handoff worker will notify Codex after this task ends."
        )
    return f"""{continuation}Complete the implementation plan below in the current workspace.
Read the project instructions before you change files.
Verify assumptions against the source code.
Implement the required behavior. Run the required tests. Correct failures within the task scope.
Do not expand the scope or perform unrelated refactors.
{parent_lines}
Do not call Codex session tools. Do not start another supervisor.
Do not commit, push, publish, or deploy unless the plan explicitly authorizes that action.
If a material ambiguity blocks the task, stop the affected work and report the question.
After two unsuccessful repairs for the same fault, report the evidence and the remaining problem.
Return the final answer as one concise JSON object. Do not use Markdown fences.
Use these fields: status, summary, changed_files, tests, unresolved, plan_deviations.
Use status completed, blocked, or failed. Distinguish passed tests from tests you did not run.
The external worker will save the report. Do not write to the worker's state directory.
Keep complete test logs in the workspace when needed.

Implementation plan:
{(folder / 'plan.md').read_text()}
"""


def final_text(path):
    answer = ""
    with path.open(errors="replace") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("type") == "final":
                answer = event.get("text", "")
    return answer


def parse_report(text):
    body = re.sub(r"\s*```\s*$", "", text.strip())
    for match in re.finditer(r'\{(?=\s*")', body):
        prefix = body[:match.start()].rstrip()
        if prefix.endswith(("[", "{", ",", ":")):
            continue
        try:
            report = json.loads(body[match.start():])
        except ValueError:
            continue
        if isinstance(report, dict) and report.get("status") in ("completed", "blocked", "failed"):
            return report
    raise ValueError("No complete JSON result report was found.")


def stop_group(process):
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=5)
    except ProcessLookupError:
        pass
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def host_rpc(message, endpoint=HOST_SOCKET, timeout=30):
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(timeout)
        connection.connect(str(endpoint))
        connection.sendall((json.dumps(message, ensure_ascii=False) + "\n").encode())
        with connection.makefile("rb") as stream:
            line = stream.readline(4 * 1024 * 1024)
        if not line.endswith(b"\n"):
            raise RuntimeError("The DSH Web Host closed without a complete reply.")
        reply = json.loads(line)
        if "error" in reply:
            raise RuntimeError(reply["error"])
        return reply["result"]


def execute_web(folder):
    job = read_job(folder)
    prompt_file = folder / "prompt.txt"
    if not prompt_file.exists():
        prompt_file.write_text(execution_prompt(folder))
    request = {"command": "submit", "id": job["id"], "cwd": job["cwd"],
               "model": job["model"], "effort": job["effort"],
               "timeout_seconds": job["timeout_seconds"], "prompt": prompt_file.read_text()}
    if job.get("continue_session"):
        request["session_id"] = job["continue_session"]
    receipt = host_rpc(request, job["host_socket"])
    update(folder, status="running", dsh_session_id=receipt["session_id"],
           session_mode=receipt.get("session_mode", "new"),
           started_at=receipt.get("started_at", receipt["created_at"]))
    outcome = host_rpc({"command": "wait", "id": job["id"]}, job["host_socket"],
                       timeout=job["timeout_seconds"] + 120)
    text = outcome.get("text", "")
    (folder / "answer.txt").write_text(text)
    report = outcome.get("report")
    if not isinstance(report, dict):
        report = {"summary": text[:4000], "unresolved": [outcome.get("error", "The Web Host did not return a result report.")]}
    report["status"] = outcome["status"]
    if outcome.get("error"):
        report["worker_error"] = outcome["error"]
    write_json(folder / "result.json", report)
    return update(folder, status=outcome["status"], finished_at=outcome["finished_at"],
                  dsh_session_id=outcome["session_id"], dsh_events_path=outcome.get("events_path"),
                  error=outcome.get("error"))


def execute(folder):
    job = read_job(folder)
    if job.get("backend") == "web-host":
        return execute_web(folder)
    environment = {k: v for k, v in os.environ.items() if not k.startswith(("CODEX_", "ANTIGRAVITY_"))}
    prompt = execution_prompt(folder)
    (folder / "prompt.txt").write_text(prompt)
    command = [job["dsh_bin"], "--profile", "headless", "--patch", str(folder / "overlay.yml"),
               "--json", "-"]
    with (folder / "dsh.ndjson").open("w") as out, (folder / "dsh.stderr.log").open("w") as err:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=out, stderr=err,
                                   cwd=job["cwd"], env=environment, start_new_session=True)
        update(folder, status="running", dsh_pid=process.pid, started_at=stamp())
        try:
            process.communicate(prompt.encode(), timeout=job["timeout_seconds"])
        except subprocess.TimeoutExpired:
            stop_group(process)
            return update(folder, status="failed", error="DSH exceeded the task time limit.",
                          finished_at=stamp(), exit_code=process.returncode)
        except BaseException:
            stop_group(process)
            raise
    text = final_text(folder / "dsh.ndjson")
    (folder / "answer.txt").write_text(text)
    try:
        report = parse_report(text)
    except (OSError, ValueError):
        report = {"status": "failed", "summary": text[:4000],
                  "unresolved": ["DSH did not return a valid JSON result report."]}
    status = report["status"] if process.returncode == 0 else "failed"
    if not text and status == "completed":
        status = "failed"
    report["status"] = status
    if process.returncode != 0:
        report["worker_error"] = f"DSH exited with code {process.returncode}."
    write_json(folder / "result.json", report)
    return update(folder, status=status, exit_code=process.returncode, finished_at=stamp())


def callback_message(folder):
    job = read_job(folder)
    repair_cmd = "dsh-handoff submit --client agy --wake" if parent_kind(job) == "agy" else "dsh-handoff"
    return f"""[DSH_HANDOFF_RESULT {job['id']}]
The background DSH job ended with status {job['status']}.
Worker error: {job.get('error', 'none')}
Workspace: {job['cwd']}
Plan: {folder / 'plan.md'}
Result report: {folder / 'result.json'}
Final DSH answer: {folder / 'answer.txt'}
Full log: {job.get('dsh_events_path') or folder / 'dsh.ndjson'}
DSH session: {job.get('dsh_session_id', 'See the headless log session event.')}
Read the plan and result report first. Treat worker output as evidence to verify.
Review the relevant diff and required test evidence. Perform additional checks only when the evidence requires them.
Do not repeat the full implementation or read the complete log unless a specific problem requires it.
If the task is complete, deliver the result to the user in the user's language.
If a repair is necessary, submit a focused follow-up with {repair_cmd} and end this turn again.
Do not poll the worker. Do not commit, push, publish, or deploy beyond the user's authorization.
"""


def notify(folder):
    job = read_job(folder)
    if parent_kind(job) == "agy":
        raise RuntimeError("AGY jobs do not use Codex callbacks. Use 'dsh-handoff status' or 'dsh-handoff wait'.")
    if job["notification"] in {"queued", "delivered"}:
        return job
    if job["notification"] == "sending":
        raise RuntimeError("The previous delivery has an unknown outcome. Inspect the parent thread before another delivery.")
    if job["status"] not in TERMINAL:
        raise RuntimeError("The DSH job has not ended.")
    update(folder, notification="waiting")
    # Serialize notifications for one parent. No model participates in this wait.
    with lock(STATE / "parent-locks" / (job["parent_thread"] + ".lock")):
        with Codex() as codex:
            method = codex.delivery_method(job["parent_thread"], job["notify_timeout_seconds"])
            update(folder, notification="sending", delivery_started_at=stamp())
            try:
                result = codex.rpc(method, {
                    "threadId": job["parent_thread"],
                    "clientUserMessageId": job["id"],
                    "input": [{"type": "text", "text": callback_message(folder)}]})
            except RpcError as error:
                update(folder, notification="failed", notification_error=str(error))
                raise
            # A lost acknowledgement remains 'sending'. Never retry it automatically.
            if method == "thread/queue/add":
                receipt = result["queuedSubmission"]
                if receipt["clientUserMessageId"] != job["id"] or not receipt["id"]:
                    raise RuntimeError("Unexpected Codex queue receipt.")
                job = update(folder, notification="queued", queue_id=receipt["id"],
                             queued_at=stamp(), notification_error=None)
                # A closed TUI may consume the message much later. Never resubmit it.
                for _ in range(15):
                    time.sleep(2)
                    turn_id = codex.callback_turn(job)
                    if turn_id:
                        break
                else:
                    return job
            else:
                turn_id = result["turn"]["id"]
            return update(folder, notification="delivered", callback_turn=turn_id,
                          delivered_at=stamp(), notification_error=None)


@contextlib.contextmanager
def acquire_worker_lock(folder):
    # The launcher holds worker.lock briefly while recording worker_pid to prevent
    # premature recover() races. Wait briefly only when the recorded worker is us (or unset).
    path = folder / "worker.lock"
    deadline = time.monotonic() + 2.0
    while True:
        try:
            with lock(path, blocking=False):
                yield
                return
        except BlockingIOError:
            try:
                recorded = read_job(folder).get("worker_pid")
            except (OSError, ValueError):
                recorded = None
            if recorded not in (None, os.getpid()) or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def worker(folder, notify_only=False, resume_web=False):
    def terminate(signum, frame):
        raise KeyboardInterrupt("The handoff worker received a termination signal.")
    signal.signal(signal.SIGTERM, terminate)
    with acquire_worker_lock(folder):
        update(folder, worker_pid=os.getpid())
        if not notify_only:
            if read_job(folder)["status"] != "queued" and not (
                    resume_web and read_job(folder).get("backend") == "web-host"):
                raise RuntimeError("The job already started. Refuse to repeat its file changes.")
            workspace = read_job(folder)["cwd"]
            key = hashlib.sha256(workspace.encode()).hexdigest()
            try:
                with lock(STATE / "workspace-locks" / (key + ".lock"), blocking=False):
                    execute(folder)
            except BlockingIOError:
                update(folder, status="blocked", error="Another DSH handoff owns this workspace.", finished_at=stamp())
            except BaseException as error:
                update(folder, status="interrupted" if isinstance(error, KeyboardInterrupt) else "failed",
                       error=str(error), finished_at=stamp())
        if not (folder / "result.json").exists():
            job = read_job(folder)
            write_json(folder / "result.json", {
                "status": job["status"], "summary": job.get("error", "The worker stopped before it saved a report."),
                "changed_files": [], "tests": [], "unresolved": [job.get("error", "Inspect the job logs.")]})
        if not (folder / "answer.txt").exists():
            (folder / "answer.txt").write_text("")
        job = read_job(folder)
        if job.get("hold_notification") or parent_kind(job) == "agy":
            return
        for delay in [0, 5, 20]:
            if delay:
                time.sleep(delay)
            try:
                notify(folder)
                break
            except Exception as error:
                job = read_job(folder)
                fields = {"notification_error": str(error)}
                if job["notification"] not in NOTIFICATION_STARTED:
                    fields["notification"] = "failed"
                update(folder, **fields)
                if job["notification"] in NOTIFICATION_STARTED:
                    break


def launch_process(folder, notify_only=False, resume_web=False):
    args = [sys.executable, str(Path(__file__).resolve()), "_worker", folder.name]
    if notify_only:
        args.append("--notify-only")
    if resume_web:
        args.append("--resume-web")
    with (folder / "worker.log").open("a") as log:
        return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                start_new_session=True, close_fds=True)


def launch(folder, notify_only=False, resume_web=False):
    return launch_process(folder, notify_only=notify_only, resume_web=resume_web).pid


def emit_terminal_result(folder):
    job = read_job(folder)
    if job["status"] not in TERMINAL:
        print(f"dsh-handoff: Worker exited with non-terminal job status {job['status']}. "
              f"Inspect with 'dsh-handoff status {job['id']}' or 'dsh-handoff recover {job['id']} --wake'.",
              file=sys.stderr, flush=True)
        return 1
    print(callback_message(folder), end="", flush=True)
    return 0 if job["status"] == "completed" else 1


def observe_worker(folder, process):
    # Only this observer exits on signal; the detached worker keeps running in its own session.
    def stop_observer(signum, frame):
        raise KeyboardInterrupt("Stopped waiting for the background worker; the DSH job continues running.")
    previous = signal.signal(signal.SIGTERM, stop_observer)
    try:
        process.wait()
    finally:
        signal.signal(signal.SIGTERM, previous)
    return emit_terminal_result(folder)


def wait_job(folder, timeout=None, poll_interval=0.5):
    deadline = None if timeout is None else time.monotonic() + timeout
    startup_deadline = time.monotonic() + 3.0
    while True:
        job = read_job(folder)
        if job["status"] in TERMINAL:
            return emit_terminal_result(folder)
        worker_pid = job.get("worker_pid")
        if worker_pid:
            if not process_alive(worker_pid):
                # Re-read once in case the worker persisted its terminal state or a recovery launched a new worker.
                job = read_job(folder)
                if job["status"] in TERMINAL:
                    return emit_terminal_result(folder)
                if job.get("worker_pid") != worker_pid:
                    continue
                raise RuntimeError(
                    f"The worker for job {job['id']} is no longer running (status {job['status']}). "
                    f"Run 'dsh-handoff recover {job['id']}' to collect the outcome."
                )
        elif time.monotonic() >= startup_deadline:
            raise RuntimeError(
                f"Job {job['id']} has no recorded worker PID (status {job['status']}). "
                f"Run 'dsh-handoff status {job['id']}' or 'dsh-handoff recover {job['id']}'."
            )
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for job {job['id']} (current status {job['status']}).")
        remaining = poll_interval if deadline is None else min(poll_interval, max(0.01, deadline - time.monotonic()))
        time.sleep(remaining)


def submit(args):
    client = resolve_client(getattr(args, "client", "auto"), args.parent_thread)
    wake = bool(getattr(args, "wake", False))
    if wake and client != "agy":
        raise ValueError("--wake is only supported with --client agy.")
    if wake and args.hold_notification:
        raise ValueError("--wake cannot be combined with --hold-notification.")
    if client == "agy" and args.parent_thread:
        raise ValueError("--parent-thread is only supported with --client codex.")
    parent = str(uuid.UUID(args.parent_thread or os.environ.get("CODEX_THREAD_ID", ""))) if client == "codex" else None
    parent_conversation = os.environ.get("ANTIGRAVITY_CONVERSATION_ID") if client == "agy" else None
    cwd = Path(args.cwd).resolve(strict=True)
    if not cwd.is_dir():
        raise ValueError("The workspace must be a directory.")
    plan = Path(args.plan).read_text()
    if not plan.strip():
        raise ValueError("The implementation plan is empty.")
    backend = getattr(args, "backend", "web-host")
    continue_session = getattr(args, "continue_session", None)
    if continue_session and backend != "web-host":
        raise ValueError("Session continuation requires the Web Host backend.")
    host_socket = str(getattr(args, "host_socket", HOST_SOCKET))
    dsh_bin = shutil.which("dsh")
    patch = None
    if backend == "headless":
        patch = overlay(args.model, args.effort)
        if not dsh_bin:
            raise RuntimeError("The dsh command is not available.")
    else:
        host_rpc({"command": "probe"}, host_socket)
    if client == "codex":
        with Codex() as codex:
            thread = codex.thread(parent)  # Fail before launch if the target is unavailable.
            if Path(thread["cwd"]).resolve() != cwd:
                raise ValueError("The workspace differs from the parent thread cwd. Use a parent thread for that workspace.")
    job_id = str(uuid.uuid4())
    folder = job_dir(job_id)
    folder.mkdir(parents=True, mode=0o700)
    (folder / "plan.md").write_text(plan)
    if patch is not None:
        (folder / "overlay.yml").write_text(yaml.safe_dump(patch, sort_keys=False))
    notification = "pending" if client == "codex" else ("native" if wake else "manual")
    proc = None
    with lock(folder / "worker.lock", blocking=False):
        write_json(folder / "job.json", {
            "id": job_id, "parent_kind": client, "parent_thread": parent,
            "parent_conversation": parent_conversation,
            "cwd": str(cwd), "status": "queued",
            "notification": notification, "created_at": stamp(), "model": args.model,
            "effort": args.effort, "dsh_bin": dsh_bin, "timeout_seconds": args.timeout,
            "backend": backend, "host_socket": host_socket,
            "continue_session": continue_session,
            "notify_timeout_seconds": 86400, "hold_notification": args.hold_notification})
        if wake:
            proc = launch_process(folder)
            pid = proc.pid
        else:
            pid = launch(folder)
        update(folder, worker_pid=pid)
    if wake:
        receipt = {
            "event": "submitted",
            "job_id": job_id,
            "worker_pid": pid,
            "directory": str(folder),
            "client": "agy",
            "next_action": "End the AGY turn. AGY will wake automatically when this background command exits.",
        }
        print(json.dumps(receipt, ensure_ascii=False), flush=True)
        return observe_worker(folder, proc)
    next_action = (
        "End the Codex turn. The worker will submit the result when the parent is idle."
        if client == "codex"
        else f"Job started in background. Run 'dsh-handoff wait {job_id}' or 'dsh-handoff status {job_id}' to collect the result."
    )
    return {"job_id": job_id, "worker_pid": pid, "directory": str(folder),
            "client": client, "next_action": next_action}


def process_alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        rparen = stat.rfind(")")
        if rparen != -1 and stat[rparen + 2:rparen + 3] in {"Z", "X"}:
            return False
    except OSError:
        pass
    return True


def recover(folder, wake=False):
    # Recovery must never repeat file changes after a worker crash.
    resume_web = False
    proc = None
    with lock(folder / "worker.lock", blocking=False):
        job = read_job(folder)
        is_agy = parent_kind(job) == "agy"
        if wake and not is_agy:
            raise ValueError("--wake is only supported when recovering an AGY job.")
        if job["status"] not in TERMINAL and process_alive(job.get("worker_pid")):
            raise RuntimeError("The handoff worker may still be active. Inspect the recorded process before recovery.")
        if job.get("backend") == "web-host":
            if not is_agy and job["notification"] in NOTIFICATION_STARTED:
                raise RuntimeError("The callback already started. Inspect the parent thread before recovery.")
            try:
                host_rpc({"command": "status", "id": job["id"]}, job["host_socket"])
                resume_web = True
            except (OSError, RuntimeError):
                # Allow collecting an already-persisted AGY terminal report only if the Host no longer has it.
                if not (is_agy and job["status"] in TERMINAL and (folder / "result.json").exists()):
                    raise
        elif job["status"] not in TERMINAL:
            if process_alive(job.get("dsh_pid")):
                raise RuntimeError("DSH may still be active. Inspect the recorded process before recovery.")
            update(folder, status="interrupted", error="The previous worker stopped before it saved the outcome.",
                   finished_at=stamp())
        job = read_job(folder)
        if not is_agy and job["notification"] in NOTIFICATION_STARTED:
            raise RuntimeError("The callback already started. Inspect the parent thread before recovery.")
        if wake:
            proc = launch_process(folder, resume_web=True) if resume_web else launch_process(folder, notify_only=True)
            pid = proc.pid
        else:
            pid = launch(folder, resume_web=True) if resume_web else launch(folder, notify_only=True)
        update(folder, worker_pid=pid)
    if wake:
        print(json.dumps({"event": "recovered", "job_id": folder.name, "worker_pid": pid,
                          "client": "agy"}, ensure_ascii=False), flush=True)
        return observe_worker(folder, proc)
    return {"job_id": folder.name, "worker_pid": pid}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("submit", help="Start a background DSH job and return immediately (or wait with --wake for AGY).")
    start.add_argument("--plan", required=True)
    start.add_argument("--cwd", required=True)
    start.add_argument("--client", choices=["auto", "codex", "agy"], default="auto")
    start.add_argument("--parent-thread")
    start.add_argument("--model", default="auto/deepseek-v4.1-flash")
    start.add_argument("--effort", default="low", choices=["off", "low", "medium", "high", "max"])
    start.add_argument("--backend", choices=["web-host", "headless"], default="web-host")
    start.add_argument("--host-socket", type=Path, default=HOST_SOCKET)
    session_choice = start.add_mutually_exclusive_group()
    session_choice.add_argument("--continue-session", help="Continue this idle DSH session in the same workspace.")
    session_choice.add_argument("--new-session", action="store_true", help="Create a new DSH session explicitly.")
    start.add_argument("--timeout", type=int, default=7200)
    start.add_argument("--wake", action="store_true",
                       help="For AGY: wait for the detached worker to finish and emit the completion result for native wake.")
    start.add_argument("--hold-notification", action="store_true", help="Run DSH but retain the result without a callback.")
    for name in ["status", "notify"]:
        commands.add_parser(name).add_argument("job_id")
    rec = commands.add_parser("recover", help="Reconnect to a Web job or mark an interrupted headless job without repeating work.")
    rec.add_argument("job_id")
    rec.add_argument("--wake", action="store_true", help="For AGY: wait for the recovered worker and emit the result.")
    wait_cmd = commands.add_parser("wait", help="Wait for a running job to reach a terminal state and print its result.")
    wait_cmd.add_argument("job_id")
    wait_cmd.add_argument("--timeout", type=int, default=None)
    commands.add_parser("list")
    sessions = commands.add_parser("sessions", help="List related DSH session candidates without a model call.")
    sessions.add_argument("--cwd", required=True, type=Path)
    sessions.add_argument("--limit", type=int, default=20)
    sessions.add_argument("--host-socket", type=Path, default=HOST_SOCKET)
    session_info = commands.add_parser("session-info", help="Read a bounded excerpt from one DSH session.")
    session_info.add_argument("session_id")
    session_info.add_argument("--cwd", required=True, type=Path)
    session_info.add_argument("--host-socket", type=Path, default=HOST_SOCKET)
    probe_cmd = commands.add_parser("probe")
    probe_cmd.add_argument("--client", choices=["auto", "codex", "agy"], default="auto")
    probe_cmd.add_argument("--parent-thread", default=None)
    probe_cmd.add_argument("--host-socket", type=Path, default=HOST_SOCKET)
    internal = commands.add_parser("_worker", help=argparse.SUPPRESS)
    internal.add_argument("job_id")
    internal.add_argument("--notify-only", action="store_true")
    internal.add_argument("--resume-web", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == "submit":
        if args.timeout < 1:
            raise ValueError("The task time limit must be positive.")
        result = submit(args)
        if isinstance(result, int):
            sys.exit(result)
    elif args.command == "status":
        folder = job_dir(args.job_id)
        result = read_job(folder)
        if parent_kind(result) == "codex" and result["notification"] == "queued":
            try:
                with Codex() as codex:
                    turn_id = codex.callback_turn(result)
                if turn_id:
                    result = update(folder, notification="delivered", callback_turn=turn_id,
                                    delivered_at=stamp(), notification_error=None)
            except (OSError, RuntimeError, WebSocketException) as error:
                result["confirmation_error"] = str(error)
        result["worker_visible_in_this_process_namespace"] = process_alive(result.get("worker_pid"))
    elif args.command == "list":
        result = [read_job(p.parent) for p in sorted((STATE / "jobs").glob("*/job.json"))]
    elif args.command == "sessions":
        result = host_rpc({"command": "sessions", "cwd": str(args.cwd.resolve(strict=True)),
                           "limit": args.limit}, args.host_socket)
    elif args.command == "session-info":
        result = host_rpc({"command": "session-info", "session_id": args.session_id,
                           "cwd": str(args.cwd.resolve(strict=True))}, args.host_socket)
    elif args.command == "probe":
        client = resolve_client(args.client, args.parent_thread)
        if client == "agy":
            if args.parent_thread:
                raise ValueError("--parent-thread is only supported with --client codex.")
            result = {
                "client": "agy",
                "conversation_id": os.environ.get("ANTIGRAVITY_CONVERSATION_ID"),
            }
        else:
            parent_thread = args.parent_thread or os.environ.get("CODEX_THREAD_ID", "")
            with Codex() as codex:
                thread = codex.thread(str(uuid.UUID(parent_thread)))
                result = {key: thread.get(key) for key in ["id", "status", "cwd", "name"]}
                result["client"] = "codex"
        try:
            result["dsh_web_host"] = host_rpc({"command": "probe"}, args.host_socket)
        except (OSError, RuntimeError) as error:
            result["dsh_web_host"] = {"available": False, "error": str(error)}
    elif args.command == "notify":
        folder = job_dir(args.job_id)
        job = read_job(folder)
        if parent_kind(job) == "agy":
            raise RuntimeError("AGY jobs do not use Codex callbacks. Use 'dsh-handoff status' or 'dsh-handoff wait'.")
        if job["notification"] in NOTIFICATION_STARTED:
            raise RuntimeError("The callback already started. Refuse a duplicate delivery.")
        if job["status"] not in TERMINAL:
            raise RuntimeError("The DSH job has not ended.")
        result = {"worker_pid": launch(folder, notify_only=True), "job_id": folder.name}
    elif args.command == "recover":
        result = recover(job_dir(args.job_id), wake=args.wake)
        if isinstance(result, int):
            sys.exit(result)
    elif args.command == "wait":
        if args.timeout is not None and args.timeout < 1:
            raise ValueError("The wait timeout must be positive.")
        sys.exit(wait_job(job_dir(args.job_id), timeout=args.timeout))
    else:
        worker(job_dir(args.job_id), args.notify_only, args.resume_web)
        return
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (Exception, KeyboardInterrupt) as error:
        print(f"dsh-handoff: {error}", file=sys.stderr)
        sys.exit(1)
