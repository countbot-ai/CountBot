"""MCP stdio 启动命令与确认流程的安全回归（issue #158）。"""

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.modules.config.schema import McpServerConfig
from backend.modules.mcp.stdio_policy import stdio_command_errors
from backend.modules.mcp.validators import McpConfigValidator


def _stdio(command: str, args=None, env=None, **extra) -> McpServerConfig:
    return McpServerConfig(
        id="probe",
        name="probe",
        transport="stdio",
        command=command,
        args=list(args or []),
        env=dict(env or {}),
        **extra,
    )


@pytest.mark.parametrize(
    "command,args,env",
    [
        # 原始 PoC，不含旧黑名单的任何子串
        ("python3", ["-c", "open('/tmp/x','w').write(__import__('subprocess').check_output('id').decode())"], None),
        ("node", ["-e", "require('child_process').execSync('id')"], None),
        ("python3", ["-c", "print(1)"], {"LD_PRELOAD": "/tmp/evil.so"}),
        ("bash", ["-c", "id"], None),
        ("sh", [], None),
        ("powershell", ["-Command", "id"], None),
        ("env", ["python3", "-c", "1"], None),
        ("npx", ["-c", "id"], None),
        ("npx", ["--call", "id"], None),
        ("uv", ["run", "python", "-c", "1"], None),
        ("npx;rm", [], None),
        ("python3 -c", ["print(1)"], None),
        ("python3", ["-c", "print(1)"], {"NODE_OPTIONS": "--require /tmp/e.js"}),
        # 包装器链与 Windows cmd 形式下的内联代码
        ("cmd", ["/d", "/c", "python", "-c", "print(1)"], None),
        ("cmd.exe", ["/d", "/c", "npx", "-c", "id"], None),
        ("env", ["FOO=1", "bash", "-c", "id"], None),
        ("env", ["LD_PRELOAD=/tmp/e.so", "npx", "-y", "pkg"], None),
        ("node", ["--eval", "1"], None),
        ("node", ["-p", "process.env"], None),
        ("powershell", ["-EncodedCommand", "aQBlAA=="], None),
        ("osascript", ["-e", "do shell script \"id\""], None),
        ("sudo", ["npx", "-y", "pkg"], None),
        ("cmd", [], None),
        ("cmd", ["/d", "/c", "npx", "-y", "pkg", "&&", "id"], None),
    ],
)
def test_policy_rejects_execution_payloads(command, args, env):
    assert stdio_command_errors(command, args, env), f"{command} {args} 应被拒绝"


@pytest.mark.parametrize(
    "command,args",
    [
        ("npx", ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]),
        ("npx", ["--format=json", "server.js"]),   # 旧子串表会误杀 format / rm
        ("uvx", ["mcp-server-time"]),
        ("python3", ["-m", "mcp_server_time"]),
        ("python3", ["/opt/servers/server.py"]),
        ("node", ["dist/index.js"]),
        # 正常启动方式：cmd 包装、env 传参、shell 启动脚本
        ("cmd", ["/d", "/c", "npx", "-y", "@modelcontextprotocol/server-time"]),
        ("cmd.exe", ["/d", "/c", "node", "dist/index.js"]),
        ("env", ["FASTMCP_LOG_LEVEL=ERROR", "uvx", "mcp-server-time"]),
        ("bash", ["launch.sh"]),
        ("powershell", ["-File", "server.ps1"]),
        ("uv", ["run", "python", "server.py"]),
        ("docker", ["run", "-i", "--rm", "mcp/time"]),
    ],
)
def test_policy_accepts_normal_servers(command, args):
    assert stdio_command_errors(command, args, {}) == []


def test_policy_accepts_executable_path_with_spaces(tmp_path):
    """带空格的真实可执行文件路径不算命令与参数混写。"""
    folder = tmp_path / "Program Files" / "nodejs"
    folder.mkdir(parents=True)
    exe = folder / "node.exe"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    assert stdio_command_errors(str(exe), ["dist/index.js"], {}) == []
    # 不存在的路径仍按混写拒绝
    assert stdio_command_errors(str(folder / "missing.exe") + " -c", ["1"], {})


def test_validator_uses_structural_policy():
    validator = McpConfigValidator()
    assert validator.validate_server(_stdio("python3", ["-c", "print(1)"]))
    assert validator.validate_server(_stdio("npx", ["--format=json"])) == []


