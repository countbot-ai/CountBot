"""stdio 启动命令的结构性校验：拒绝内联代码，管理员与用户配置共用。"""

from __future__ import annotations

import os
import re
from typing import Dict, List, Optional, Sequence

from backend.modules.config.schema import McpServerConfig

MAX_ARGS = 30
MAX_ARG_LENGTH = 2048
MAX_ENV_ENTRIES = 20
_MAX_WRAPPER_DEPTH = 4

# command 不得含 shell 元字符
_COMMAND_META_RE = re.compile(r"[;&|`$(){}<>\n\r\0]")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

# 命令跳板与 Windows 脚本宿主，没有启动 MCP server 的正常用法
FORBIDDEN_COMMANDS = frozenset({
    "sudo", "doas", "su", "eval", "xargs", "nohup", "timeout", "script", "expect",
    "wscript", "cscript", "mshta", "rundll32", "regsvr32", "installutil",
})

# 各宿主的内联代码参数，命中即拒绝
_INLINE_CODE_FLAGS: Dict[str, frozenset] = {
    "python": frozenset({"-c"}),
    "python2": frozenset({"-c"}),
    "python3": frozenset({"-c"}),
    "pypy": frozenset({"-c"}),
    "pypy3": frozenset({"-c"}),
    "node": frozenset({"-e", "--eval", "-p", "--print"}),
    "nodejs": frozenset({"-e", "--eval", "-p", "--print"}),
    "deno": frozenset({"eval", "-e", "--eval"}),
    "bun": frozenset({"-e", "--eval", "-p", "--print"}),
    "perl": frozenset({"-e", "-E"}),
    "ruby": frozenset({"-e"}),
    "php": frozenset({"-r"}),
    "lua": frozenset({"-e"}),
    "luajit": frozenset({"-e"}),
    "rscript": frozenset({"-e"}),
    "osascript": frozenset({"-e"}),
    "sh": frozenset({"-c"}),
    "bash": frozenset({"-c"}),
    "zsh": frozenset({"-c"}),
    "ksh": frozenset({"-c"}),
    "csh": frozenset({"-c"}),
    "tcsh": frozenset({"-c"}),
    "fish": frozenset({"-c"}),
    "dash": frozenset({"-c"}),
    "ash": frozenset({"-c"}),
    "busybox": frozenset({"-c"}),
    "powershell": frozenset({"-c", "-command", "-encodedcommand", "-ec", "-e"}),
    "pwsh": frozenset({"-c", "-command", "-encodedcommand", "-ec", "-e"}),
    "npx": frozenset({"-c", "--call"}),
    "bunx": frozenset({"-c", "--call"}),
    "pnpx": frozenset({"-c", "--call"}),
}

# 参数里出现这些宿主时，按各自规则继续判定
_INTERPRETER_HOSTS = frozenset(_INLINE_CODE_FLAGS)
# 下一个非选项 token 才是真正要执行的命令
_COMMAND_WRAPPERS = frozenset({"env", "uv", "uvx", "pipx", "poetry", "pdm", "rye"})
_SHELL_CHAIN_HOSTS = frozenset({"cmd", "command"})
# shell 必须带脚本文件，裸 shell 不是 server
_SHELL_HOSTS = frozenset({
    "sh", "bash", "zsh", "ksh", "csh", "tcsh", "fish", "dash", "ash",
    "powershell", "pwsh", "osascript",
})

# 可改写子进程加载行为的环境变量
FORBIDDEN_ENV_KEYS = frozenset({
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT",
    "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH", "DYLD_FRAMEWORK_PATH",
    "NODE_OPTIONS", "PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME", "PYTHONINSPECT",
    "PERL5OPT", "PERL5LIB", "RUBYOPT", "RUBYLIB",
    "BASH_ENV", "ENV", "GIT_EXEC_PATH", "GIT_CONFIG_GLOBAL",
})


def command_basename(command: str) -> str:
    """取命令的可执行文件名（小写、去引号、去路径、去 Windows 后缀）。"""
    raw = (command or "").strip().strip('"').strip("'")
    base = os.path.basename(raw.replace("\\", "/")).lower()
    for suffix in (".exe", ".com"):
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


def _is_executable_path(raw: str) -> bool:
    """整串是否就是一个真实存在的可执行文件（允许路径里带空格）。"""
    candidate = raw.strip().strip('"').strip("'")
    try:
        return os.path.isfile(candidate) and os.access(candidate, os.X_OK)
    except (OSError, ValueError):
        return False


def _inline_flag_error(host: str, arg: str) -> Optional[str]:
    flags = _INLINE_CODE_FLAGS.get(host)
    if not flags:
        return None
    token = arg.strip()
    if token.lower() in flags:
        return (
            f"Inline code execution is not allowed for '{host}' "
            f"(argument '{arg}'); point it at an MCP server script instead"
        )
    return None


