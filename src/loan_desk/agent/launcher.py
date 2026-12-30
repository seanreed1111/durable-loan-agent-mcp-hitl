"""Starts the Claude Code CLI that ships inside the Agent SDK, without what is in your shell.

The SDK gives the CLI everything in the shell's environment. Dozens of variables there can change
where requests go and who pays: other providers, tokens, proxies, plugins, telemetry. A list of the
ones to remove would be out of date with the next release. So the SDK starts this small script
instead, which removes every variable that isn't on a list of the ones to keep.
"""

import shlex
from collections.abc import Iterable
from pathlib import Path

import claude_agent_sdk

BUNDLED_CLI = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"

# Settings that a company puts on a computer for every use of Claude Code there. They win over
# everything that a program sets, so they could send the agent's requests somewhere else. The third
# is where Windows keeps them, which Claude Code can follow in WSL too. It can also read them from
# the Windows registry, which nothing here looks at.
MANAGED_SETTINGS = (
    Path("/etc/claude-code"),
    Path("/Library/Application Support/ClaudeCode"),
    Path("/mnt/c/Program Files/ClaudeCode"),
    Path("/Library/Managed Preferences/com.anthropic.claudecode.plist"),
)

_FROM_THE_SHELL = ("PATH", "USER", "LANG", "LC_ALL", "TMPDIR")
_FROM_THE_SDK = (
    "PWD",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_AGENT_SDK_VERSION",
    "CLAUDE_CODE_SDK_READS_SESSION_STATE",
)

_SCRIPT = """\
#!/bin/sh
for name in $(env | LC_ALL=C sed -n 's/^\\([A-Za-z_][A-Za-z0-9_]*\\)=.*/\\1/p'); do
  case ' {kept} ' in
    *" $name "*) ;;
    *) unset "$name" ;;
  esac
done
set -- {cli} "$@"
# If the program is killed, it can't stop this. So the system does, where it can.
if setpriv --pdeathsig KILL true 2>/dev/null; then set -- setpriv --pdeathsig KILL "$@"; fi
# In a session of its own, or a Ctrl-C in the terminal would stop it before the program can.
# Closing the terminal doesn't reach it either, so the program has to stop it then.
if command -v setsid >/dev/null; then set -- setsid "$@"; fi
exec "$@"
"""


def write_launcher(folder: Path, own_variables: Iterable[str]) -> Path:
    """``own_variables`` are the names that the program itself sets. The SDK puts their values over
    those of the shell."""
    kept = " ".join(sorted({*_FROM_THE_SHELL, *_FROM_THE_SDK, *own_variables}))
    launcher = folder / "claude"
    launcher.write_text(_SCRIPT.format(kept=kept, cli=shlex.quote(str(BUNDLED_CLI))))
    launcher.chmod(0o700)
    return launcher
