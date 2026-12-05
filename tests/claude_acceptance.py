import argparse
import contextlib
import errno
import fcntl
import gzip
import hashlib
import http.server
import json
import os
from pathlib import Path
import pty
import re
import shutil
import signal
import struct
import subprocess
import tempfile
import termios
import threading
import time
import uuid

from realm.fixture import CHANNEL, Realm


PLUGIN = Path(__file__).resolve().parents[1]
LOCAL_KEY = "local-fake-model-key"
LINK = re.compile(r"https://localhost\.localdomain:\d+/#narrow/id/\d+")
EVENT = re.compile(r"<event>Zulip mention: (https://localhost\.localdomain:\d+/#narrow/id/\d+)</event>")


def wait_for(description, predicate, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for {description}")


class Model(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        request = json.loads(raw)
        message = {"id": "msg_" + uuid.uuid4().hex, "type": "message", "role": "assistant",
                   "model": "claude-sonnet-4-6", "content": [], "stop_reason": None,
                   "usage": {"input_tokens": 10, "output_tokens": 0}}
        incoming = []
        for entry in reversed(request.get("messages", [])):
            if entry["role"] == "assistant":
                break
            content = entry["content"]
            if isinstance(content, str):
                incoming.append(content)
            else:
                incoming.extend(block["text"] for block in content if block["type"] == "text")
        text = "\n".join(incoming)
        for marker, (started, release) in self.server.gates.copy().items():
            if marker in text:
                started.set()
                if not release.wait(30):
                    self.send_error(504)
                    return
        reply = "ACK " + " ".join(EVENT.findall(text))
        if not request.get("stream"):
            message.update(content=[{"type": "text", "text": reply}], stop_reason="end_turn")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(message).encode())
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.event("message_start", message=message)
            self.event("content_block_start", index=0, content_block={"type": "text", "text": ""})
            self.event("content_block_delta", index=0, delta={"type": "text_delta", "text": reply})
            self.event("content_block_stop", index=0)
            self.event("message_delta", delta={"stop_reason": "end_turn", "stop_sequence": None},
                       usage={"output_tokens": 4})
            self.event("message_stop")
        except (BrokenPipeError, ConnectionResetError):
            pass

    def event(self, kind, **fields):
        body = json.dumps({"type": kind, **fields})
        self.wfile.write(f"event: {kind}\ndata: {body}\n\n".encode())
        self.wfile.flush()


def process_running(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1][0] != "Z"
    except FileNotFoundError:
        return False


class Session:
    def __init__(self, command, environment, work, session_id, resume, cleanup):
        self.session_id = session_id
        config = Path(environment["CLAUDE_CONFIG_DIR"])
        self.projects = config / "projects"
        self.listener = None
        master, slave = pty.openpty()
        self.master = os.fdopen(master, "r+b", buffering=0)
        with os.fdopen(slave, "r+b", buffering=0) as terminal:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
            args = [command, "--plugin-dir", str(PLUGIN), "--tools", "", "--strict-mcp-config",
                    "--model", "sonnet", "--resume" if resume else "--session-id", session_id]
            self.process = subprocess.Popen(args, cwd=work, env=environment, stdin=terminal,
                                            stdout=terminal, stderr=terminal, start_new_session=True)
        cleanup.callback(self.cleanup)
        threading.Thread(target=self.drain, daemon=True).start()
        self.listener = wait_for("Claude to start its mention monitor", self.find_listener)

    def drain(self):
        try:
            while self.master.read(65536):
                pass
        except OSError as error:
            if error.errno != errno.EIO:
                raise

    def find_listener(self):
        pid = self.process.pid
        children = Path(f"/proc/{pid}/task/{pid}/children")
        if self.process.poll() is not None:
            raise RuntimeError(f"Claude exited during startup ({self.process.returncode})")
        for child in children.read_text().split():
            try:
                argv = Path(f"/proc/{child}/cmdline").read_bytes().split(b"\0")
            except FileNotFoundError:
                continue
            if argv[-2:] == [b"--claude", b""]:
                return int(child)

    def records(self):
        files = list(self.projects.glob(f"*/{self.session_id}.jsonl"))
        if files:
            with files[0].open() as stream:
                for line in stream:
                    if line.endswith("\n"):
                        yield json.loads(line)

    def notices(self):
        found = []
        for record in self.records():
            if record["type"] == "user":
                content = record["message"]["content"]
                if isinstance(content, str):
                    found.extend(EVENT.findall(content))
        return found

    def queued(self, link):
        return any(record["type"] == "queue-operation" and record.get("operation") == "enqueue"
                   and link in EVENT.findall(record.get("content", "")) for record in self.records())

    def acknowledged(self, link):
        return any(link in LINK.findall(block.get("text", "")) for record in self.records()
                   if record["type"] == "assistant" for block in record["message"]["content"])

    def stop(self, abruptly=False):
        if abruptly:
            self.process.kill()
        else:
            self.master.write(b"/exit\r")
        status = self.process.wait(timeout=8)
        expected = -signal.SIGKILL if abruptly else 0
        if status != expected:
            raise AssertionError(f"Claude exited with {status}, expected {expected}")
        wait_for("listener shutdown", lambda: not process_running(self.listener), 5)
        self.listener = None

    def cleanup(self):
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=5)
        if self.listener and process_running(self.listener):
            os.kill(self.listener, signal.SIGKILL)
        self.master.close()


