"""Resources owned by one explicitly enabled, single-user lab server."""

from contextlib import ExitStack
from pathlib import Path

from gametrace.lab_mysql import ephemeral_mysql


def run_lab(workspace, binary, *, functional=False, complete=False):
    from gametrace.reward_runner import execute

    workspace.mkdir(parents=True, exist_ok=True)
    with ephemeral_mysql(binary, workspace) as dsn:
        return execute(dsn, users=() if functional else (1, 10, 50, 100), complete=complete)


class LabRuntime:
    """The web execution lock serializes mutations. Readers see completed snapshots only."""

    def __init__(self, workspace: Path, binary: Path, *, functional=False, complete=False):
        self.workspace = workspace
        self.binary = binary
        self.functional = functional
        self.complete = complete
        self.snapshot = None
        self._resources = ExitStack()
        self._game = None
        self._rounds = 0

    def run(self, *, complete, load_enabled):
        return run_lab(self.workspace, self.binary, functional=not load_enabled, complete=complete)

    def replay(self, actions):
        from gametrace.reward_sandbox import Sandbox
        from gametrace.sandbox_replay import replay

        self.workspace.mkdir(parents=True, exist_ok=True)
        # Dispose the pair together, even after an uncertain commit. Never reset the live player.
        with ephemeral_mysql(self.binary, self.workspace) as dsn, Sandbox(dsn) as game:
            return replay(game, actions)

    def reset(self, build):
        from gametrace.reward_sandbox import Sandbox

        if self._rounds >= 50:
            self.close()
        if self._game is None:
            self.workspace.mkdir(parents=True, exist_ok=True)
            with ExitStack() as stack:
                dsn = stack.enter_context(ephemeral_mysql(self.binary, self.workspace))
                self._game = stack.enter_context(Sandbox(dsn))
                self._resources = stack.pop_all()
        self.snapshot = self._game.reset(build)
        self._rounds += 1
        return self.snapshot

    def act(self, action):
        self.snapshot = self._game.act(action)
        return self.snapshot

    def close(self):
        self._rounds = 0
        self._game = self.snapshot = None
        self._resources.close()
