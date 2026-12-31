"""跨平台 gm sidecar 启动解析与 Windows 本地自动准备（无 import I/O）。

职责边界：
- 平台路由只在命令执行时判定（module import 不探测环境/不建目录）；
- 显式非空 ``sidecar_cmd`` 始终优先并保持既有 ``shlex`` 解析行为；
- Windows 无显式配置时使用 ``%LOCALAPPDATA%\\dq-gm-sidecar`` 独立 ``.venv``
  解释器直接 argv 启动（不经 cmd.exe/shlex 解析含空格/反斜杠路径）；
- macOS 无显式配置时明确返回 ``sidecar_setup_required`` 与部署文档链接；
- 非 Windows/macOS（如 Linux）保留既有默认 ``当前解释器 + jimeng_sidecar.py``。

Windows 自动安装/修复仅由 ``preflight_sidecar_setup`` 在 ``start`` / 非 dry-run
``run`` 中调用；普通 broker.connect/worker 只做启动解析与文件存在性检查，不安装
也不弹交互。安装器与两条 sidecar 源来自 ``dragon_quant/sim_trade`` 包资源（wheel、
sdist 与 ZIP 同源），运行时 materialize 到临时目录供 PowerShell 执行。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import ntpath
import os
import platform as _platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from dragon_quant.sim_trade.broker import BrokerError

SETUP_DOC_URL = (
    "https://github.com/gitBingxu/dragon-quant/blob/main/"
    "docs/guides/sim-trade-setup.md"
)
GM_VERSION = "3.0.194"
PROBE_PROTOCOL = 1
REQUIRED_CAPABILITIES = (
    "simulation_evidence_v1",
    "trading_dates_v1",
    "configured_simulation_account_v1",
)
DEFAULT_INSTALL_DIR_NAME = "dq-gm-sidecar"
INSTALLER_BUNDLE_FILES = (
    "setup_jimeng_sidecar_windows.cmd",
    "setup_jimeng_sidecar_windows.ps1",
    "jimeng_sidecar.py",
    "gm_strategy_stub.py",
)
SIDECAR_SOURCE_FILES = ("jimeng_sidecar.py", "gm_strategy_stub.py")
# 只允许确证缺失/已知不兼容/确证损坏触发自动安装；未知/临时失败（超时、
# 启动权限异常、无有效 hello、源不可读等）保留诊断并拒绝自动修改。
_INSTALLABLE_PROBE_CODES = frozenset({
    "sidecar_not_installed",
    "sidecar_outdated",
    "sidecar_version_mismatch",
    "sdk_missing",
    "sidecar_incompatible",
    "sidecar_broken",
    "sidecar_source_mismatch",
})
PROBE_TIMEOUT_SECONDS = 20.0
INSTALL_TIMEOUT_SECONDS = 900.0
INSTALL_LOCK_TIMEOUT_SECONDS = 960.0
INSTALL_LOCK_DIR = ".dq-sidecar-locks"
PROCESS_CHECK_TIMEOUT_SECONDS = 15.0
_LOG_LIMIT_CHARS = 12000
_SECRET_KEY_MARKERS = (
    "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "API_KEY",
)
_ACTIVE_SKIP_STATES = (
    "starting", "running", "stopping", "unmanaged", "unverified",
)


# ── 平台判定（全部在调用时求值，import 期零 I/O）────────────────────────────

def platform_name() -> str:
    return sys.platform


def machine_name() -> str:
    return _platform.machine()


def _join_path(*parts: str) -> str:
    if platform_name().lower().startswith("win"):
        return ntpath.join(*parts)
    return os.path.join(*parts)


def _effective_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    base = dict(os.environ)
    for key, value in (env or {}).items():
        name = str(key)
        if value is None:
            base.pop(name, None)
        else:
            base[name] = str(value)
    return base


def _scrubbed_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """移除模拟交易凭证与常见秘密环境变量（子进程/安装器不继承 token）。"""
    base = _effective_env(env)
    for key in list(base):
        upper = str(key).upper()
        if upper.startswith("DQ_JIMENG_") or any(
                marker in upper for marker in _SECRET_KEY_MARKERS):
            base.pop(key, None)
    return base


def windows_local_app_data(env: Mapping[str, str] | None = None) -> str:
    env_map = _effective_env(env)
    local = str(env_map.get("LOCALAPPDATA") or "").strip()
    if local:
        return local
    profile = str(env_map.get("USERPROFILE") or env_map.get("HOME") or "").strip()
    if profile:
        return _join_path(profile, "AppData", "Local")
    return ""


def windows_install_dir(env: Mapping[str, str] | None = None) -> str:
    local = windows_local_app_data(env)
    if not local:
        return ""
    return _join_path(local, DEFAULT_INSTALL_DIR_NAME)


def windows_sidecar_argv(install_dir: str) -> list[str]:
    """Windows 本地独立 venv 的固定 argv（直接 argv，不经 shlex/cmd.exe）。"""
    python_exe = _join_path(install_dir, ".venv", "Scripts", "python.exe")
    sidecar_script = _join_path(install_dir, "jimeng_sidecar.py")
    return [python_exe, "-X", "utf8", "-u", sidecar_script]


def windows_arch(env: Mapping[str, str] | None = None,
                 machine: str | None = None) -> str:
    env_map = _effective_env(env)
    arch = str(env_map.get("PROCESSOR_ARCHITEW6432")
               or env_map.get("PROCESSOR_ARCHITECTURE")
               or machine or machine_name() or "").strip()
    return arch


def windows_arch_supported(env: Mapping[str, str] | None = None,
                           machine: str | None = None) -> bool:
    return windows_arch(env, machine).lower() in ("amd64", "x86_64")


def _redact_text(text: Any, secret_values: tuple[str, ...] | list[str] = ()) -> str:
    value = str(text if text is not None else "")
    for secret in secret_values:
        if secret:
            value = value.replace(str(secret), "***REDACTED***")
    value = re.sub(r'(?i)("token"\s*:\s*")([^"]+)(")',
                   r'\1***REDACTED***\3', value)
    return value


def _secret_values(cfg, env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    values: list[str] = []
    token = str(getattr(cfg, "token", "") or "")
    if token:
        values.append(token)
    env_map = _effective_env(env)
    for key in ("DQ_JIMENG_TOKEN",):
        value = str(env_map.get(key) or "")
        if value:
            values.append(value)
    return tuple(values)


# ── 启动命令解析（broker/worker/check/recover/live 共用）─────────────────────

def _setup_required_error_message(platform_label: str) -> str:
    if platform_label == "darwin":
        return (
            "未配置 sidecar_cmd：macOS 默认不再使用本机 Python 启动 sidecar。"
            "请按部署文档配置 Windows 主机的 SSH sidecar_cmd（可让 Agent 按文档"
            "协助配置），或显式设置 sidecar_cmd 使用受信任的自定义 sidecar 命令。文档："
            + SETUP_DOC_URL
        )
    return (
        "Windows 本地 gm sidecar 尚未安装或不完整；请通过 `dragon-quant "
        "sim-trade start`（交互确认或 --yes）自动准备，或显式设置 sidecar_cmd "
        "或按部署文档手动安装。文档：" + SETUP_DOC_URL
    )


def resolve_sidecar_argv(sidecar_cmd: str | None, *, platform: str | None = None,
                         env: Mapping[str, str] | None = None) -> list[str]:
    """解析实际 broker 子进程 argv；不安装、不弹交互、不改配置。"""
    text = str(sidecar_cmd or "").strip()
    if text:
        try:
            cmd = shlex.split(text)
        except ValueError as exc:
            raise BrokerError(
                "bad_config", f"sidecar_cmd 无法解析：{exc}") from exc
        if not cmd:
            raise BrokerError("bad_config", "sidecar 启动命令为空")
        return cmd
    plat = str(platform or platform_name()).lower()
    if plat.startswith("win"):
        arch = windows_arch(env)
        if not windows_arch_supported(env):
            raise BrokerError(
                "sidecar_platform_unsupported",
                f"仅支持 x64 Windows（当前架构: {arch or 'unknown'}）；"
                "拒绝在 32 位或 ARM64 上安装 x64 gm sidecar；如已自行配置 "
                "sidecar_cmd 可继续由你自行提供命令。文档：" + SETUP_DOC_URL,
                SETUP_DOC_URL)
        install_dir = windows_install_dir(env)
        if not install_dir:
            raise BrokerError(
                "sidecar_setup_path_unavailable",
                "无法确定 Windows 用户 LOCALAPPDATA，无法定位默认 gm sidecar "
                "安装目录；请显式设置 sidecar_cmd 或按文档手动安装。文档："
                + SETUP_DOC_URL,
                SETUP_DOC_URL)
        argv = windows_sidecar_argv(install_dir)
        if not os.path.isfile(argv[0]):
            raise BrokerError(
                "sidecar_setup_required",
                _setup_required_error_message("win32"),
                SETUP_DOC_URL)
        source = installed_sidecar_source_status(install_dir)
        if source["status"] == "missing":
            raise BrokerError(
                "sidecar_setup_required",
                _setup_required_error_message("win32"),
                SETUP_DOC_URL)
        if source["status"] == "unknown":
            raise BrokerError(
                str(source.get("code") or "sidecar_source_unreadable"),
                str(source.get("message") or "无法验证 Windows 本地 sidecar 源") +
                "；未自动修改本地安装；请检查安装目录权限或按部署文档排查。文档："
                + SETUP_DOC_URL,
                SETUP_DOC_URL)
        if source["status"] == "mismatch":
            raise BrokerError(
                "sidecar_source_mismatch",
                str(source.get("message") or "已安装 sidecar 源版本不一致") +
                "；请通过 `dragon-quant sim-trade start --yes`（或交互确认）"
                "安装/修复，或按部署文档手动更新。文档：" + SETUP_DOC_URL,
                SETUP_DOC_URL)
        return argv
    if plat == "darwin":
        raise BrokerError(
            "sidecar_setup_required",
            _setup_required_error_message("darwin"),
            SETUP_DOC_URL)
    return [sys.executable, str(Path(__file__).with_name("jimeng_sidecar.py"))]


# ── 安装器资源 materialize（包资源单源）───────────────────────────────────

def materialize_installer_bundle(dest_dir: str | Path) -> dict[str, Path]:
    """从 Python 包资源复制安装器与 sidecar 源到临时目录（任意 cwd 可用）。"""
    from importlib import resources

    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    package = resources.files("dragon_quant.sim_trade")
    materialized: dict[str, Path] = {}
    for name in INSTALLER_BUNDLE_FILES:
        data = package.joinpath(name).read_bytes()
        target = dest / name
        target.write_bytes(data)
        materialized[name] = target
    return materialized


def canonical_sidecar_bytes() -> dict[str, bytes]:
    """当前包内 canonical 两条 sidecar 源字节（版本/内容兼容证据真源）。"""
    from importlib import resources

    package = resources.files("dragon_quant.sim_trade")
    return {name: package.joinpath(name).read_bytes()
            for name in SIDECAR_SOURCE_FILES}


def installed_sidecar_source_status(
        install_dir: str, *,
        canonical: Mapping[str, bytes] | None = None) -> dict:
    """比对已安装的两条 sidecar 源与 canonical 包资源（只读 bytes/hash 证据）。"""
    if canonical is None:
        try:
            canonical = canonical_sidecar_bytes()
        except Exception as exc:  # noqa: BLE001
            return {
                "status": "unknown", "code": "sidecar_source_check_failed",
                "message": (
                    "无法读取当前包内 canonical sidecar 源资源："
                    f"{type(exc).__name__}"),
                "mismatch_files": [], "files": {},
            }
    files: dict[str, dict] = {}
    missing: list[str] = []
    mismatched: list[str] = []
    for name in SIDECAR_SOURCE_FILES:
        path = _join_path(str(install_dir), name)
        try:
            with open(path, "rb") as handle:
                data = handle.read()
        except FileNotFoundError:
            missing.append(name)
            files[name] = {"present": False, "match": False, "sha256": ""}
            continue
        except OSError as exc:
            return {
                "status": "unknown", "code": "sidecar_source_unreadable",
                "message": (
                    f"无法读取已安装 sidecar 源 {name}：{type(exc).__name__}"),
                "mismatch_files": [], "files": files,
            }
        expected = canonical.get(name)
        digest = hashlib.sha256(data).hexdigest()
        match = bool(expected is not None and data == expected)
        files[name] = {"present": True, "match": match, "sha256": digest}
        if not match:
            mismatched.append(name)
    if missing:
        return {
            "status": "missing", "code": "sidecar_not_installed",
            "message": "已安装 sidecar 源文件缺失：" + ", ".join(missing),
            "mismatch_files": [], "files": files,
        }
    if mismatched:
        return {
            "status": "mismatch", "code": "sidecar_source_mismatch",
            "message": (
                "已安装 sidecar 源与当前 canonical 版本不一致（需安装/修复）："
                + ", ".join(mismatched)),
            "mismatch_files": mismatched, "files": files,
        }
    return {
        "status": "ok", "code": "", "message": "",
        "mismatch_files": [], "files": files,
    }


# ── Windows 本地健康探测（无 token/无 login/shutdown 有界超时）───────────────

def _empty_probe(install_dir: str, *, healthy: bool, status: str,
                 code: str, message: str, detail: str = "",
                 protocol: Any = None, gm_version: str = "",
                 capabilities: list[str] | None = None,
                 installable: bool = False,
                 source_status: str = "",
                 source_mismatch_files: list[str] | None = None,
                 source_evidence: dict | None = None) -> dict:
    return {
        "healthy": bool(healthy),
        "status": status,
        "code": code,
        "message": message,
        "detail": detail,
        "protocol": protocol,
        "gm_version": gm_version,
        "capabilities": list(capabilities or []),
        "installable": bool(installable),
        "source_status": source_status,
        "source_mismatch_files": list(source_mismatch_files or []),
        "source_evidence": dict(source_evidence or {}),
        "install_dir": install_dir,
    }


def _probe_installable(probe: Mapping[str, Any] | None) -> bool:
    if not isinstance(probe, Mapping):
        return False
    if isinstance(probe.get("installable"), bool):
        return bool(probe.get("installable"))
    return str(probe.get("code") or "") in _INSTALLABLE_PROBE_CODES


def _parse_probe_responses(stdout: str) -> tuple[dict | None, dict | None]:
    """有界安全解析 JSONL：忽略非 JSON/畸形行，只取首个 id=1/2 响应。"""
    hello = None
    shutdown = None
    if not stdout:
        return hello, shutdown
    for line in stdout.splitlines()[:500]:
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            message = json.loads(text)
        except (ValueError, TypeError):
            continue
        if not isinstance(message, dict):
            continue
        identifier = message.get("id")
        if type(identifier) is not int:
            continue
        if identifier == 1 and hello is None:
            hello = message
        elif identifier == 2 and shutdown is None:
            shutdown = message
    return hello, shutdown


def probe_windows_sidecar(install_dir: str | None = None, *,
                          env: Mapping[str, str] | None = None,
                          timeout: float | None = None,
                          secret_values: tuple[str, ...] | list[str] = ()
                          ) -> dict:
    """只读 hello/shutdown + canonical 源兼容探测；不发 token、不 login、不触网络。"""
    directory = install_dir or windows_install_dir(env)
    if not directory:
        return _empty_probe(
            "", healthy=False, status="missing",
            code="sidecar_setup_path_unavailable",
            message="无法确定 Windows 默认 sidecar 安装目录")
    argv = windows_sidecar_argv(directory)
    if not os.path.isfile(argv[0]):
        return _empty_probe(
            directory, healthy=False, status="missing",
            code="sidecar_not_installed",
            message=f"未找到 Windows 本地 gm sidecar 安装：{directory}",
            installable=True, source_status="missing")
    source = installed_sidecar_source_status(directory)
    source_files = source.get("files") if isinstance(
        source.get("files"), dict) else {}
    source_status = str(source.get("status") or "unknown")
    if source_status == "missing":
        return _empty_probe(
            directory, healthy=False, status="missing",
            code="sidecar_not_installed",
            message=str(source.get("message")
                        or f"未找到 Windows 本地 gm sidecar 安装：{directory}"),
            installable=True, source_status="missing",
            source_evidence=source_files)
    if source_status == "unknown":
        return _empty_probe(
            directory, healthy=False, status="broken",
            code=str(source.get("code") or "sidecar_source_unreadable"),
            message=str(source.get("message")
                        or "无法验证已安装 sidecar 源文件"),
            installable=False, source_status="unknown",
            source_evidence=source_files)
    source_mismatch_files = list(source.get("mismatch_files") or [])
    if source_status == "mismatch":
        return _empty_probe(
            directory, healthy=False, status="incompatible",
            code="sidecar_source_mismatch",
            message=str(source.get("message")
                        or "已安装 sidecar 源与当前 canonical 版本不一致"),
            installable=True, source_status="mismatch",
            source_mismatch_files=source_mismatch_files,
            source_evidence=source_files)
    request_payload = "".join(
        json.dumps(item, ensure_ascii=False) + "\n"
        for item in (
            {"id": 1, "method": "hello", "params": {}},
            {"id": 2, "method": "shutdown", "params": {}},
        )
    )
    bound = PROBE_TIMEOUT_SECONDS if timeout is None else float(timeout)
    kwargs: dict[str, Any] = dict(
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
        env=_scrubbed_env(env), cwd=directory, close_fds=True,
    )
    if os.name == "nt":  # pragma: no cover - Windows
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def _fail(**fields: Any) -> dict:
        return _empty_probe(
            directory, source_status="ok", source_evidence=source_files,
            **fields)

    try:
        proc = subprocess.Popen(argv, **kwargs)
    except FileNotFoundError as exc:
        return _fail(
            healthy=False, status="missing",
            code="sidecar_not_installed",
            message=f"无法启动 Windows 本地 gm sidecar：{type(exc).__name__}",
            installable=True)
    except OSError as exc:
        return _fail(
            healthy=False, status="broken",
            code="sidecar_probe_failed",
            message=f"无法启动 Windows 本地 gm sidecar 探测：{type(exc).__name__}",
            installable=False)
    try:
        stdout, stderr = proc.communicate(input=request_payload, timeout=bound)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            stdout, stderr = proc.communicate(timeout=5.0)
        except Exception:  # noqa: BLE001
            stdout, stderr = "", ""
        detail = _redact_text(stderr, secret_values)[-600:]
        return _fail(
            healthy=False, status="broken",
            code="sidecar_probe_timeout",
            message=f"Windows 本地 gm sidecar 探测超时（>{bound:g}s）",
            detail=detail, installable=False)
    detail = _redact_text(stderr, secret_values)[-600:]
    hello, shutdown = _parse_probe_responses(stdout or "")
    if hello is None:
        return _fail(
            healthy=False, status="broken",
            code="sidecar_probe_failed",
            message="Windows 本地 gm sidecar 探测未返回有效 hello 响应",
            detail=detail, installable=False)
    if hello.get("ok") is not True:
        error = hello.get("error") if isinstance(hello.get("error"), dict) else {}
        error_code = str(error.get("code") or "sidecar_probe_failed")
        error_message = _redact_text(
            str(error.get("message") or "hello 探测失败"), secret_values)
        return _fail(
            healthy=False, status="incompatible",
            code=error_code, message=f"sidecar hello 失败：{error_message}",
            detail=detail, installable=error_code in _INSTALLABLE_PROBE_CODES)
    result = hello.get("result") if isinstance(hello.get("result"), dict) else {}
    protocol = result.get("protocol")
    if type(protocol) is not int or protocol != PROBE_PROTOCOL:
        return _fail(
            healthy=False, status="incompatible",
            code="sidecar_incompatible",
            message=f"sidecar 协议版本不兼容：{protocol!r}",
            detail=detail, protocol=protocol, installable=True)
    if result.get("sdk_available") is not True:
        sdk_detail = _redact_text(str(result.get("detail") or ""), secret_values)
        return _fail(
            healthy=False, status="incompatible",
            code="sdk_missing", message="sidecar 未安装/无法导入掘金 gm SDK",
            detail=(sdk_detail or detail)[-600:], protocol=protocol,
            installable=True)
    caps_raw = result.get("capabilities")
    if not isinstance(caps_raw, list) or not all(
            isinstance(item, str) for item in caps_raw):
        return _fail(
            healthy=False, status="broken",
            code="sidecar_incompatible",
            message="sidecar hello capabilities 格式非法",
            detail=detail, protocol=protocol, installable=True)
    capabilities = [str(item) for item in caps_raw]
    missing = [cap for cap in REQUIRED_CAPABILITIES
               if cap not in set(capabilities)]
    if missing:
        return _fail(
            healthy=False, status="incompatible",
            code="sidecar_outdated",
            message="sidecar 版本过旧，缺少必要能力：" + ", ".join(missing),
            detail=detail, protocol=protocol, capabilities=capabilities,
            installable=True)
    gm_version = result.get("gm_version")
    if not isinstance(gm_version, str) or not gm_version.strip():
        return _fail(
            healthy=False, status="broken",
            code="sidecar_incompatible",
            message="sidecar hello 缺少 gm_version",
            detail=detail, protocol=protocol, capabilities=capabilities,
            installable=True)
    gm_version = gm_version.strip()
    if gm_version != GM_VERSION:
        return _fail(
            healthy=False, status="incompatible",
            code="sidecar_version_mismatch",
            message=f"gm SDK 版本不符（期望 {GM_VERSION}，实际 {gm_version}）",
            detail=detail, protocol=protocol, gm_version=gm_version,
            capabilities=capabilities, installable=True)
    if not isinstance(shutdown, dict) or shutdown.get("ok") is not True:
        return _fail(
            healthy=False, status="broken",
            code="sidecar_broken",
            message="sidecar shutdown 探测失败",
            detail=detail, protocol=protocol, gm_version=gm_version,
            capabilities=capabilities, installable=True)
    shutdown_result = (shutdown.get("result")
                       if isinstance(shutdown.get("result"), dict) else {})
    if shutdown_result.get("stopped") is not True:
        return _fail(
            healthy=False, status="broken",
            code="sidecar_broken",
            message="sidecar shutdown 未确认停止",
            detail=detail, protocol=protocol, gm_version=gm_version,
            capabilities=capabilities, installable=True)
    if proc.returncode not in (0, None):
        return _fail(
            healthy=False, status="broken",
            code="sidecar_broken",
            message=f"sidecar 探测进程异常退出（exit={proc.returncode}）",
            detail=detail, protocol=protocol, gm_version=gm_version,
            capabilities=capabilities, installable=True)
    return _fail(
        healthy=True, status="healthy", code="", message="",
        detail="", protocol=protocol, gm_version=gm_version,
        capabilities=capabilities, installable=False)


# ── 安装器执行（固定 argv、日志 stderr、环境无凭证、有界超时）────────────────

def _powershell_executable(env: Mapping[str, str] | None = None) -> str:
    env_map = _effective_env(env)
    root = str(env_map.get("SystemRoot") or env_map.get("WINDIR") or "").strip()
    if root:
        candidate = _join_path(
            root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
        if os.path.isfile(candidate):
            return candidate
    return "powershell.exe"


def _installer_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    child_env = _scrubbed_env(env)
    child_env["DQ_WINDOWS_SIDECAR_NO_PAUSE"] = "1"
    return child_env


def _emit_log(text: str, log_stream: Any,
              secret_values: tuple[str, ...] | list[str] = ()) -> None:
    if log_stream is None or not text:
        return
    safe = _redact_text(text, secret_values)
    if not safe.strip():
        return
    if len(safe) > _LOG_LIMIT_CHARS:
        safe = "...(truncated)...\n" + safe[-_LOG_LIMIT_CHARS:]
    try:
        log_stream.write(safe)
        if not safe.endswith("\n"):
            log_stream.write("\n")
        log_stream.flush()
    except Exception:  # noqa: BLE001
        pass


def _install_dir_parts(install_dir: str) -> tuple[str, str, str]:
    normalized = os.path.normpath(str(install_dir))
    parent = os.path.dirname(normalized) or "."
    identifier = hashlib.sha256(
        os.path.normcase(normalized).encode("utf-8")).hexdigest()[:24]
    return normalized, parent, identifier


def _incomplete_marker_path(install_dir: str) -> str:
    _normalized, parent, identifier = _install_dir_parts(install_dir)
    return os.path.join(
        parent, INSTALL_LOCK_DIR,
        f"sidecar_setup__{identifier}.incomplete.json")


def _mark_install_incomplete(install_dir: str, reason: str) -> str:
    marker = _incomplete_marker_path(install_dir)
    try:
        os.makedirs(os.path.dirname(marker), exist_ok=True)
        with open(marker, "w", encoding="utf-8") as handle:
            json.dump({"schema": 1, "reason": str(reason or "unknown"),
                       "created_at": int(time.time())}, handle)
    except OSError:
        pass
    return marker


def _clear_incomplete_marker(install_dir: str) -> None:
    try:
        os.unlink(_incomplete_marker_path(install_dir))
    except OSError:
        pass


def _run_windows_installer(install_dir: str, *,
                           env: Mapping[str, str] | None = None,
                           log_stream: Any = None,
                           timeout: float | None = None,
                           secret_values: tuple[str, ...] | list[str] = ()
                           ) -> dict:
    stream = sys.stderr if log_stream is None else log_stream
    bound = INSTALL_TIMEOUT_SECONDS if timeout is None else float(timeout)
    tmp_dir = Path(tempfile.mkdtemp(prefix="dq-gm-sidecar-installer-"))
    try:
        materialized = materialize_installer_bundle(tmp_dir)
        ps1 = materialized["setup_jimeng_sidecar_windows.ps1"]
        powershell = _powershell_executable(env)
        argv = [
            powershell, "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-File", str(ps1),
            "-InstallDir", str(install_dir),
        ]
        kwargs: dict[str, Any] = dict(
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8",
            errors="replace", env=_installer_env(env), cwd=str(tmp_dir),
            close_fds=True,
        )
        if os.name == "nt":  # pragma: no cover - Windows
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(argv, **kwargs)
        except OSError as exc:
            return {
                "ok": False, "error_code": "sidecar_install_failed",
                "returncode": None,
                "error": (
                    f"无法启动 Windows gm sidecar 安装器"
                    f"（{type(exc).__name__}）；请确认 PowerShell 可用、UAC/"
                    "权限满足，或按部署文档手动安装。文档：" + SETUP_DOC_URL),
            }
        try:
            out, err = proc.communicate(timeout=bound)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                out, err = proc.communicate(timeout=5.0)
            except Exception:  # noqa: BLE001
                out, err = "", ""
            _emit_logs(out, err, stream, secret_values)
            marker = _mark_install_incomplete(install_dir, "timeout")
            return {
                "ok": False, "error_code": "sidecar_install_timeout",
                "returncode": None, "incomplete_marker": marker,
                "error": (
                    f"Windows gm sidecar 安装超时（>{bound:g}s），已终止直接安装"
                    "进程并保留未完成标记；如 PowerShell 派生的安装子进程仍在"
                    "运行，后续自动安装会被阻止；请确认无残留后删除标记或按文档"
                    f"手动处理（标记：{marker}）。文档：{SETUP_DOC_URL}"),
            }
        except KeyboardInterrupt:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                out, err = proc.communicate(timeout=5.0)
            except Exception:  # noqa: BLE001
                out, err = "", ""
            _emit_logs(out, err, stream, secret_values)
            marker = _mark_install_incomplete(install_dir, "interrupted")
            return {
                "ok": False, "error_code": "sidecar_install_interrupted",
                "returncode": None, "incomplete_marker": marker,
                "error": (
                    "Windows gm sidecar 安装被中断；已终止直接安装进程并保留"
                    "未完成标记；如仍有安装子进程，下一次自动安装会被阻止；"
                    f"请确认无残留后删除标记或按文档手动处理（标记：{marker}）。"
                    f"文档：{SETUP_DOC_URL}"),
            }
        _emit_logs(out, err, stream, secret_values)
        code = proc.returncode
        if code != 0:
            return {
                "ok": False, "error_code": "sidecar_install_failed",
                "returncode": code,
                "error": (
                    f"Windows gm sidecar 安装器失败（退出码 {code}）；请检查 "
                    "UAC/网络/VC++ 重启需求并按安装日志诊断后重试。文档："
                    + SETUP_DOC_URL),
            }
        return {"ok": True, "returncode": 0}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _emit_logs(out: Any, err: Any, log_stream: Any,
               secret_values: tuple[str, ...] | list[str]) -> None:
    chunks = [str(text) for text in (out, err) if text]
    if not chunks:
        return
    _emit_log("\n".join(chunks), log_stream, secret_values)


# ── 并发安装锁（按安装目录串行，位于安装目录外）─────────────────────────────

@contextlib.contextmanager
def _install_lock(install_dir: str, *, timeout: float | None = None):
    from dragon_quant.infra.storage.resource_locks import resource_lock

    _normalized, parent, identifier = _install_dir_parts(install_dir)
    budget = INSTALL_LOCK_TIMEOUT_SECONDS if timeout is None else float(timeout)
    with resource_lock(
            "sidecar_setup", identifier, root=parent, timeout=budget,
            lock_dir=INSTALL_LOCK_DIR):
        yield


# ── Windows 同用户进程在用检查（只读，不杀进程/不回传命令行）────────────

_PROCESS_CHECK_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
$py = [System.IO.Path]::GetFullPath($env:DQ_SIDECAR_CHECK_PY)
$sc = [System.IO.Path]::GetFullPath($env:DQ_SIDECAR_CHECK_SCRIPT)
$norm = { param([string]$p)
  if (-not $p) { return '' }
  $s = $p.Replace('/', [string][char]92)
  return $s.Trim([char]34).ToLowerInvariant()
}
$pyN = & $norm $py
$scN = & $norm $sc
$found = New-Object System.Collections.ArrayList
$selfPid = 0
if ($env:DQ_SIDECAR_CHECK_EXCLUDE_PID) { $selfPid = [int]$env:DQ_SIDECAR_CHECK_EXCLUDE_PID }
foreach ($proc in @(Get-CimInstance Win32_Process -ErrorAction Stop)) {
  if ($proc.ProcessId -eq $PID -or $proc.ProcessId -eq $selfPid) { continue }
  $exe = ''
  if ($proc.ExecutablePath) { $exe = & $norm $proc.ExecutablePath }
  $cmd = ''
  if ($proc.CommandLine) { $cmd = & $norm $proc.CommandLine }
  $match = ''
  if ($exe -ne '' -and $exe -eq $pyN) { $match = 'exe' }
  elseif ($cmd -ne '' -and $cmd.Contains($scN)) { $match = 'cmd' }
  if ($match -ne '') { [void]$found.Add(@{ pid = [int]$proc.ProcessId; match = $match }) }
}
if ($found.Count -eq 0) { '[]' } else { ConvertTo-Json -InputObject @($found) -Compress }
'''


def _windows_process_runner(argv: list[str], child_env: dict[str, str]):
    kwargs: dict[str, Any] = dict(
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8",
        errors="replace", env=child_env, close_fds=True,
        timeout=PROCESS_CHECK_TIMEOUT_SECONDS,
    )
    if os.name == "nt":  # pragma: no cover - Windows
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(argv, **kwargs)


def windows_sidecar_processes(
        install_dir: str, *, env: Mapping[str, str] | None = None,
        runner: Callable[[list[str], dict[str, str]], Any] | None = None
) -> dict:
    """只读检测同用户进程是否在使用默认安装（仅返回匹配 PID，不回传命令行）。"""
    if runner is None and os.name != "nt":
        return {
            "known": False, "in_use": False, "pids": [],
            "code": "sidecar_process_check_failed",
            "message": "当前平台不支持 Windows 进程在用检查",
        }
    argv = windows_sidecar_argv(install_dir)
    check_env = _scrubbed_env(env)
    check_env["DQ_SIDECAR_CHECK_PY"] = str(argv[0])
    check_env["DQ_SIDECAR_CHECK_SCRIPT"] = str(argv[-1])
    check_env["DQ_SIDECAR_CHECK_EXCLUDE_PID"] = str(os.getpid())
    powershell = _powershell_executable(env)
    check_argv = [powershell, "-NoProfile", "-NonInteractive",
                  "-Command", _PROCESS_CHECK_SCRIPT]
    try:
        if runner is None:
            result = _windows_process_runner(check_argv, check_env)
        else:
            result = runner(check_argv, check_env)
    except KeyboardInterrupt:
        raise
    except Exception as exc:  # noqa: BLE001
        return {
            "known": False, "in_use": False, "pids": [],
            "code": "sidecar_process_check_failed",
            "message": (
                "无法检查 Windows 同用户进程是否正在使用本地 gm sidecar："
                f"{type(exc).__name__}"),
        }
    if int(getattr(result, "returncode", 1) or 0) != 0:
        return {
            "known": False, "in_use": False, "pids": [],
            "code": "sidecar_process_check_failed",
            "message": (
                "Windows 进程检查命令失败（退出码 "
                f"{getattr(result, 'returncode', 'unknown')}）"),
        }
    stdout = str(getattr(result, "stdout", "") or "").strip()
    try:
        if not stdout:
            rows: Any = []
        else:
            rows = json.loads(stdout)
        if isinstance(rows, dict):
            rows = [rows]
        if not isinstance(rows, list):
            raise ValueError("rows must be list")
        pids: list[int] = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("row must be object")
            pid = row.get("pid")
            if type(pid) is not int or pid <= 0:
                raise ValueError("row pid invalid")
            if pid not in pids:
                pids.append(pid)
    except (ValueError, TypeError):
        return {
            "known": False, "in_use": False, "pids": [],
            "code": "sidecar_process_check_failed",
            "message": "Windows 进程检查输出无法解析",
        }
    return {
        "known": True, "in_use": bool(pids), "pids": sorted(pids),
        "code": "", "message": "",
    }


# ── 生命周期/在用安装检查（只读）─────────────────────────────────────────

def _active_lifecycle_skip_reason(account_id: str) -> str:
    try:
        from dragon_quant.sim_trade import lifecycle

        status = lifecycle.status_account(account_id, configured=True)
    except Exception:  # noqa: BLE001
        return "lifecycle_unreadable"
    state = str(status.get("state") or "")
    if status.get("pending_stop") or state in _ACTIVE_SKIP_STATES:
        return f"lifecycle_{state or 'active'}"
    return ""


def _active_default_sidecar_other_accounts(
        current_account_id: str) -> list[dict]:
    try:
        from dragon_quant.sim_trade import lifecycle
    except Exception:  # noqa: BLE001
        return []
    try:
        root = lifecycle.lifecycle_dir()
    except Exception:  # noqa: BLE001
        return []
    if not root.exists():
        return []
    active: list[dict] = []
    for path in sorted(root.glob("*.json")):
        if path.name.endswith(".stop.json"):
            continue
        try:
            record, corrupt = lifecycle._read_json(path)
        except Exception:  # noqa: BLE001
            continue
        if corrupt or not isinstance(record, dict):
            continue
        account = str(record.get("account_id") or "")
        if not account or account == str(current_account_id or ""):
            continue
        valid, _reason = lifecycle._valid_record(record, account)
        if not valid:
            continue
        try:
            info = lifecycle._evaluate(account, record)
        except Exception:  # noqa: BLE001
            continue
        if not info.get("active"):
            continue
        frozen = record.get("frozen") if isinstance(
            record.get("frozen"), dict) else {}
        frozen_cfg = frozen.get("config") if isinstance(
            frozen.get("config"), dict) else {}
        if str(frozen_cfg.get("sidecar_cmd") or "").strip():
            continue
        active.append({
            "account_id": account,
            "state": str(info.get("effective_state")
                         or record.get("state") or ""),
            "run_id": str(record.get("run_id") or ""),
        })
    return active


# ── 安装授权（交互默认 Y；非交互/--json 需 --yes）──────────────────────────

def _stdio_is_tty() -> bool:
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except Exception:  # noqa: BLE001
        return False


def _default_prompt(prompt: str) -> str | None:
    try:
        sys.stderr.write(prompt)
        sys.stderr.flush()
    except Exception:  # noqa: BLE001
        pass
    try:
        line = sys.stdin.readline()
    except Exception:  # noqa: BLE001
        return None
    if line == "":
        return None
    return line


def _authorize_windows_install(
        *, probe: dict, install_dir: str, assume_yes: bool, as_json: bool,
        interactive: bool | None, prompt_fn: Callable[[str], str | None] | None
) -> dict:
    if assume_yes:
        return {"ok": True, "authorization": "yes_flag"}
    is_tty = _stdio_is_tty() if interactive is None else bool(interactive)
    if is_tty and not as_json:
        prompt = (
            f"检测到 Windows 本地 gm sidecar 不可用（{probe.get('code') or 'unknown'}: "
            f"{probe.get('message') or ''}）。是否现在自动安装/修复到 {install_dir}？"
            "[Y/n] ")
        asker = prompt_fn or _default_prompt
        try:
            answer = asker(prompt)
        except Exception:  # noqa: BLE001
            answer = None
        if answer is None:
            return {
                "ok": False, "authorization": "interactive_eof",
                "error_code": "sidecar_setup_declined",
                "error": (
                    "未获得自动安装确认（输入结束）；可稍后运行 `dragon-quant "
                    "sim-trade start --yes` 或在交互终端确认，或按部署文档手动"
                    "安装。文档：" + SETUP_DOC_URL),
            }
        text = str(answer).strip().lower()
        if text in ("", "y", "yes"):
            return {"ok": True, "authorization": "interactive_yes"}
        return {
            "ok": False, "authorization": "interactive_declined",
            "error_code": "sidecar_setup_declined",
            "error": (
                "已拒绝自动安装 Windows 本地 gm sidecar；可稍后运行 "
                "`dragon-quant sim-trade start --yes` 或按部署文档手动安装。"
                "文档：" + SETUP_DOC_URL),
        }
    return {
        "ok": False, "authorization": "missing_yes",
        "error_code": "sidecar_setup_authorization_required",
        "error": (
            "自动安装 Windows 本地 gm sidecar 需要授权：非交互或 --json 模式"
            "请加 --yes（例如 `dragon-quant sim-trade start --yes --json`），"
            "或在交互终端确认，或按部署文档手动安装。文档：" + SETUP_DOC_URL),
    }


def _public_probe(probe: dict | None) -> dict | None:
    if not isinstance(probe, dict):
        return None
    return {
        "healthy": bool(probe.get("healthy")),
        "status": str(probe.get("status") or ""),
        "code": str(probe.get("code") or ""),
        "message": str(probe.get("message") or ""),
        "detail": str(probe.get("detail") or ""),
        "protocol": probe.get("protocol"),
        "gm_version": str(probe.get("gm_version") or ""),
        "capabilities": list(probe.get("capabilities") or []),
        "installable": _probe_installable(probe),
        "source_status": str(probe.get("source_status") or ""),
        "source_mismatch_files": list(
            probe.get("source_mismatch_files") or []),
        "source_evidence": dict(probe.get("source_evidence") or {}),
        "install_dir": str(probe.get("install_dir") or ""),
    }


# ── 统一 preflight（start / 非 dry-run run 调用）────────────────────────────

def _non_installable_probe_error(probe: Mapping[str, Any]) -> tuple[str, str]:
    code = str(probe.get("code") or "sidecar_probe_failed")
    message = str(probe.get("message") or "未知探测失败")
    error = (
        "Windows 本地 gm sidecar 探测未确认可自动修复的缺失/已知不兼容/"
        f"确证损坏（{code}: {message}）；这是未知或临时性失败，未自动安装"
        "或修改本地安装；请检查安装目录权限、进程占用与重试，或按部署"
        "文档手动排查。文档：" + SETUP_DOC_URL)
    return code, error


def preflight_sidecar_setup(
        cfg, *, action: str = "start", assume_yes: bool = False,
        as_json: bool = False, platform: str | None = None,
        env: Mapping[str, str] | None = None,
        interactive: bool | None = None,
        prompt_fn: Callable[[str], str | None] | None = None,
        probe_fn: Callable[..., dict] | None = None,
        install_fn: Callable[..., dict] | None = None,
        log_stream: Any = None,
        probe_timeout: float | None = None,
        install_timeout: float | None = None,
        lock_timeout: float | None = None,
) -> dict:
    """按平台路由准备 sidecar；仅 Windows 默认本地安装可能探测/安装。"""
    sidecar_cmd = str(getattr(cfg, "sidecar_cmd", "") or "").strip()
    plat = str(platform or platform_name()).lower()
    account_id = str(getattr(cfg, "account_id", "") or "")
    base: dict[str, Any] = {
        "action": action,
        "platform": plat,
        "mode": "",
        "doc_url": SETUP_DOC_URL,
        "performed": False,
        "probed": False,
        "install_attempted": False,
        "installed": False,
        "setup_required": False,
        "skipped": "",
        "authorization": "",
        "install_dir": "",
        "probe": None,
    }
    if sidecar_cmd:
        return {
            **base, "ok": True, "mode": "explicit",
            "skipped": "explicit_sidecar_cmd",
        }
    if plat == "darwin":
        skip = (_active_lifecycle_skip_reason(account_id)
                if action in ("start", "run") else "")
        if skip:
            return {
                **base, "ok": True, "mode": "darwin_default", "skipped": skip,
            }
        return {
            **base, "ok": False, "mode": "darwin_default",
            "setup_required": True,
            "error_code": "sidecar_setup_required",
            "error": _setup_required_error_message("darwin"),
        }
    if not plat.startswith("win"):
        return {
            **base, "ok": True, "mode": "posix_default",
            "skipped": "platform_default_unchanged",
        }

    # Windows 默认本地 sidecar 路径。
    skip = (_active_lifecycle_skip_reason(account_id)
            if action in ("start", "run") else "")
    if skip:
        return {
            **base, "ok": True, "mode": "windows_local", "skipped": skip,
        }
    arch = windows_arch(env)
    if not windows_arch_supported(env):
        return {
            **base, "ok": False, "mode": "windows_local",
            "setup_required": True,
            "error_code": "sidecar_platform_unsupported",
            "error": (
                f"仅支持 x64 Windows（当前架构: {arch or 'unknown'}）；"
                "拒绝在 32 位或 ARM64 上安装 x64 gm sidecar；如已自行配置 "
                "sidecar_cmd 可继续由你自行提供命令。文档：" + SETUP_DOC_URL),
        }
    install_dir = windows_install_dir(env)
    if not install_dir:
        return {
            **base, "ok": False, "mode": "windows_local",
            "setup_required": True,
            "error_code": "sidecar_setup_path_unavailable",
            "error": (
                "无法确定 Windows 用户 LOCALAPPDATA，无法定位默认 gm sidecar "
                "安装目录；请显式设置 sidecar_cmd 或按部署文档手动安装。文档："
                + SETUP_DOC_URL),
        }
    base["install_dir"] = install_dir
    secrets = _secret_values(cfg, env)
    probe_call = probe_fn or probe_windows_sidecar
    probe_kwargs: dict[str, Any] = {
        "install_dir": install_dir, "env": env, "secret_values": secrets,
    }
    if probe_timeout is not None:
        probe_kwargs["timeout"] = probe_timeout

    def _probe() -> dict:
        return probe_call(**probe_kwargs)

    first = _probe()
    base["performed"] = True
    base["probed"] = True
    base["probe"] = _public_probe(first)
    if first.get("healthy"):
        return {**base, "ok": True, "mode": "windows_local"}
    if not _probe_installable(first):
        code, error = _non_installable_probe_error(first)
        return {
            **base, "ok": False, "mode": "windows_local",
            "setup_required": True, "error_code": code, "error": error,
        }

    auth = _authorize_windows_install(
        probe=first, install_dir=install_dir, assume_yes=assume_yes,
        as_json=as_json, interactive=interactive, prompt_fn=prompt_fn)
    base["authorization"] = str(auth.get("authorization") or "")
    if not auth.get("ok"):
        return {
            **base, "ok": False, "mode": "windows_local",
            "setup_required": True,
            "error_code": auth.get("error_code"),
            "error": auth.get("error"),
        }

    runner = install_fn or _run_windows_installer
    try:
        with _install_lock(install_dir, timeout=lock_timeout):
            recheck = _probe()
            base["probe"] = _public_probe(recheck)
            if recheck.get("healthy"):
                _clear_incomplete_marker(install_dir)
                return {
                    **base, "ok": True, "mode": "windows_local",
                    "skipped": "became_healthy",
                }
            if not _probe_installable(recheck):
                code, error = _non_installable_probe_error(recheck)
                return {
                    **base, "ok": False, "mode": "windows_local",
                    "setup_required": True, "error_code": code,
                    "error": error,
                }
            same_skip = (_active_lifecycle_skip_reason(account_id)
                         if action in ("start", "run") else "")
            if same_skip:
                return {
                    **base, "ok": True, "mode": "windows_local",
                    "skipped": same_skip,
                }
            marker = _incomplete_marker_path(install_dir)
            if os.path.exists(marker):
                return {
                    **base, "ok": False, "mode": "windows_local",
                    "setup_required": True,
                    "error_code": "sidecar_install_incomplete",
                    "error": (
                        "检测到上一次 Windows gm sidecar 安装被超时/中断，"
                        "可能仍有未结束安装；为避免覆盖未结束安装，拒绝本次"
                        f"自动安装；请确认无残留安装进程后删除标记"
                        f"（{marker}）或按部署文档手动处理。文档："
                        + SETUP_DOC_URL),
                }
            in_use = _active_default_sidecar_other_accounts(account_id)
            if in_use:
                first_use = in_use[0]
                return {
                    **base, "ok": False, "mode": "windows_local",
                    "setup_required": True,
                    "error_code": "sidecar_install_in_use",
                    "error": (
                        "检测到其他账户活跃运行正在使用 Windows 本地 gm sidecar"
                        f"（account={first_use.get('account_id')}, "
                        f"state={first_use.get('state')}）；为避免修复/覆盖在用"
                        "安装，拒绝自动安装；请先停止该运行、改用显式 "
                        "sidecar_cmd 或按部署文档手动隔离安装。文档："
                        + SETUP_DOC_URL),
                }
            if os.path.exists(install_dir):
                process = windows_sidecar_processes(install_dir, env=env)
                if not process.get("known"):
                    return {
                        **base, "ok": False, "mode": "windows_local",
                        "setup_required": True,
                        "error_code": "sidecar_process_check_failed",
                        "error": (
                            "无法确认是否有 Windows 同用户进程正在使用默认"
                            "本地 gm sidecar"
                            f"（{process.get('message') or '进程检查失败'}）；"
                            "为避免覆盖在用安装，拒绝自动修复；请先手动确认"
                            "并停止相关 sidecar/安装进程后重试，或按部署文档"
                            "手动处理。文档：" + SETUP_DOC_URL),
                    }
                if process.get("in_use"):
                    pids = ", ".join(str(pid) for pid in
                                     (process.get("pids") or []))
                    return {
                        **base, "ok": False, "mode": "windows_local",
                        "setup_required": True,
                        "error_code": "sidecar_install_in_use",
                        "error": (
                            "检测到 Windows 同用户进程正在使用默认本地 gm "
                            f"sidecar（pid: {pids or '未知'}）；为避免覆盖在用"
                            "安装，拒绝自动修复（不杀进程）；请先停止相关"
                            "运行，或按部署文档手动处理。文档：" + SETUP_DOC_URL),
                    }
            base["install_attempted"] = True
            install_kwargs: dict[str, Any] = {
                "install_dir": install_dir, "env": env,
                "log_stream": log_stream, "secret_values": secrets,
            }
            if install_timeout is not None:
                install_kwargs["timeout"] = install_timeout
            installed = runner(**install_kwargs)
            if not installed.get("ok"):
                return {
                    **base, "ok": False, "mode": "windows_local",
                    "setup_required": True,
                    "error_code": str(installed.get("error_code")
                                      or "sidecar_install_failed"),
                    "error": str(installed.get("error")
                                 or "Windows gm sidecar 安装失败"),
                    "returncode": installed.get("returncode"),
                }
            verified = _probe()
            base["probe"] = _public_probe(verified)
            if not verified.get("healthy"):
                return {
                    **base, "ok": False, "mode": "windows_local",
                    "setup_required": True,
                    "error_code": "sidecar_install_verify_failed",
                    "error": (
                        "Windows gm sidecar 安装器返回成功，但独立重新探测未"
                        "通过："
                        f"{verified.get('code') or 'unknown'}: "
                        f"{verified.get('message') or ''}；请按部署文档检查"
                        "安装日志/权限或手动重装。文档：" + SETUP_DOC_URL),
                }
            _clear_incomplete_marker(install_dir)
            return {
                **base, "ok": True, "mode": "windows_local",
                "installed": True,
            }
    except Exception as exc:  # noqa: BLE001
        from dragon_quant.infra.storage.resource_locks import LockBusy

        if isinstance(exc, LockBusy):
            return {
                **base, "ok": False, "mode": "windows_local",
                "setup_required": True,
                "error_code": "sidecar_setup_busy",
                "error": (
                    "Windows 本地 gm sidecar 安装锁等待超时：另一个安装/修复"
                    "仍在进行，请稍后重试，或按部署文档手动安装。文档："
                    + SETUP_DOC_URL),
            }
        if isinstance(exc, OSError):
            return {
                **base, "ok": False, "mode": "windows_local",
                "setup_required": True,
                "error_code": "sidecar_install_lock_failed",
                "error": (
                    "无法获取 Windows gm sidecar 安装资源锁："
                    f"{type(exc).__name__}；请检查目录权限，或按部署文档"
                    "手动安装。文档：" + SETUP_DOC_URL),
            }
        raise


def check_windows_default_sidecar(
        cfg, *, platform: str | None = None,
        env: Mapping[str, str] | None = None,
        probe_timeout: float | None = None,
        probe_fn: Callable[..., dict] | None = None) -> dict | None:
    """check 默认 Windows（无显式 sidecar_cmd）的只读健康/源兼容验证。

    显式 sidecar_cmd、自定义命令或非 Windows 返回 None 交回原有路径；
    不安装、不 login、不改配置，账号锁/忙语义由调用方保留。
    """
    sidecar_cmd = str(getattr(cfg, "sidecar_cmd", "") or "").strip()
    plat = str(platform or platform_name()).lower()
    if sidecar_cmd or not plat.startswith("win"):
        return None
    arch = windows_arch(env)
    if not windows_arch_supported(env):
        return {
            "ok": False, "error_code": "sidecar_platform_unsupported",
            "doc_url": SETUP_DOC_URL,
            "error": (
                f"仅支持 x64 Windows（当前架构: {arch or 'unknown'}）；"
                "拒绝在 32 位或 ARM64 上安装 x64 gm sidecar；如已自行配置 "
                "sidecar_cmd 可继续由你自行提供命令。文档：" + SETUP_DOC_URL),
            "probe": None, "install_dir": "",
        }
    install_dir = windows_install_dir(env)
    if not install_dir:
        return {
            "ok": False, "error_code": "sidecar_setup_path_unavailable",
            "doc_url": SETUP_DOC_URL,
            "error": (
                "无法确定 Windows 用户 LOCALAPPDATA，无法定位默认 gm sidecar "
                "安装目录；请显式设置 sidecar_cmd 或按部署文档手动安装。文档："
                + SETUP_DOC_URL),
            "probe": None, "install_dir": "",
        }
    probe_call = probe_fn or probe_windows_sidecar
    secrets = _secret_values(cfg, env)
    probe_kwargs: dict[str, Any] = {
        "install_dir": install_dir, "env": env, "secret_values": secrets,
    }
    if probe_timeout is not None:
        probe_kwargs["timeout"] = probe_timeout
    probe = probe_call(**probe_kwargs)
    public = _public_probe(probe)
    if probe.get("healthy"):
        return {
            "ok": True, "error_code": "", "error": "",
            "doc_url": SETUP_DOC_URL, "probe": public,
            "install_dir": install_dir, "installable": False,
        }
    code = str(probe.get("code") or "sidecar_probe_failed")
    installable = _probe_installable(probe)
    if code == "sidecar_not_installed":
        error_code = "sidecar_setup_required"
        error = _setup_required_error_message("win32")
    elif not installable:
        error_code, error = _non_installable_probe_error(probe)
    else:
        error_code = code
        reason = str(probe.get("message") or code)
        if code == "sidecar_source_mismatch":
            error = (
                reason + "；请通过 `dragon-quant sim-trade start --yes`"
                "（或交互确认）安装/修复，或按部署文档手动更新。文档："
                + SETUP_DOC_URL)
        else:
            error = (
                f"Windows 本地 gm sidecar 未通过只读健康/版本验证"
                f"（{code}: {reason}）；check 不自动安装，请按部署文档修复。"
                "文档：" + SETUP_DOC_URL)
    return {
        "ok": False, "error_code": error_code, "error": error,
        "doc_url": SETUP_DOC_URL, "probe": public,
        "install_dir": install_dir, "installable": installable,
    }