def acceptance(directory, temporary, command):
    realm = Realm(directory)
    work = temporary / "checkout"
    home = temporary / "home"
    config = temporary / "config"
    for folder in (work, home, config):
        folder.mkdir()
    (config / ".claude.json").write_text(json.dumps({
        "hasCompletedOnboarding": True, "theme": "dark",
        "projects": {str(work): {"hasTrustDialogAccepted": True}},
        "customApiKeyResponses": {"approved": [LOCAL_KEY]},
    }))
    topic = "claude-" + uuid.uuid4().hex
    bots = {name: realm.request("users/me", profile=name) for name in ("alpha", "bravo")}

    sent = {name: set() for name in bots}

    def send(name):
        user = bots[name]
        content = f"@**{user['full_name']}|{user['user_id']}** {topic}"
        response = realm.request("messages", {"type": "channel", "to": CHANNEL,
                                              "topic": topic, "content": content})
        link = f"https://{realm.host}/#narrow/id/{response['id']}"
        sent[name].add(link)
        return link

    def enroll(session_id, bot):
        digest = hashlib.sha256(f"claude:{session_id}".encode()).hexdigest()
        parent = home / ".config/pony-zulip/sessions" / digest
        parent.mkdir(parents=True)
        incoming = parent / "incoming"
        shutil.copyfile(directory / f"{bot}.zuliprc", incoming)
        incoming.replace(parent / "zuliprc")

    def ready(session, bot):
        for _ in range(5):
            link = send(bot)
            try:
                wait_for("session's first acknowledged mention", lambda: session.acknowledged(link), 2)
                return link
            except TimeoutError:
                continue
        raise TimeoutError(f"No acknowledged readiness mention for {bot}")

    with contextlib.ExitStack() as cleanup:
        server = cleanup.enter_context(http.server.ThreadingHTTPServer(("127.0.0.1", 0), Model))
        server.gates = {}
        threading.Thread(target=server.serve_forever, daemon=True).start()
        cleanup.callback(server.shutdown)
        env = {"HOME": str(home), "PATH": os.environ["PATH"], "SHELL": "/bin/bash",
               "TERM": "xterm-256color", "LANG": "C.UTF-8", "CLAUDE_CONFIG_DIR": str(config),
               "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
               "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
               "ANTHROPIC_API_KEY": LOCAL_KEY}
        ids = {name: str(uuid.uuid4()) for name in bots}
        enroll(ids["bravo"], "bravo")
        sessions = {name: Session(command, env, work, sid, False, cleanup) for name, sid in ids.items()}
        missing = [send("alpha")]
        enroll(ids["alpha"], "alpha")
        expected = {name: [ready(session, name)] for name, session in sessions.items()}

        def hold(session):
            marker = "hold-" + uuid.uuid4().hex
            started, release = threading.Event(), threading.Event()
            server.gates[marker] = started, release
            cleanup.callback(release.set)
            session.master.write((marker + "\r").encode())
            wait_for("model request to reach its hold", started.is_set)
            return release

        for busy, idle in (("alpha", "bravo"), ("bravo", "alpha")):
            release = hold(sessions[busy])
            waiting = send(busy)
            wait_for("busy session to enqueue its notice", lambda: sessions[busy].queued(waiting))
            now = send(idle)
            wait_for("idle session to acknowledge its notice", lambda: sessions[idle].acknowledged(now))
            if waiting in sessions[busy].notices():
                raise AssertionError("Busy session began a turn before the held response finished")
            release.set()
            wait_for("busy session to acknowledge its notice", lambda: sessions[busy].acknowledged(waiting))
            expected[busy].append(waiting)
            expected[idle].append(now)

        sessions["alpha"].stop()
        release = hold(sessions["bravo"])
        pending = send("bravo")
        wait_for("pending notice before SIGKILL", lambda: sessions["bravo"].queued(pending))
        sessions["bravo"].stop(abruptly=True)
        release.set()
        missing.extend([pending, send("alpha"), send("bravo")])
        for bot, sid in ids.items():
            sessions[bot] = Session(command, env, work, sid, True, cleanup)
            expected[bot].append(ready(sessions[bot], bot))
        for bot, session in sessions.items():
            session.stop()
            observed = session.notices()
            for link in expected[bot]:
                if observed.count(link) != 1:
                    raise AssertionError(f"{bot} transcript contains {observed.count(link)} copies of {link}")
            for owner, links in sent.items():
                for link in links:
                    if observed.count(link) > int(owner == bot):
                        raise AssertionError(f"{bot} received a duplicate or misdirected notice for {link}")
            if any(link in observed for link in missing):
                raise AssertionError(f"{bot} received a stale mention")
        fresh = Session(command, env, work, str(uuid.uuid4()), False, cleanup)
        fresh.master.write(("/resume " + ids["bravo"] + "\r").encode())
        ready(sessions["bravo"], "bravo")
        fresh.master.write(("/resume " + ids["alpha"] + "\r").encode())
        ready(sessions["alpha"], "alpha")
        fresh.stop()
        print("Passed interactive resume from an unenrolled conversation")
        print("Passed Claude session isolation, busy delivery, exit, SIGKILL and resume")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("realm_directory", type=Path)
    args = parser.parse_args()
    claude = shutil.which("claude")
    if not claude:
        parser.error("claude must be on PATH")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="claude-zulip-") as temp:
        acceptance(args.realm_directory.resolve(), Path(temp), claude)
