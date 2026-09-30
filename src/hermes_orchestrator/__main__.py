"""``python -m hermes_orchestrator``: the console script, run by the
interpreter directly.

INFRA-587 (correction 760829dc packet 1): a granted seat's launch runs
``<runtime venv>/bin/python -m hermes_orchestrator ... seat-credential-exec``
so the seat inherits its caller's environment unchanged -- the stable
launcher's ``export PATH=...`` and ``uv run`` (which sets ``VIRTUAL_ENV``)
are never in the way.
"""

from hermes_orchestrator.cli import entrypoint

if __name__ == "__main__":
    entrypoint()