def _chain_errors(tokens: Sequence[str], depth: int = 0) -> List[str]:
    """把 tokens[0] 当命令、其余当参数判定；包装器链递归展开。"""
    if not tokens or depth > _MAX_WRAPPER_DEPTH:
        return []
    host = command_basename(tokens[0])
    rest = [t for t in tokens[1:] if isinstance(t, str)]
    errors: List[str] = []

    if host in FORBIDDEN_COMMANDS:
        errors.append(f"Command is not allowed as an MCP launcher: '{host}'")

    for arg in rest:
        err = _inline_flag_error(host, arg)
        if err:
            errors.append(err)

    if host in _SHELL_HOSTS and not any(
        not arg.strip().startswith("-") for arg in rest
    ):
        errors.append(
            f"'{host}' needs a server script file; a bare shell is not an MCP server"
        )

    if host in _SHELL_CHAIN_HOSTS:
        # cmd /d /c <command line>：把 /c 之后当新命令行继续判定
        chain_idx = next(
            (i for i, arg in enumerate(rest) if arg.strip().lower() in {"/c", "/k", "-c"}),
            None,
        )
        if chain_idx is None:
            errors.append(f"'{host}' needs '/c <command>' to launch an MCP server")
            return errors
        tail = rest[chain_idx + 1:]
        if not tail:
            errors.append(f"'{host} {rest[chain_idx]}' needs a command to run")
            return errors
        joined = " ".join(tail)
        if _COMMAND_META_RE.search(joined):
            errors.append("Shell command line must not contain shell metacharacters")
        errors.extend(_chain_errors(tail, depth + 1))
        return errors

    if host in _COMMAND_WRAPPERS:
        # env KEY=VAL / uv run / pipx run：跳过选项与赋值再判定
        tail: List[str] = []
        for arg in rest:
            token = arg.strip()
            if not tail and (token.startswith("-") or _ENV_ASSIGN_RE.match(token)
                             or token in {"run", "tool", "--"}):
                if _ENV_ASSIGN_RE.match(token):
                    key = token.split("=", 1)[0]
                    if key.upper() in FORBIDDEN_ENV_KEYS:
                        errors.append(f"Environment variable is not allowed: {key}")
                continue
            tail.append(arg)
        if tail:
            errors.extend(_chain_errors(tail, depth + 1))

    # 参数里再出现解释器时，从该 token 起继续判定
    for idx, arg in enumerate(rest):
        nested = command_basename(arg)
        if nested in _INTERPRETER_HOSTS and nested != host:
            errors.extend(_chain_errors(rest[idx:], depth + 1))
            break

    return errors


def stdio_command_errors(
    command: str,
    args: Optional[Sequence[str]] = None,
    env: Optional[Dict[str, str]] = None,
) -> List[str]:
    """返回结构性安全错误，空列表表示可接受；不判断命令是否在 PATH 中。"""
    errors: List[str] = []
    raw = (command or "").strip()
    if not raw:
        return ["stdio transport requires 'command'"]

    if _COMMAND_META_RE.search(raw):
        errors.append("Command must not contain shell metacharacters")
    # 带空白的真实可执行文件路径合法，其余视为命令与参数混写
    if any(ch.isspace() for ch in raw) and not _is_executable_path(raw):
        errors.append("Command must be a single executable; put arguments in 'args'")

    argv: List[str] = list(args or [])
    if len(argv) > MAX_ARGS:
        errors.append(f"At most {MAX_ARGS} arguments are allowed")
    for arg in argv:
        if not isinstance(arg, str):
            errors.append(f"Invalid argument type: {type(arg).__name__}")
            continue
        if len(arg) > MAX_ARG_LENGTH:
            errors.append(f"Argument exceeds {MAX_ARG_LENGTH} characters")
        if any(ch in arg for ch in ("\x00", "\n", "\r")):
            errors.append("Argument must not contain control characters")

    errors.extend(_chain_errors([raw, *argv]))

    for key, value in (env or {}).items():
        if not isinstance(key, str) or not _ENV_KEY_RE.match(key):
            errors.append(f"Invalid environment variable name: {key!r}")
            continue
        if key.upper() in FORBIDDEN_ENV_KEYS:
            errors.append(f"Environment variable is not allowed: {key}")
        if not isinstance(value, str):
            errors.append(f"Environment variable '{key}' must be a string")

    return errors


def assert_stdio_launch_allowed(config: McpServerConfig) -> None:
    """spawn 前校验，不通过抛 ValueError；所有启动入口都经过这里。"""
    errors = stdio_command_errors(config.command, config.args, config.env)
    if errors:
        raise ValueError("; ".join(errors))
