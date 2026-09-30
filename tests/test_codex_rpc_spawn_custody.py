from types import SimpleNamespace

import pytest

from hermes_orchestrator.codex_rpc import CodexRpcClient


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_pipes", [False, True])
async def test_reused_pgid_cleanup_on_start_failure(monkeypatch, missing_pipes):
    process = SimpleNamespace(
        pid=424242, returncode=None, stdin=None if missing_pipes else object(),
        stdout=object(), stderr=object(),
    )

    async def spawn(*args, **kwargs):
        return process

    def refuse_registration(lease):
        raise RuntimeError("registration refused")

    def signal_group(pgid, sig):
        assert pgid == 424242
        if process.returncode is not None:
            raise ProcessLookupError
        process.returncode = -9

    monkeypatch.setattr("hermes_orchestrator.codex_rpc.os.killpg", signal_group)
    client = CodexRpcClient(
        ["unused"], process_factory=spawn,
        processes=SimpleNamespace(register=refuse_registration),
    )
    client._retired_pgids.add(process.pid)
    with pytest.raises(RuntimeError, match=r"pipes|registered"):
        await client.start()
    assert process.returncode == -9
