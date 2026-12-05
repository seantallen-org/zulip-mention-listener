import base64
import hashlib
import json
import os
import select
import signal
import socket
import subprocess
import threading
import time

from scripted_zulip import EXECUTABLE, GROUP, PERSONAL, TEST_KEY, ScriptedZulip, message_event, start_server, write_profile


ROTATED_KEY = "fixture-rotated-credential"


class ExecutableContract(ScriptedZulip):
    def listen(self, actions, terminal_status=418):
        self.server.actions.extend(actions + [(terminal_status, {"msg": TEST_KEY})])
        result = subprocess.run([EXECUTABLE, "--profile", self.path], capture_output=True,
                                text=True, timeout=12)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.notices = result.stdout.splitlines()
        output = result.stdout + result.stderr
        for key in (TEST_KEY, ROTATED_KEY):
            self.assertNotIn(key, output)
            token = base64.b64encode(f"test@example.com:{key}".encode()).decode()
            self.assertNotIn(token, output)
        return result.stderr

    def test_harness_identity_errors(self):
        for env, reason in (({}, "session ID"), ({"CLAUDE_CODE_SESSION_ID": "a",
                                                 "CODEX_THREAD_ID": "b"}, "CODEX_THREAD_ID")):
            with self.subTest(env=env):
                result = subprocess.run([EXECUTABLE, "--claude"], env={"PATH": os.environ["PATH"], **env},
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 1)
                self.assertIn(reason, result.stdout)
                self.assertEqual(result.stderr, result.stdout)

    def test_refuse_redirect_and_redact_errors(self):
        self.assertIn("302", self.listen([], terminal_status=302))
        self.assertEqual(self.notices, [])
        expected = "Basic " + base64.b64encode(f"test@example.com:{TEST_KEY}".encode()).decode()
        self.assertEqual(self.server.seen, [("GET", "/api/v1/users/me", {}, expected)])

    def test_shutdown_before_enrollment(self):
        env = {"HOME": str(self.folder), "PATH": os.environ["PATH"], "CLAUDE_CODE_SESSION_ID": "unenrolled"}
        if os.name == "nt":
            env["SystemRoot"] = os.environ["SystemRoot"]
        for args in (["--claude"], ["--codex", "unenrolled"]):
            with self.subTest(args=args), subprocess.Popen([EXECUTABLE, *args], env=env,
                                                           stdout=subprocess.PIPE) as process:
                try:
                    with self.assertRaises(subprocess.TimeoutExpired, msg="listener exited before enrollment"):
                        process.wait(1)
                    process.stdout.close()
                    self.assertEqual(process.wait(3), 0)
                finally:
                    process.kill()
        self.assertEqual(self.server.seen, [])

    def test_only_numeric_message_links(self):
        for value in (True, 0, -1, "632\nextra notice"):
            with self.subTest(value=value):
                self.server.actions.clear()
                reason = self.listen([(200, {"result": "success", "is_bot": True, "user_id": 21}),
                                      (200, {"result": "success", "queue_id": "q", "last_event_id": -1}),
                                      (200, {"result": "success", "events": [message_event(message_id=value)]})])
                self.assertIn("numeric ID", reason)
                self.assertEqual(self.notices, [])

    def test_session_profiles_and_shutdown_during_poll(self):
        session = "shared-test-id"
        home = self.folder / "sessions-test"
        for harness in ("claude", "codex"):
            with self.subTest(harness=harness):
                digest = hashlib.sha256(f"{harness}:{session}".encode()).hexdigest()
                profile = home / ".config/pony-zulip/sessions" / digest / "zuliprc"
                profile.parent.mkdir(parents=True)
                entered = threading.Event()
                release = threading.Event()

                def long_poll():
                    entered.set()
                    release.wait(10)
                    return None

                self.server.actions = [
                    (200, {"result": "success", "is_bot": True, "user_id": 21}),
                    (200, {"result": "success", "queue_id": "q", "last_event_id": -1}),
                    long_poll,
                ]
                env = {"PATH": os.environ["PATH"]}
                if os.name == "nt":
                    env.update(USERPROFILE=str(home), SystemRoot=os.environ["SystemRoot"])
                else:
                    env["HOME"] = str(home)
                args = [EXECUTABLE, "--" + harness]
                if harness == "claude":
                    env["CLAUDE_CODE_SESSION_ID"] = session
                else:
                    args.append(session)
                write_profile(profile, self.site, ca=self.cert)
                with subprocess.Popen(args, env=env, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE) as process:
                    try:
                        self.assertTrue(entered.wait(5), "session did not poll with its profile")
                        process.stdout.close()
                        self.assertEqual(process.wait(3), 0)
                    finally:
                        process.kill()
                        release.set()
                profile.unlink()

    def test_claude_switch_discards_the_previous_queue(self):
        home = self.folder / "claude-switch"
        sid = "enrolled"
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home),
                   CLAUDE_PID=str(os.getpid()), CLAUDE_CODE_SESSION_ID=sid)
        env.pop("CODEX_THREAD_ID", None)
        digest = hashlib.sha256(f"claude:{sid}".encode()).hexdigest()
        profile = home / ".config/pony-zulip/sessions" / digest / "zuliprc"
        profile.parent.mkdir(parents=True)
        write_profile(profile, self.site, ca=self.cert)
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def held_poll():
            entered.set()
            release.wait(10)
            return 200, {"events": [message_event(message_id=901)]}

        def hook(action, session):
            subprocess.run([EXECUTABLE, "--claude-" + action],
                           env=dict(env, CLAUDE_CODE_SESSION_ID=session),
                           check=True, capture_output=True, timeout=4)

        register = [(200, {"is_bot": True, "user_id": 21}),
                    (200, {"queue_id": "q", "last_event_id": -1})]
        self.server.actions = [*register, held_poll, *register,
                               (200, {"events": [message_event(message_id=902)]})]
        hook("start", sid)
        with subprocess.Popen([EXECUTABLE, "--claude"], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            try:
                self.assertTrue(entered.wait(6))
                hook("end", sid)
                hook("start", "other")
                hook("start", sid)
                hook("end", "other")
                hook("start", sid)
                release.set()
                lines = []
                def read_output():
                    for line in process.stdout:
                        lines.append(line.decode())
                        if "HTTP 418" in lines[-1]:
                            break
                reader = threading.Thread(target=read_output, daemon=True)
                reader.start()
                reader.join(8)
                if reader.is_alive() or process.poll() is not None:
                    process.kill()
                    process.wait()
                    self.fail(f"Missing terminal notice: {lines}, {process.stderr.read()!r}")
                self.assertEqual([s.strip() for s in lines if s.startswith("Zulip mention:")],
                                 [f"Zulip mention: {self.site}/#narrow/id/902"])
            finally:
                release.set()
                process.kill()
                process.wait()

    def test_claude_switch_while_output_is_full(self):
        if os.name == "nt":
            self.skipTest("requires a POSIX nonblocking pipe")
        home = self.folder / "full-output"
        env = dict(os.environ, HOME=str(home), CLAUDE_PID=str(os.getpid()),
                   CLAUDE_CODE_SESSION_ID="full-output")
        env.pop("CODEX_THREAD_ID", None)
        digest = hashlib.sha256(b"claude:full-output").hexdigest()
        profile = home / ".config/pony-zulip/sessions" / digest / "zuliprc"
        profile.parent.mkdir(parents=True)
        write_profile(profile, self.site, ca=self.cert)
        issued = threading.Event()

        def deliver():
            issued.set()
            return 200, {"events": [message_event(message_id=901)]}

        self.server.actions = [(200, {"is_bot": True, "user_id": 21}),
                               (200, {"queue_id": "q", "last_event_id": -1}), deliver]
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        self.addCleanup(os.close, write_fd)
        os.set_blocking(write_fd, False)
        for chunk in (b"x" * 4096, b"x"):
            try:
                while os.write(write_fd, chunk):
                    pass
            except BlockingIOError:
                pass
        subprocess.run([EXECUTABLE, "--claude-start"], env=env, check=True, timeout=4)
        with subprocess.Popen([EXECUTABLE, "--claude"], env=env, stdout=write_fd,
                              stderr=subprocess.PIPE) as process:
            try:
                self.assertTrue(issued.wait(6))
                subprocess.run([EXECUTABLE, "--claude-end"], env=env, check=True, timeout=4)
                os.set_blocking(read_fd, False)
                try:
                    while data := os.read(read_fd, 4096):
                        self.assertEqual(data, b"x" * len(data))
                except BlockingIOError:
                    pass
            finally:
                process.kill()
                process.wait()

    def test_channel_filter_and_notice_format(self):
        contents = [PERSONAL + PERSONAL, GROUP, PERSONAL.replace("21", "210"),
                    PERSONAL.replace("user-mention", "silent user-mention") + GROUP,
                    f"<blockquote>{PERSONAL}</blockquote>", f"<code>{PERSONAL}</code>",
                    "plain text", GROUP + PERSONAL]
        events = [message_event(i, 810 + i, content) for i, content in enumerate(contents)]
        events.append(dict(message_event(len(events), 999), flags=[]))
        self.listen([(200, {"result": "success", "is_bot": True, "user_id": 21}),
                     (200, {"result": "success", "queue_id": "q", "last_event_id": -1}),
                     (200, {"result": "success", "events": events})])
        self.assertEqual(self.notices, [f"Zulip mention: {self.site}/#narrow/id/810",
                                       f"Zulip mention: {self.site}/#narrow/id/817"])

    def test_rate_limit_and_request_timeout_keep_queue_and_cursor(self):
        attempts = []

        def rate_limit():
            attempts.append(time.monotonic())
            return 429, {"retry-after": 2}

        def request_timeout():
            attempts.append(time.monotonic())
            return 408, {}

        self.listen([(200, {"is_bot": True, "user_id": 21}),
                     (200, {"queue_id": "same", "last_event_id": 14}),
                     rate_limit, request_timeout, (200, {"events": [message_event()]})])
        polls = [r[2] for r in self.server.seen if r[1].endswith("/events")]
        self.assertEqual(polls, [{"queue_id": "same", "last_event_id": "14"}] * 3 +
                         [{"queue_id": "same", "last_event_id": "20"}])
        self.assertGreaterEqual(attempts[1] - attempts[0], 1.9)
        self.assertEqual(self.notices, [f"Zulip mention: {self.site}/#narrow/id/631"])

    def test_channel_wide_mention_flags(self):
        self.server.feature_level = 371
        wildcard = "stream_wildcard_mentioned"
        events = [dict(message_event(i, 210 + i, GROUP), flags=flags) for i, flags in enumerate([
            [wildcard], ["mentioned", wildcard], [wildcard, "mentioned"], [wildcard], [wildcard],
            ["topic_wildcard_mentioned", "wildcard_mentioned"],
        ])]
        events[3]["message"]["sender_id"] = 21
        events[4]["message"]["type"] = "private"
        self.listen([(200, {"is_bot": True, "user_id": 21}),
                     (200, {"queue_id": "q", "events": events}), (200, {"messages": []})])
        self.assertEqual(self.notices, [f"Zulip mention: {self.site}/#narrow/id/{mid}"
                                        for mid in (210, 211, 212)])
        self.assertEqual([params["anchor"] for _, path, params, _ in self.server.seen
                          if path.endswith("/messages")], ["215"])

    def test_legacy_queue_requires_a_personal_mention(self):
        flags = ["mentioned", "stream_wildcard_mentioned"]
        events = [dict(message_event(1, 210, GROUP), flags=flags),
                  dict(message_event(2, 211, PERSONAL), flags=flags)]
        self.listen([(200, {"is_bot": True, "user_id": 21}),
                     (200, {"queue_id": "q", "last_event_id": -1}),
                     (200, {"events": events})])
        self.assertEqual(self.notices, [f"Zulip mention: {self.site}/#narrow/id/211"])

    def test_topic_history_retry_and_delivery_order(self):
        self.server.feature_level = 371
        events = [message_event(i, 100 + i) for i in range(8)]
        for event in events[1:7]:
            event["flags"] = []
        events[1]["message"]["type"] = "private"
        events[2]["message"]["sender_id"] = 21
        events[2]["flags"] = ["mentioned"]
        self.listen([(200, {"is_bot": True, "user_id": 21}),
                     (200, {"queue_id": "q", "events": events}), (503, {}),
                     (200, {"messages": [{"id": 90, "sender_id": 21}]}),
                     (200, {"messages": []}), (400, {"code": "BAD_NARROW"}),
                     (200, {"messages": [{"id": 90, "sender_id": 21}]})])
        base = self.site + "/#narrow/id/"
        self.assertEqual(self.notices, ["Zulip mention: " + base + "100",
                                       "Zulip topic reply: " + base + "103",
                                       "Zulip topic reply: " + base + "106",
                                       "Zulip mention: " + base + "107"])
        self.assertEqual(self.server.seen[2][:2], ("GET", "/api/v1/events"))
        self.assertEqual(self.server.seen[2][2], {"dont_block": "true", "event_types": '["message"]',
                                                 "apply_markdown": "true"})
        queries = [params for _, path, params, _ in self.server.seen if path.endswith("/messages")]
        self.assertEqual([params["anchor"] for params in queries], ["103", "103", "104", "105", "106"])
        for params in queries:
            self.assertEqual(json.loads(params["narrow"]),
                             [{"operator": "with", "operand": params["anchor"]},
                              {"operator": "sender", "operand": 21}])
            self.assertEqual((params["num_before"], params["num_after"], params["include_anchor"]),
                             ("1", "0", "false"))
        self.assertEqual(self.server.seen[-1][2]["last_event_id"], "7")

    def test_invalid_topic_history_stops_delivery(self):
        self.server.feature_level = 371
        event = dict(message_event(), flags=[])
        for response, error in [
            ((400, {"code": "OTHER"}), "HTTP 400"),
            ((200, {}), "incomplete"),
            ((200, {"messages": [{"id": 1, "sender_id": 42}]}), "invalid topic history"),
            ((200, {"messages": [{"id": 632, "sender_id": 21}]}), "invalid topic history"),
        ]:
            with self.subTest(response=response):
                self.server.actions.clear()
                self.assertIn(error, self.listen([(200, {"is_bot": True, "user_id": 21}),
                                                  (200, {"queue_id": "q", "events": [event]}),
                                                  response]))
                self.assertEqual(self.notices, [])

    def test_register_retry_expiry_and_replay(self):
        user = (200, {"result": "success", "is_bot": True, "user_id": 21})
        first = (200, {"result": "success", "queue_id": "queue-one", "last_event_id": 17})
        next_queue = (200, {"result": "success", "queue_id": "queue-two", "last_event_id": -1})
        accepted = message_event()
        filtered = message_event(21, 632, GROUP)
        self.listen([user, first,
                     (200, {"result": "success", "events": [{"id": 18, "type": "heartbeat"},
                                                           accepted, filtered]}),
                     (503, {}), (200, {"result": "success", "events": [accepted, message_event(21, 632)]}),
                     (400, {"code": "BAD_EVENT_QUEUE_ID"}), next_queue,
                     (400, {"code": "BAD_EVENT_QUEUE_ID"}), next_queue,
                     (200, {"result": "success", "events": [message_event(0, 810)]})])
        self.assertEqual(self.notices, [
            f"Zulip mention: {self.site}/#narrow/id/631",
            "Zulip mention listener lost its event queue. Check Zulip for missed messages.",
            f"Zulip mention: {self.site}/#narrow/id/810",
        ])
        seen = self.server.seen
        self.assertEqual(seen[0][:3], ("GET", "/api/v1/users/me", {}))
        registration = {k: json.loads(v) for k, v in seen[2][2].items()}
        self.assertEqual(registration, {"event_types": ["message"], "fetch_event_types": [],
                                       "apply_markdown": True, "narrow": [["is", "mentioned"]]})
        self.assertEqual([r[:2] for r in seen if r[1].endswith("register")],
                         [("POST", "/api/v1/register")] * 3)
        polls = [(r[2]["queue_id"], r[2]["last_event_id"]) for r in seen if r[1].endswith("events")]
        self.assertEqual(polls, [("queue-one", "17"), ("queue-one", "21"), ("queue-one", "21"),
                                 ("queue-one", "21"), ("queue-two", "-1"), ("queue-two", "-1"),
                                 ("queue-two", "0")])

    def test_separate_queue_losses_report_separate_gaps(self):
        register = (200, {"result": "success", "queue_id": "q", "last_event_id": -1})
        expired = (400, {"code": "BAD_EVENT_QUEUE_ID"})
        self.listen([(200, {"result": "success", "is_bot": True, "user_id": 21}),
                     register, expired, register, (200, {"result": "success", "events": []}),
                     expired, register])
        self.assertEqual(len(self.notices), 2)
        self.assertTrue(all("lost its event queue" in notice for notice in self.notices))

    def test_unusable_responses_stop(self):
        for response, reason in [((200, b"{"), "invalid JSON"),
                                 ((200, {"result": "error"}), "unsuccessful response"),
                                 ((400, {"code": "OTHER"}), "HTTP 400"),
                                 ((418, {"msg": TEST_KEY}), "HTTP 418")]:
            with self.subTest(response=response):
                self.assertIn(reason, self.listen([
                    (200, {"result": "success", "is_bot": True, "user_id": 21}),
                    (200, {"result": "success", "queue_id": "q", "last_event_id": -1}), response]))
                self.server.actions.clear()
                self.assertEqual(self.notices, [])

    def test_refuse_unchanged_or_reassigned_profile(self):
        def reassign():
            write_profile(self.path, self.site, email="other@example.com", key="new", ca=self.cert)
            return 401, {}
        for action, reason in [((401, {}), "Refresh enrollment"), (reassign, "different identity")]:
            with self.subTest(reason=reason):
                self.assertIn(reason, self.listen([action]))
                self.assertEqual(len(self.server.seen), 1)
                self.server.actions.clear()
                self.server.seen.clear()

    def test_interrupted_error_body_retries_same_queue(self):
        self.listen([(200, {"result": "success", "is_bot": True, "user_id": 21}),
                     (200, {"result": "success", "queue_id": "test", "last_event_id": 12}),
                     (400, None), (200, {"result": "success", "events": [message_event()]})])
        polls = [r[2] for r in self.server.seen if r[1].endswith("events")]
        self.assertEqual(polls[:2], [{"queue_id": "test", "last_event_id": "12"}] * 2)
        self.assertEqual(self.notices, [f"Zulip mention: {self.site}/#narrow/id/631"])

    def test_refresh_on_auth_failure_preserves_identity_and_cursor(self):
        def replace_key():
            write_profile(self.path, self.site, key=ROTATED_KEY, ca=self.cert)
            return 401, {}
        self.listen([(200, {"result": "success", "is_bot": True, "user_id": 21}),
                     (200, {"result": "success", "queue_id": "old", "last_event_id": 4}),
                     (200, {"result": "success", "events": [{"id": 8, "type": "heartbeat"}]}),
                     replace_key, (200, {"result": "success", "is_bot": True, "user_id": 21}),
                     (200, {"result": "success", "events": [message_event()]})])
        requests = self.server.seen
        self.assertEqual(requests[4][2], {"queue_id": "old", "last_event_id": "8"})
        self.assertEqual(requests[4][2], requests[6][2])
        header = "Basic " + base64.b64encode(f"test@example.com:{ROTATED_KEY}".encode()).decode()
        self.assertEqual(requests[5][1:], ("/api/v1/users/me", {}, header))
        self.assertEqual(requests[6][3], header)
        self.assertEqual(self.notices, [f"Zulip mention: {self.site}/#narrow/id/631"])

    def test_refuse_rotated_identity(self):
        def replace_user():
            write_profile(self.path, self.site, key=ROTATED_KEY, ca=self.cert)
            return 401, {}
        reason = self.listen([(200, {"result": "success", "is_bot": True, "user_id": 21}),
                              (200, {"result": "success", "queue_id": "old", "last_event_id": 4}),
                              replace_user, (200, {"result": "success", "is_bot": True, "user_id": 22})])
        self.assertIn("another user", reason)
        self.assertEqual(self.notices, [])
        self.assertEqual(len(self.server.seen), 5)

    def test_human_profile_does_not_register(self):
        reason = self.listen([(200, {"result": "success", "is_bot": False, "user_id": 21})])
        self.assertIn("session bot", reason)
        self.assertEqual(len(self.server.seen), 1)

    def test_refuse_plaintext_before_sending_credentials(self):
        plaintext = start_server(self.addCleanup)
        write_profile(self.path, plaintext.site)
        self.assertIn("HTTPS", self.listen([]))
        self.assertEqual(plaintext.seen, [])
        self.assertEqual(self.notices, [])

    def test_untrusted_certificate(self):
        write_profile(self.path, self.site)
        self.assertIn("certificate verification", self.listen([]))
        self.assertEqual(self.server.seen, [])

    def test_certificate_must_match_host(self):
        write_profile(self.path, self.site.replace("localhost", "127.0.0.1"), ca=self.cert)
        self.assertIn("certificate verification", self.listen([]))
        self.assertEqual(self.server.seen, [])

    def test_permanent_error_stops_after_headers(self):
        release_body = threading.Event()
        self.server.actions = [(403, release_body)]
        try:
            result = subprocess.run([EXECUTABLE, "--profile", self.path], capture_output=True,
                                    text=True, timeout=4)
            self.assertEqual(result.returncode, 1)
            self.assertIn("HTTP 403", result.stderr)
        finally:
            release_body.set()

    def test_status_only_errors_ignore_incomplete_bodies(self):
        for status, expected in [(400, "HTTP 400"), (401, "authentication")]:
            with self.subTest(status=status):
                self.server.actions.clear()
                self.server.seen.clear()
                reason = self.listen([(status, None)])
                self.assertIn(expected, reason)
                self.assertEqual(len(self.server.seen), 1)

    def test_profile_accepts_universal_newlines_and_rejects_invalid_utf8(self):
        original = self.path.read_bytes()
        self.path.write_bytes(original.replace(b"\n", b"\r"))
        self.assertIn("HTTP 418", self.listen([]))
        self.server.seen.clear()
        self.path.write_bytes(original + b"# invalid byte: \xff\n")
        self.assertIn("profile", self.listen([]))
        self.assertEqual(self.server.seen, [])

    def test_failed_notice_write_stops_before_the_next_poll(self):
        self.server.actions = [(200, {"is_bot": True, "user_id": 21}),
                               (200, {"queue_id": "q", "last_event_id": -1}),
                               (200, {"events": [message_event()]})]
        with open("/dev/full", "wb", buffering=0) as full:
            result = subprocess.run([EXECUTABLE, "--profile", self.path], stdout=full,
                                    stderr=subprocess.PIPE, timeout=6)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.server.seen), 4)

    def test_default_ca_file_from_environment(self):
        write_profile(self.path, self.site)
        env = dict(os.environ, SSL_CERT_FILE=str(self.cert))
        result = subprocess.run([EXECUTABLE, "--profile", self.path], env=env,
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertIn("HTTP 418", result.stderr)
        self.assertEqual(len(self.server.seen), 1)

    def test_explicit_profile_reads_from_a_pipe(self):
        reader, writer = os.pipe()
        try:
            with os.fdopen(writer, "wb") as stream:
                stream.write(self.path.read_bytes())
            result = subprocess.run([EXECUTABLE, "--profile", f"/dev/fd/{reader}"],
                                    pass_fds=(reader,), capture_output=True, text=True, timeout=5)
            self.assertIn("HTTP 418", result.stderr)
            self.assertEqual(len(self.server.seen), 1)
        finally:
            os.close(reader)

    def test_explicit_profile_resolves_symlinks_before_parent_components(self):
        leaf = self.folder / "actual" / "leaf"
        leaf.mkdir(parents=True)
        link = self.folder / "alias"
        link.symlink_to(leaf, target_is_directory=True)
        write_profile(leaf.parent / "profile", self.site, ca=self.cert)
        self.path = link / ".." / "profile"
        self.assertIn("HTTP 418", self.listen([]))
        self.assertEqual(len(self.server.seen), 1)

    def test_ctrl_c_stops_the_listener(self):
        self.server.actions = [(503, {})]
        with subprocess.Popen([EXECUTABLE, "--profile", self.path], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as child:
            try:
                self.assertTrue(select.select([child.stderr], [], [], 5)[0])
                self.assertIn(b"Retrying", child.stderr.readline())
                child.send_signal(signal.SIGINT)
                stdout, _ = child.communicate(timeout=3)
                self.assertEqual(child.returncode, 0)
                self.assertEqual(stdout, b"")
            finally:
                child.kill()

    def test_cli_help_and_missing_option_value(self):
        result = subprocess.run([EXECUTABLE, "--claude", "--help"], capture_output=True, text=True, timeout=3)
        self.assertEqual(result.returncode, 0)
        for option in ("--profile", "--claude", "--codex", "diagnostic"):
            self.assertIn(option, result.stdout)
        result = subprocess.run([EXECUTABLE, "--codex", "--claude"], capture_output=True, timeout=3)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b"")

    def test_refused_connection_reconnects(self):
        with socket.socket() as endpoint:
            endpoint.bind(("127.0.0.1", 0))
            write_profile(self.path, f"https://localhost:{endpoint.getsockname()[1]}", ca=self.cert)
            with subprocess.Popen([EXECUTABLE, "--profile", self.path], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as child:
                try:
                    self.assertTrue(select.select([child.stderr], [], [], 5)[0])
                    self.assertIn(b"Retrying", child.stderr.readline())
                    endpoint.listen()
                    endpoint.settimeout(5)
                    connection, _ = endpoint.accept()
                    connection.close()
                finally:
                    child.kill()

    def test_session_exits_during_connection_backoff(self):
        home = self.folder / "refused-test"
        digest = hashlib.sha256(b"claude:refused").hexdigest()
        path = home / ".config/pony-zulip/sessions" / digest / "zuliprc"
        path.parent.mkdir(parents=True)
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            write_profile(path, f"https://localhost:{closed.getsockname()[1]}", ca=self.cert)
            env = {"HOME": str(home), "PATH": os.environ["PATH"], "CLAUDE_CODE_SESSION_ID": "refused"}
            with subprocess.Popen([EXECUTABLE, "--claude"], env=env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as child:
                try:
                    self.assertTrue(select.select([child.stderr], [], [], 5)[0], "no retry diagnostic")
                    self.assertIn(b"Retrying", child.stderr.readline())
                    child.stdout.close()
                    self.assertEqual(child.wait(3), 0)
                finally:
                    child.kill()
