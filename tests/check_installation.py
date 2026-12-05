import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile


def check(shell, archive):
    tests = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory(prefix="listener installation ") as destination:
        shutil.unpack_archive(archive, destination)
        root = Path(destination) / "zulip-mention-listener"
        manifest = json.loads((root / ".claude-plugin/plugin.json").read_text())
        assert manifest == json.loads((tests.parent / ".claude-plugin/plugin.json").read_text())
        assert (root / "LICENSE").read_bytes() == (tests.parent / "LICENSE").read_bytes()

        env = dict(os.environ, ZML_TEST_INSTALLATION=str(root), CLAUDE_PLUGIN_ROOT=root.as_posix())
        env.pop("CLAUDE_CODE_SESSION_ID", None)
        env.pop("CODEX_THREAD_ID", None)
        monitor, = json.loads((root / "monitors/monitors.json").read_text())
        if os.name == "nt":
            assert "${CLAUDE_PLUGIN_ROOT}/bin/zulip-mention-listener.exe" in shlex.split(monitor["command"])
        result = subprocess.run([shell, "-c", monitor["command"]], cwd=destination, env=env,
                                capture_output=True, text=True, timeout=15)
        assert result.returncode == 1 and "session ID" in result.stdout, (result.stdout, result.stderr)

        hook_env = dict(env, HOME=destination, USERPROFILE=destination,
                        CLAUDE_PID=str(os.getpid()), CLAUDE_CODE_SESSION_ID="installation-check")
        hooks = json.loads((root / "hooks/hooks.json").read_text())["hooks"]
        for event in ("SessionStart", "SessionEnd"):
            for group in hooks[event]:
                for hook in group["hooks"]:
                    subprocess.run([shell, "-c", hook["command"]], cwd=destination,
                                   env=hook_env, check=True, timeout=10)

        if sys.platform.startswith("linux"):
            command = [sys.executable, "-m", "unittest", "discover", "-s", str(tests), "-v"]
        else:
            command = [sys.executable, str(tests / "check_package.py")]
        subprocess.run(command, cwd=destination, env=env, check=True)
        if sys.platform == "darwin":
            subprocess.run([sys.executable, "-m", "unittest", "-v", "test_codex_launcher", "test_agy"],
                           cwd=tests, env=env, check=True)


if __name__ == "__main__":
    shell, archive = sys.argv[1:]
    check(shell, archive)
