# How a mention reaches a session

The executable starts in `cmd/`. The Pony code in `listener/` reads the profile, manages the Zulip queue, and checks each event for a mention or a topic reply. The C code in `native/` calls libcurl for HTTPS requests and passes HTML start and end tags from the libxml2 SAX parser to Pony. A separate thread in the C code detects when the monitor's output pipe closes during a blocking call.

## Session and profile

Claude Code starts one monitor per interactive Claude process from [the monitor configuration](monitors/monitors.json). The monitor runs `bin/zulip-mention-listener --claude`. The plugin’s session hooks record the active conversation for that process. The monitor discards its pending request and registers a fresh queue when the active conversation changes. The enrollment helper and the listener independently locate the same profile. Both take the SHA-256 digest of the UTF-8 string `claude:<session-id>` and use its lowercase hexadecimal form in the path below.

```text
~/.config/pony-zulip/sessions/<digest>/zuliprc
```

The session ID comes from `CLAUDE_CODE_SESSION_ID`. Two Claude sessions in the same checkout can therefore use different bots. The monitor waits for the file if Claude starts before enrollment. Closing the monitor's output pipe ends the listener, including while it waits for enrollment or a Zulip event.

The executable also accepts `--profile PATH` for immediate use with a bot profile. With `--codex THREAD_ID`, it waits for the profile with the digest of `codex:<thread-id>`. It prints notices to its caller. Both the Codex launcher and the diagnostic probe use this mode.

### Codex launcher

`bin/zulip-codex` starts a private Codex app server for each terminal. The server uses the caller's Codex home. The launcher connects the stock Codex terminal to the server through a Unix socket in a private directory. Two terminals can use the same checkout and Codex settings while listening for different bots.

A worker subscribes to the server's thread events before the terminal starts. For a new session, the worker takes the ID from the first user thread the terminal creates. For `resume UUID`, it waits for the server to report the requested thread as idle or active. It then starts the listener for that ID. The worker keeps the same ID for the life of the terminal.

The worker submits each notice to the selected thread over the private Unix socket. It uses `thread/queue/add`, the same request as `codex queue`. It passes the notice to `jq` on standard input to keep the link out of process arguments. The worker waits for a reply before submitting the next notice. If the server rejects a request or the reply times out, the worker stops forwarding without retrying. It reports forwarding failures and listener warnings on standard error. The server stays available to the terminal if forwarding stops.

The worker receives a signal when the terminal process exits, including after a forced kill. It sends `SIGTERM` to its private process group to stop the listener and server. The worker gives its jobs a bounded time to exit. It removes the launcher directory and sends `SIGKILL` to any remaining processes in the group. If Codex itself requires `SIGKILL`, an inactive socket and lock can remain in its per-user daemon directory. Zulip messages sent while the listener is down stay in Zulip. Codex can process a notice it already accepted after the terminal exits or when the user resumes the thread.

### Antigravity CLI

Antigravity starts `bin/zulip-agy` as a daemon through its `run_command` tool. The daemon takes a lock for the conversation before it runs `zulip-enroll --session "antigravity:<conversation UUID>"`. This prevents a second daemon from enrolling or listening for the same conversation at the same time. The helper returns the private profile path. The daemon passes that path to the listener with `--profile`.

For each notice, the daemon calls `agentapi send-message` with its own conversation ID and the notice. The command uses the credentials that Antigravity supplies to `run_command`. Antigravity delivers the notice as a system notification. The URL appears briefly in local process arguments. The daemon reports queue warnings in its output. If it cannot confirm delivery, it reports the failure and stops.

