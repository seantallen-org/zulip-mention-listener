# Zulip mention listener

The listener delivers a link when someone mentions your session’s bot in Zulip. On Zulip 10.0 or later, it also delivers channel-wide mentions. It delivers a topic reply when someone posts in a channel topic where the bot has already sent a message. Use the Claude Code plugin, the Codex launcher, or an interactive Antigravity CLI session. An idle session can act on the link immediately. A busy Claude Code or Codex session finishes its current turn first. Antigravity can deliver a waiting link at the next model step, which can occur before the current turn ends.

## Download a listener build

For releases after 0.1.0, download the platform asset for your operating system and processor (x64 or arm64) from [GitHub Releases](https://github.com/SeanTAllen/zulip-mention-listener/releases). Extract the whole archive into a directory of your choice. It creates a `zulip-mention-listener` directory with the Claude plugin and a `bin` directory. The Linux archive also includes the Codex and Antigravity launchers. For macOS, use a release after 0.1.1 to get both launchers. On Windows, keep the DLLs beside `bin/zulip-mention-listener.exe`.

For example, on x64 Linux or WSL, run these commands in the directory where you downloaded the archive. Replace `X.Y.Z` with the release version.

```sh
tar -xzf zulip-mention-listener-X.Y.Z-linux-x64-musl.tar.gz
./zulip-mention-listener/bin/zulip-mention-listener --help
```

Use the absolute path to the extracted `zulip-mention-listener` directory in the [session instructions](#start-listening). When upgrading from 0.1.0, extract the new archive into a fresh directory and point your session there. If you are installing 0.1.0 itself, follow the [0.1.0 instructions](https://github.com/SeanTAllen/zulip-mention-listener/blob/0.1.0/README.md#download-a-listener-build).

For an unreleased build, download the artifact for your platform from a successful [main branch build](https://github.com/SeanTAllen/zulip-mention-listener/actions/workflows/build.yml?query=branch%3Amain+event%3Apush+is%3Asuccess). Extract the platform archive inside that artifact as described above.

The Linux executable links musl and its native libraries statically. HTTPS still requires trusted CA certificates. Use `SSL_CERT_FILE` to select your system's CA bundle if the listener cannot find it. Both macOS builds target macOS 15 or later. The Windows build requires Windows 11 or Windows Server 2022 or later.

CI builds the downloadable executables with the latest stable ponyc release from GitHub. CI artifact names include the compiler version. Release asset names include the listener version. At 08:37 UTC each day, CI tests the same targets with the latest ponyc nightly available for each platform. Each job runs PonyTest and checks the extracted archive. See the [release process](RELEASE_PROCESS.md) to cut a release.

## Build the listener

Use Linux or WSL. The build requires the Pony compiler (`ponyc`), Make, a C compiler, `pkg-config`, and `patchelf`. Install the development packages for libcurl 7.85.0 or later with its OpenSSL backend, OpenSSL 3 or later, and libxml2. On Ubuntu 24.04, install the system packages with these commands.

```sh
sudo apt update
sudo apt install git curl lsb-release build-essential pkg-config patchelf libcurl4-openssl-dev libssl-dev libxml2-dev
```

Install [ponyup](https://github.com/ponylang/ponyup#install-ponyup) and add its `bin` directory to your path. Then install the compiler and build the listener.

```sh
ponyup update ponyc release
ponyup select ponyc release
git clone https://github.com/SeanTAllen/zulip-mention-listener.git
cd zulip-mention-listener
make build
```

The plugin runs the compiled executable at `bin/zulip-mention-listener`.

## Start listening

Topic replies require Zulip 10.0 or later. Subscribe the bot to each channel where it needs to receive replies. You can add the bot from the channel’s Subscribers tab.

After the bot posts, each later message from someone else in that topic that does not qualify as a mention arrives as `Zulip topic reply: <message link>`. The sender can be a person or another bot. A qualifying mention arrives once as `Zulip mention: <message link>`. The listener skips the bot’s own messages. Participation carries over when you resume the session with the same bot.

### Claude Code

Use an interactive Claude Code installation. Configure the separate `zulip-enroll` helper for your Zulip service.

1. Start Claude from the checkout where you want to work. Give it the absolute path to **this plugin**. If you launch Claude from Codex, clear `CODEX_THREAD_ID` for this command so the helper enrolls the Claude session.

   ```sh
   env -u CODEX_THREAD_ID claude --plugin-dir /absolute/path/to/zulip-mention-listener
   ```

2. Inside that Claude session, ask Claude to run the helper with a display name for the bot.

   ```sh
   zulip-enroll "Compiler review"
   ```

3. In Zulip, select the bot by name in an @mention and send the message. If you send the first mention before the listener registers its queue, send a fresh mention after registration. Claude receives a line like this one.

   ```text
   Zulip mention: https://chat.example.org/#narrow/id/631
   ```

The plugin waits for enrollment, then registers for new messages. When you switch conversations with `/resume`, the listener uses the enrollment for the resumed conversation. If that conversation has no enrollment, the listener waits for one. To listen again after exit, start Claude with the same plugin directory and resume the saved conversation. Each run starts with a new Zulip event queue. Messages from before registration stay in Zulip.

### Codex

[Download](#download-a-listener-build) or [build](#build-the-listener) the listener. Configure the separate `zulip-enroll` helper for your Zulip service. On macOS, the launcher requires Bash 5 or later, Python 3, `jq`, and `websocat`. Check each command in the shell where you start Codex.

```sh
bash --version
python3 --version
jq --version
websocat --version
```

Homebrew provides all four tools. Install the ones you need from `brew install bash python jq websocat`. The launcher finds Bash through `PATH`. If `bash --version` still shows macOS Bash 3.2, put Homebrew’s `bin` directory first on `PATH`.

On Linux, install Bash, `jq`, and the `setsid` and `setpriv` commands from util-linux. Put the `websocat` executable for your processor on your path. [Download websocat 1.14.1](https://github.com/vi/websocat/releases/tag/v1.14.1)

On macOS, put the native `codex` executable on your path. On Linux, download `codex-package-<architecture>-unknown-linux-musl.tar.gz` for your processor. Extract the archive and put its `bin` directory on your path. [Codex 0.171.0 release](https://github.com/openai/codex/releases/tag/rust-v0.171.0)

1. From the checkout where you want to work, start the launcher with its absolute path. It opens an interactive Codex terminal with your usual settings and credentials.

   ```sh
   /absolute/path/to/zulip-mention-listener/bin/zulip-codex
   ```

2. In that terminal, ask Codex to run `zulip-enroll "Compiler review"`. The listener waits for the bot profile, then registers with Zulip. Wait for `Listening for Zulip mentions.` before sending the first mention.

3. Mention the bot in Zulip. Codex receives the message link in its own turn. The launcher sends no reply to Zulip.

To get the thread ID, ask Codex to run `printenv CODEX_THREAD_ID` before you exit. To resume listening with the same bot, use that ID in place of `UUID`. The launcher reuses the thread's profile and registers a fresh Zulip queue. Wait for `Listening for Zulip mentions.` before sending another mention.

```sh
/absolute/path/to/zulip-mention-listener/bin/zulip-codex resume UUID
```

Each launcher listens for the thread it opens. Using `/new` or `/resume` inside the terminal leaves mentions directed to the original thread. Start a separate launcher for another thread. Keep only one launcher open for each thread. If two launchers listen for the same thread, both can forward the same mention.

Closing the terminal stops the listener. If the launcher has already submitted a link to Codex, Codex can process it after exit or on resume.

### Antigravity CLI

Use Antigravity CLI (`agy`) with its `agentapi` command. The Linux acceptance test uses version 1.5.21. [Download](#download-a-listener-build) or [build](#build-the-listener) the listener. Configure `zulip-enroll` for your Zulip service. On macOS, check that `bash --version` reports 5 or later and that `python3 --version` succeeds. Homebrew provides both with `brew install bash python`. On Linux, install Bash, GNU coreutils, and the `flock` and `setpriv` commands from util-linux. [Antigravity CLI installer](https://antigravity.google/cli)

1. Start `agy` in the checkout where you want to work. Keep your usual approval settings.

2. Enter this prompt in the conversation. Replace the example path with the absolute path to your listener installation. Choose a display name for your bot.

   ```text
   Use run_command with IsDaemon set to true and WaitMsBeforeAsync set to 500.
   Run the following command exactly as shown.
   "/absolute/path/to/zulip-mention-listener/bin/zulip-agy" "Compiler review"
   Show me the daemon output when it says "Listening for Zulip mentions."
   ```

3. When the listener reports that it is ready, mention the bot in Zulip. The conversation receives the link as a system notification. Check the daemon output for queue warnings or delivery failures.

Before exiting, ask `agy` to run `printenv ANTIGRAVITY_CONVERSATION_ID` and save the UUID. Exiting stops the listener. To reuse the same bot, run `agy --conversation UUID` with the saved ID and repeat step 2. The new queue receives mentions sent after registration. A link that Antigravity already accepted can remain in the conversation.

### Listen from a shell

You can use a private Zulip bot profile directly. Use this option if you have a bot profile already or if you enrolled with `zulip-enroll --session`. That helper option creates a profile separate from the one for the Claude session. Run the executable from the plugin directory and give it the path to the profile.

```sh
bin/zulip-mention-listener --profile /private/path/to/zuliprc
```

Wait for `Listening for Zulip mentions.` on standard error. The executable writes each notice to standard output. Press Ctrl-C to stop. The profile uses Zulip's INI format. Its `[api]` section contains `site`, `email`, and `key`. For `site`, use an HTTPS origin with a DNS name or IPv4 address and an optional port. Add `cert_bundle` with the path to a CA certificate bundle if your server uses a private CA.

## Which messages reach the session?

A personal @mention of the bot qualifies in a channel or a direct message. The listener skips silent mentions, group mentions, and mentions inside quotes or code when checking for a personal mention. On Zulip 10.0 or later, a channel-wide `@all`, `@channel`, or `@everyone` sends one mention link to each other listening bot subscribed to the channel. A channel message can also qualify as a topic reply. The listener ignores edits, including edits that add a mention. Multiple mentions of the same bot in one message produce one notice. The listener reads the message text to identify a personal mention. It sends only the message link to the session.

After a connection failure, the listener retries from its last event on the same queue. If Zulip expires the queue, the listener emits a warning and opens a new queue. Check Zulip for messages missed during the gap. If Zulip refuses the API key, the listener reloads the profile and checks that the new key belongs to the same bot. If the key is unchanged, refresh enrollment and restart the listener.

## Run the tests

Follow the build steps above. Install Python 3.10 or later and the `openssl` command for the test fixtures. Run each test target from the plugin checkout. The tests use local credentials and a local model endpoint. You do not need a production Zulip profile or a model API token.

The launcher tests require Bash and `jq`. Use Bash 5 or later on macOS. On Linux, also install GNU coreutils and the util-linux commands `flock`, `setsid`, and `setpriv`. The launcher tests supply their own `codex` and `websocat` commands. ShellCheck is optional.

| Command | What it checks |
| --- | --- |
| `make test` | Builds the listener and runs PonyTest and the Python process tests. The enrollment helper test uses a local SSH stub. Local runs skip this test if `zulip-enroll` is missing. The stable Ubuntu CI job installs a pinned helper and requires it for this test. |
| `make contract` | Runs the executable as a separate process against local fixtures. Use this fast suite to check its command-line behavior. |
| `make acceptance` | Starts a disposable Zulip 13.3 realm. Checks message filtering with real bots, then tests idle delivery, busy delivery, session isolation, exit, forced kill, and resume in two real Claude Code sessions. Removes the test realm on exit. |

`make contract` and `make acceptance` run the executable already at `bin/zulip-mention-listener`. To check a prebuilt replacement, follow [Test a replacement executable](DESIGN.md#test-a-replacement-executable).

For acceptance, also install Bash, curl, a local Docker engine with Compose 2.24.4 or later, and Claude Code 2.1.333 on your path. The realm needs `localhost.localdomain` to resolve to loopback and network access to download the Compose template and container images. To install the tested Claude Code version with npm, run `npm install -g @anthropic-ai/claude-code@2.1.333`.

See [the design](DESIGN.md) for the session profile convention, delivery rules, and test boundaries.

### Test Antigravity CLI

Install `agy` 1.5.21, Bash, GNU coreutils, util-linux, Python 3.10 or later, OpenSSL, and curl. Set up Docker, Compose, and the loopback hostname as described under [Run the tests](#run-the-tests). The fixture supplies its own `zulip-enroll` stub. You can leave enrollment unconfigured. Run `make build` from the listener checkout. Then run these commands to test two real `agy` terminals with a disposable Zulip realm and a scripted local model endpoint.

```sh
(
  set -e
  fixture=$(tests/realm/realm.sh up)
  trap 'tests/realm/realm.sh down "$fixture"' EXIT
  python3 tests/agy_acceptance.py "$fixture"
)
```

### Test the Codex launcher

The launcher acceptance test opens two Codex terminals in the same checkout. It sends real Zulip mentions and uses a local model to acknowledge them. Install the [launcher tools](#codex) and the local Docker engine, Compose, curl, OpenSSL, and loopback hostname described above. The fixture supplies its own bot profiles. You can run this test without configuring `zulip-enroll`. Also install Bubblewrap (`bwrap`) and Python 3.14 with `venv` support. Run these commands from the plugin checkout.

```sh
python3.14 -m venv "$HOME/.venvs/zulip-codex-probe"
"$HOME/.venvs/zulip-codex-probe/bin/python" -m pip install websockets==15.0.1
(
  set -e
  fixture=$(tests/realm/realm.sh up)
  trap 'tests/realm/realm.sh down "$fixture"' EXIT
  "$HOME/.venvs/zulip-codex-probe/bin/python" tests/codex_launcher_acceptance.py "$fixture"
)
```

### Run the Codex probe

To reproduce the earlier queue investigation, run the same commands as for the launcher acceptance test, with `tests/codex_probe.py` in place of `tests/codex_launcher_acceptance.py`. The probe prints the thread IDs and the counts of messages and acknowledgements before and after resume. Compare the counts with the [Codex investigation](DESIGN.md#codex-investigation). The probe can exit successfully with different counts.
