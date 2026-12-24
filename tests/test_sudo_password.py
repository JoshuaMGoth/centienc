"""The sudo password must reach sudo without ever appearing in a command line."""
import asyncio
import os
import subprocess
import tempfile
import types
import unittest
from pathlib import Path

from centient import monitors

PASSWORD = "p@ss 'w\"ord$!"
FAKE_SUDO = """#!/bin/bash
# Stands in for sudo: optionally reads the password, records it, runs the command.
if [ "$1" = -S ]; then shift 3; [ -n "$NOPASSWD" ] || { IFS= read -r p; printf '%s' "$p" > "$SEEN"; }; fi
exec "$@"
"""


class LocalConn:
    """Runs the remote command locally, the way sshd would."""

    def __init__(self, env):
        self.env, self.commands = env, []

    async def run(self, cmd, check=False, input=None):
        self.commands.append(cmd)
        r = subprocess.run(["bash", "-c", cmd], input=input or "", capture_output=True, text=True, env=self.env, timeout=10)
        return types.SimpleNamespace(stdout=r.stdout)


class SudoPasswordTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sudo = Path(tmp.name, "sudo")
        sudo.write_text(FAKE_SUDO)
        sudo.chmod(0o755)
        self.seen = Path(tmp.name, "seen")
        self.env = {**os.environ, "PATH": f"{tmp.name}:{os.environ['PATH']}", "SEEN": str(self.seen)}
        cls = next(c for c in vars(monitors).values() if isinstance(c, type) and hasattr(c, "_ssh_sudo_cmd"))
        self.engine = cls.__new__(cls)

    def run_cmd(self, cmd, password=PASSWORD, **env):
        self.conn = LocalConn({**self.env, **env})
        return asyncio.run(self.engine._ssh_sudo_cmd(self.conn, cmd, password))

    def test_password_is_not_in_the_command(self):
        out = self.run_cmd("ps -eo args; (false || echo it\\'s ok) | cat")
        self.assertNotIn(PASSWORD, out)
        self.assertNotIn("p@ss", self.conn.commands[0])
        self.assertTrue(out.endswith("it's ok\n"))
        self.assertEqual(self.seen.read_text(), PASSWORD)

    def test_command_cannot_read_the_password(self):
        self.assertEqual(self.run_cmd("cat", NOPASSWD="1"), "")

    def test_without_password(self):
        self.assertEqual(self.run_cmd("echo hi", password=None), "hi\n")


if __name__ == "__main__":
    unittest.main()