Antigravity can deliver a waiting notice at the next model step in the same turn. The acceptance test holds a model response open while the other conversation acknowledges its own mention. When the test releases the response, the model calls a tool. Antigravity includes the waiting mention with the tool result. [Test Antigravity CLI](README.md#test-antigravity-cli)

Exiting the terminal stops the listener. A notice that Antigravity already accepted can remain in the conversation. Resuming the conversation and starting the daemon again opens a new queue for the same bot.

## Event queue

The listener fetches `GET /api/v1/users/me` to confirm the profile belongs to a bot and get its numeric user ID. It verifies the HTTPS certificate and refuses redirects. It checks the feature level at `GET /api/v1/server_settings`. On Zulip 10.0 or later it registers a queue with a nonblocking `GET /api/v1/events` and processes any events returned at registration. This registration method bypasses the bot’s default event channel, which could otherwise exclude personal mentions in direct messages or other channels. The queue receives new messages with rendered content across the bot’s subscriptions. On earlier servers it registers the original mention-only queue with `POST /api/v1/register`. The listener uses the queue ID and event cursor to poll `GET /api/v1/events`.

Zulip's mention flags also cover messages that should produce no personal notice. For a personal mention, the listener requires the `mentioned` flag and a rendered `span` with the `user-mention` class and the bot's exact `data-user-id`. It excludes silent mentions and descendants of `blockquote`, `pre`, and `code`. One matching span is enough. The listener constructs the link from the profile's site and the numeric message ID. It flushes one notice line to standard output.

The listener skips messages from the bot itself. On Zulip 10.0 or later, a channel message with the recipient flag `stream_wildcard_mentioned` produces one mention notice. For each remaining channel message without a qualifying mention, it checks for an earlier post by the bot. It calls `GET /api/v1/messages` with the bot's numeric sender ID and the `with` filter for the new message ID. Zulip resolves that ID to its current conversation. The query requests one message before the new message ID and excludes the new message. A match produces one topic reply notice. The listener skips the notice if the message has been deleted or the bot has lost access. It retains the rest of the event batch while a lookup is pending.

Claude Code consumes each notice as a monitor event. An idle session can start a turn. If a turn is active, Claude queues the event until the turn ends. In the acceptance test, a local model echoes the link from the event. The test checks both sessions' transcripts to confirm which session processed the link and when. In a separate hosted-model run, Claude Code 2.1.333 replied with the exact link without a tool call.

## Interrupted delivery

The listener advances the event cursor after each event, including events it filters out. It skips event IDs at or below the cursor. A temporary connection or server failure triggers a retry on the same queue with the same cursor. Retry delays start at one second and double to 30 seconds. A longer retry interval from Zulip takes precedence.

If Zulip rejects an expired queue, the listener emits a warning and registers again. It suppresses repeated gap warnings until a poll succeeds. A new queue can miss messages from the gap. The listener keeps the queue and cursor only in memory, so starting a new process also starts a new queue.

If Zulip returns HTTP 401, the listener reads the profile again. The site and bot email must match, and the key must change. Before the next poll, the listener checks that the new key identifies the original bot user ID. A successful refresh preserves the queue and cursor. A fatal error goes to standard error. In either session mode the listener also writes the error to standard output so the session can report it.

## Test boundaries

`make test` builds the listener and runs its PonyTest suite. It also runs the Python process tests against the compiled executable. When the enrollment helper is installed, a separate test checks that the helper and listener use the same profile paths.

Use `make contract` to check the executable's command-line behavior against local fixtures. Both `make contract` and `make acceptance` use the executable already in the checkout.

Use `make acceptance` to test behavior that requires a real server or terminal client. The realm test sends direct and channel messages. It compares each emitted link with the expected URL. It then uses the recipient bot's credentials to fetch the message by ID through the Zulip API. The Claude test starts two sessions in one checkout, enrolls one after startup, and holds each busy in turn. It checks that the other session still receives a mention. After a clean exit and a forced kill, it resumes both sessions. It checks that each receives fresh mentions, that neither receives mentions sent during its absence, and that the killed session does not replay its pending mention. See [the test commands](README.md#run-the-tests).

### Test a replacement executable

Set `candidate` to the absolute path of your prebuilt executable. These commands install it in a temporary checkout, run both suites against it, and remove the checkout on exit.

```sh
(
  set -e
  candidate=/absolute/path/to/your/zulip-mention-listener
  checkout=$(mktemp -d)
  trap 'rm -rf -- "$checkout"' EXIT
  git clone https://github.com/SeanTAllen/zulip-mention-listener.git "$checkout"
  cd "$checkout"
  install -D -m 755 "$candidate" bin/zulip-mention-listener
  make contract
  make acceptance
)
```

## Codex investigation

Before adding the launcher, we tested what happens to a notice that Codex 0.171.0 accepts through `codex queue --thread THREAD_ID --message NOTICE`. The thread could process the notice after its terminal closed. The launcher permits that behavior.

The probe sends a mention to a bot in a disposable Zulip realm. It submits the link from the listener to the bot's Codex thread. A local model echoes the link so the probe can count the notice and its acknowledgement in the transcript. See the [hosted transcript check](https://github.com/SeanTAllen/zulip-mention-listener/actions/runs/46772368664). To reproduce the results, [run the Codex probe](README.md#run-the-codex-probe).

### Ordinary Codex terminal

The idle thread acknowledged its notice within five seconds. The probe killed the terminal with `SIGKILL` and sent another mention. The thread acknowledged the second notice before manual resume. The startup and resume hooks reported the same thread ID as the transcript.

### Two terminals on a private app server

The probe started two `codex --remote` terminals in the same checkout. It connected both to one private app server. Each terminal had its own thread and bot.

**While both terminals were open.** After the probe read an idle state, it started a human turn and held the model response open. It then sent a mention to each bot. The idle thread acknowledged its notice while the other thread was busy. The busy thread processed its notice in a separate turn after the human turn ended. The probe repeated the check with the roles reversed. Each notice and its acknowledgement appeared once in the intended thread.

**After both terminals closed.** The probe queued a notice behind a human turn in each thread. It closed one terminal with `/exit` (status 0) and killed the other with `SIGKILL`. With both terminals closed, it sent a new mention to each bot and released the two model responses. Each thread processed both its pending notice and its new notice once before either terminal resumed.

**Queued human input.** Before the kill, the probe entered a human prompt with Tab. Codex displayed it in the terminal's queue preview. The server queue did not contain the prompt before the kill. The prompt never appeared in either transcript through the check after resume. A second human prompt submitted with `codex queue` appeared once in the transcript before resume.

**After manual resume.** Both terminals reattached to their original threads without a second `SessionStart` hook. Each thread acknowledged a human prompt and its own fresh notice. Each fresh notice appeared once. After resume, each transcript still contained one copy of the notice pending at close and one copy of the notice sent after close.

Codex stores input from `codex queue` in a queue for the thread. The terminal keeps unsent keyboard input in its own queue. See the [server queue implementation](https://github.com/openai/codex/blob/rust-v0.171.0/codex-rs/ext/queue/src/service.rs) and the [terminal input queue](https://github.com/openai/codex/blob/rust-v0.171.0/codex-rs/tui/src/chatwidget/input_flow.rs#L175-L237).

### Delivery restricted to an open terminal

The investigation also tested a stricter requirement. To restrict delivery to an open terminal, Codex would have to check that the intended terminal is still attached when the notice starts a turn. If the terminal closes first, Codex would have to expire only the notice and preserve queued human input. The tested interfaces lack an operation that enforces these conditions together.

An earlier experiment tagged notices with queue metadata. Deleting a tagged notice preserved a queued human prompt. When the notice came first, Codex began processing it before the resume hook could delete it. Monitoring the terminal process has the same timing problem. Codex can dispatch the notice between the terminal's exit and the monitor's deletion request.

Checking for an idle thread before calling `turn/start` also leaves a gap. In an earlier experiment, a human started a turn in that gap. Codex then added the notice to the human turn. See the [turn submission code](https://github.com/openai/codex/blob/rust-v0.171.0/codex-rs/app-server/src/request_processors/turn_processor.rs#L722-L764).

In an earlier run without the managed daemon, the probe bypassed hook trust checks. A mention sent after exit first appeared on manual resume. In a separate shared-server run with hosted GPT-6.2 Sol, the model replied with the exact Zulip link.