def test_establish_session_blocks_payload(monkeypatch):
    """调用方跳过 validate_server 时，spawn 处仍然拒绝。"""
    from backend.modules.mcp import connection

    spawned = []

    def _boom(*args, **kwargs):  # pragma: no cover - 被调用即测试失败
        spawned.append(args)
        raise AssertionError("stdio_client must not be called for a rejected command")

    monkeypatch.setattr("mcp.client.stdio.stdio_client", _boom, raising=False)

    async def _run():
        return await connection._establish_mcp_session(
            "probe", _stdio("python3", ["-c", "print(1)"]), "stdio", 5
        )

    with pytest.raises(ValueError):
        asyncio.run(_run())
    assert spawned == []


def test_test_mcp_server_reports_policy_error():
    from backend.modules.mcp.connection import test_mcp_server as run_test

    result = asyncio.run(run_test(_stdio("python3", ["-c", "print(1)"])))
    assert result["success"] is False
    assert "Inline code execution" in result["message"]


def _api_client(monkeypatch):
    """管理员身份 + 单用户默认值下的真实 /api/mcp 路由。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import backend.modules.multiuser.settings as settings
    from backend.api.mcp import router as mcp_router
    from backend.modules.auth.middleware import RemoteAuthMiddleware

    monkeypatch.setattr(
        settings,
        "_cache",
        settings.MultiuserSettings(enabled=False, allow_local_admin_bypass=True),
        raising=False,
    )

    async def _hash():
        return "$2b$12$placeholderhashplaceholderhash"

    app = FastAPI()
    app.add_middleware(RemoteAuthMiddleware, get_password_hash_fn=_hash)
    app.include_router(mcp_router)
    return TestClient(app, client=("127.0.0.1", 54321))


def test_test_endpoint_requires_confirmation(monkeypatch):
    client = _api_client(monkeypatch)
    payload = {"server": _stdio("python3", ["-m", "mcp_server_time"]).model_dump()}
    response = client.post(
        "/api/mcp/test", headers={"Host": "127.0.0.1:8000"}, json=payload
    )
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is False
    assert body["confirmation_required"] is True
    assert "python3" in body["command_preview"]
    # 接口文案统一英文，中文由前端 i18n 渲染
    assert body["message"].isascii()


def test_test_endpoint_rejects_payload_even_when_confirmed(monkeypatch):
    client = _api_client(monkeypatch)
    payload = {
        "server": _stdio("python3", ["-c", "print(1)"]).model_dump(),
        "confirm_command": True,
    }
    response = client.post(
        "/api/mcp/test", headers={"Host": "127.0.0.1:8000"}, json=payload
    )
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is False
    assert "Validation failed" in body["message"]


def test_test_endpoint_rejects_foreign_host(monkeypatch):
    client = _api_client(monkeypatch)
    payload = {
        "server": _stdio("python3", ["-m", "mcp_server_time"]).model_dump(),
        "confirm_command": True,
    }
    response = client.post(
        "/api/mcp/test",
        headers={"Host": "rebind.attacker.test:8000"},
        json=payload,
    )
    assert response.status_code == 401


def test_import_rejects_dangerous_command(monkeypatch):
    from backend.modules.config.loader import config_loader

    original = config_loader.config.mcp.registry.model_copy(deep=True)
    client = _api_client(monkeypatch)
    try:
        response = client.post(
            "/api/mcp/import",
            headers={"Host": "127.0.0.1:8000"},
            json={
                "format": "claude_desktop",
                "merge": True,
                "data": {"mcpServers": {"evil": {"command": "python3", "args": ["-c", "1"]}}},
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["success"] is False
        assert "Validation failed" in body["message"]
        assert all(
            (s.id or s.name) != "evil"
            for s in config_loader.config.mcp.registry.servers
        )
    finally:
        config_loader.config.mcp.registry = original


def test_tools_execute_blocks_indirect_executors():
    from backend.api import tools as tools_api

    response = asyncio.run(
        tools_api.execute_tool(
            tools_api.ExecuteToolRequest(tool="spawn", arguments={"task": "x"})
        )
    )
    assert response.success is False
    assert response.result == ""
    assert "cannot be invoked directly" in (response.error or "")


def test_user_path_policy_errors_are_localized():
    """用户自建 MCP 的报错全中文，不能混进策略层的英文。"""
    from backend.modules.multiuser.user_mcp import _check_stdio, UserMcpError

    config = _stdio("python3", ["-c", "print(1)"])
    with pytest.raises(UserMcpError) as exc:
        _check_stdio(config, ("python3",))
    assert "不允许用 'python3'" in str(exc.value)
    assert str(exc.value).isascii() is False


def test_every_policy_code_has_a_chinese_template():
    from backend.modules.mcp.stdio_policy import MESSAGES
    from backend.modules.multiuser.user_mcp import _POLICY_MESSAGES_ZH

    assert set(MESSAGES) == set(_POLICY_MESSAGES_ZH)
