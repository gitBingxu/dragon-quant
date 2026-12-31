"""跨平台 sidecar 自动准备（平台路由/Windows 探测安装/macOS 提示/发布资源）。"""

from __future__ import annotations

import concurrent.futures
import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.clock import FixedClock
from dragon_quant.sim_trade import lifecycle, sidecar_setup
from dragon_quant.sim_trade import main as sim_main
from dragon_quant.sim_trade.broker import BrokerError
from dragon_quant.sim_trade.config import SimAccountConfig
from dragon_quant.sim_trade.jimeng import JimengSidecarBroker

REPO = Path(__file__).resolve().parents[2]
PACKAGE_DIR = REPO / "dragon_quant" / "sim_trade"
FAKE_SIDECAR = REPO / "dragon_quant" / "tests" / "e2e" / "fixtures" / "fake_jimeng_sidecar.py"
TOKEN = "tok-sidecar-setup-secret-1234"


_REAL_OTHER_ACCOUNT_SCAN = sidecar_setup._active_default_sidecar_other_accounts
_REAL_CANONICAL_BYTES = sidecar_setup.canonical_sidecar_bytes
_REAL_PROCESS_CHECK = sidecar_setup.windows_sidecar_processes
_FAKE_STUB_BYTES = b"# fake gm_strategy_stub for sidecar tests\n"
_DEFAULT_FAKE_SCRIPT = FAKE_SIDECAR.read_bytes().replace(
    b"fake-3.0.194", b"3.0.194")
_TEST_SOURCE_BYTES: dict[str, bytes] = {
    "jimeng_sidecar.py": _DEFAULT_FAKE_SCRIPT,
    "gm_strategy_stub.py": _FAKE_STUB_BYTES,
}


@pytest.fixture(autouse=True)
def _isolate_config_path(monkeypatch, tmp_path):
    from dragon_quant.sim_trade import config as sim_config

    monkeypatch.setattr(
        sim_config, "config_path",
        lambda: tmp_path / "secrets" / "sim_trade.json")


@pytest.fixture(autouse=True)
def _isolate_other_active_scan(monkeypatch):
    # 同进程其他单测可能在共享生命周期目录留下活跃记录；默认只验证
    # 当前用例自建记录，专用在用安装测试会恢复真实扫描函数。
    monkeypatch.setattr(
        sidecar_setup, "_active_default_sidecar_other_accounts",
        lambda _account_id: [])


@pytest.fixture(autouse=True)
def _isolate_sidecar_source_and_process_seams(monkeypatch):
    # fake sidecar 测试 seam：默认 canonical 源跟随测试安装内容；专用源兼容
    # 测试会恢复真实 canonical_sidecar_bytes。进程检查默认无在用进程，
    # 专用进程检查测试会注入 runner/恢复真实函数。
    _TEST_SOURCE_BYTES.clear()
    _TEST_SOURCE_BYTES.update({
        "jimeng_sidecar.py": _DEFAULT_FAKE_SCRIPT,
        "gm_strategy_stub.py": _FAKE_STUB_BYTES,
    })
    monkeypatch.setattr(
        sidecar_setup, "canonical_sidecar_bytes",
        lambda: dict(_TEST_SOURCE_BYTES))
    monkeypatch.setattr(
        sidecar_setup, "windows_sidecar_processes",
        lambda *args, **kwargs: {
            "known": True, "in_use": False, "pids": [],
            "code": "", "message": ""})


@contextlib.contextmanager
def _fixed_clock(moment: str):
    previous = runtime_clock.set_clock(
        FixedClock(datetime.fromisoformat(moment)))
    try:
        yield
    finally:
        runtime_clock.set_clock(previous)


def _cfg(**overrides) -> SimAccountConfig:
    base = dict(account_id="acct-sidecar-setup", token=TOKEN,
                strategy_id="strat-sidecar-setup",
                endpoint="127.0.0.1:7001", sidecar_cmd="")
    base.update(overrides)
    return SimAccountConfig(**base)


def _win_env(monkeypatch, tmp_path, *, arch: str = "AMD64") -> dict:
    appdata = tmp_path / "Local AppData" / "John Doe"
    appdata.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(sidecar_setup, "platform_name", lambda: "win32")
    monkeypatch.setattr(sidecar_setup, "_join_path", os.path.join)
    return {
        "LOCALAPPDATA": str(appdata),
        "PROCESSOR_ARCHITECTURE": arch,
        "PROCESSOR_ARCHITEW6432": "",
        "USERPROFILE": str(tmp_path / "profile"),
    }


def _install_dir_for(env: dict) -> Path:
    return Path(env["LOCALAPPDATA"]) / sidecar_setup.DEFAULT_INSTALL_DIR_NAME


def _make_install(install_dir: Path, *, version: str = "3.0.194",
                  script: str | None = None,
                  stub: str | bytes | None = None,
                  set_canonical: bool = True) -> None:
    install_dir = Path(install_dir)
    scripts = install_dir / ".venv" / "Scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    python_exe = scripts / "python.exe"
    if not python_exe.exists():
        python_exe.symlink_to(sys.executable)
    if script is None:
        script = FAKE_SIDECAR.read_text(encoding="utf-8").replace(
            "fake-3.0.194", version)
    script_bytes = script.encode("utf-8")
    stub_bytes = (_FAKE_STUB_BYTES if stub is None else
                  (stub.encode("utf-8") if isinstance(stub, str) else stub))
    (install_dir / "jimeng_sidecar.py").write_bytes(script_bytes)
    (install_dir / "gm_strategy_stub.py").write_bytes(stub_bytes)
    if set_canonical:
        _TEST_SOURCE_BYTES["jimeng_sidecar.py"] = script_bytes
        _TEST_SOURCE_BYTES["gm_strategy_stub.py"] = stub_bytes


def _write_minimal_gm(root: Path) -> None:
    (root / "gm" / "model").mkdir(parents=True)
    (root / "gm" / "__init__.py").write_text(
        "__version__ = '3.0.194'\n", encoding="utf-8")
    (root / "gm" / "__version__.py").write_text(
        "__version__ = '3.0.194'\n", encoding="utf-8")
    (root / "gm" / "model" / "__init__.py").write_text(
        "", encoding="utf-8")
    (root / "gm" / "model" / "storage.py").write_text(
        "from types import SimpleNamespace\n"
        "context = SimpleNamespace(inside_accounts={})\n",
        encoding="utf-8")
    (root / "gm" / "api.py").write_text(
        "from types import SimpleNamespace\n"
        "MODE_LIVE = 2\n"
        "basic = SimpleNamespace()\n"
        "query = SimpleNamespace()\n"
        "trade = SimpleNamespace()\n",
        encoding="utf-8")


def _probe_noise_script(version: str = "3.0.194") -> str:
    caps = json.dumps(list(sidecar_setup.REQUIRED_CAPABILITIES))
    return f'''
import json, sys
print("not-json-noise")
print('{{"id": 99, "ok": true, "result": {{}}}}')
for raw in sys.stdin:
    if not raw.strip():
        continue
    request = json.loads(raw)
    method = request.get("method")
    if method == "hello":
        print(json.dumps({{"id": request["id"], "ok": True, "result": {{
            "protocol": 1, "sdk_available": True,
            "gm_version": {version!r}, "capabilities": {caps}}}}}))
    elif method == "shutdown":
        print(json.dumps({{"id": request["id"], "ok": True,
                           "result": {{"stopped": True}}}}))
        print("trailing noise")
        break
    sys.stdout.flush()
'''


# ── 平台路由与命令优先级 ─────────────────────────────────────────────────

def test_platform_routing_explicit_priority_macos_error_linux_default(monkeypatch):
    # 显式 sidecar_cmd 在各平台始终优先并保持既有 shlex 解析行为。
    ssh_like = shlex.join([
        "ssh", "-T", "-o", "BatchMode=yes", "-o",
        "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=15",
        "-o", "ServerAliveInterval=15", "user@win-host",
        r'cmd.exe /d /c call "C:\Users\John Doe\AppData\Local\dq-gm-sidecar\run-sidecar.cmd"',
    ])
    custom_like = 'custom-sidecar --flag "quoted value" --model gm-3.0.194'
    for plat in ("darwin", "win32", "linux"):
        for command in (ssh_like, custom_like):
            assert sidecar_setup.resolve_sidecar_argv(
                command, platform=plat) == shlex.split(command)

    # macOS 无显式配置：明确结构化缺失错误 + 部署文档链接（不探测/不安装）。
    with pytest.raises(BrokerError) as excinfo:
        sidecar_setup.resolve_sidecar_argv("", platform="darwin")
    assert excinfo.value.code == "sidecar_setup_required"
    assert sidecar_setup.SETUP_DOC_URL in str(excinfo.value)
    assert "Agent" in str(excinfo.value)
    assert "Windows" in str(excinfo.value)
    assert "Docker" not in str(excinfo.value)
    assert "自定义" in str(excinfo.value)

    # 非 Windows/macOS 保留既有默认（当前解释器 + jimeng_sidecar.py）。
    linux_argv = sidecar_setup.resolve_sidecar_argv("", platform="linux")
    assert linux_argv == [
        sys.executable, str(PACKAGE_DIR / "jimeng_sidecar.py")]

    # Windows ARM64/32 位默认明确拒绝；显式自定义仍交给用户。
    for arch in ("ARM64", "x86"):
        env = {"PROCESSOR_ARCHITECTURE": arch, "PROCESSOR_ARCHITEW6432": ""}
        with pytest.raises(BrokerError) as excinfo:
            sidecar_setup.resolve_sidecar_argv(
                "", platform="win32", env=env)
        assert excinfo.value.code == "sidecar_platform_unsupported"
        assert "x64" in str(excinfo.value)
        assert sidecar_setup.SETUP_DOC_URL in str(excinfo.value)
        assert sidecar_setup.resolve_sidecar_argv(
            custom_like, platform="win32", env=env) == shlex.split(custom_like)

    # Windows x64 默认未安装：结构化缺失错误，不自动安装。
    env = {"PROCESSOR_ARCHITECTURE": "AMD64", "PROCESSOR_ARCHITEW6432": "",
           "LOCALAPPDATA": "/nonexistent/Local AppData/John Doe"}
    with pytest.raises(BrokerError) as excinfo:
        sidecar_setup.resolve_sidecar_argv("", platform="win32", env=env)
    assert excinfo.value.code == "sidecar_setup_required"
    assert sidecar_setup.SETUP_DOC_URL in str(excinfo.value)


def test_windows_spaced_path_argv_is_direct_argv_not_shlex(monkeypatch):
    monkeypatch.setattr(sidecar_setup, "platform_name", lambda: "win32")
    monkeypatch.setattr(
        sidecar_setup, "_join_path",
        lambda *parts: sidecar_setup.ntpath.join(*parts))
    env = {"LOCALAPPDATA": r"C:\Users\John Doe\AppData\Local"}
    install_dir = sidecar_setup.windows_install_dir(env)
    assert install_dir == r"C:\Users\John Doe\AppData\Local\dq-gm-sidecar"
    argv = sidecar_setup.windows_sidecar_argv(install_dir)
    assert argv == [
        r"C:\Users\John Doe\AppData\Local\dq-gm-sidecar\.venv\Scripts\python.exe",
        "-X", "utf8", "-u",
        r"C:\Users\John Doe\AppData\Local\dq-gm-sidecar\jimeng_sidecar.py",
    ]
    # 含空格路径保持单个 argv 元素；若经 shlex/cmd 拼接会被拆碎。
    assert " " in argv[0] and len(argv) == 5
    assert shlex.split(" ".join(argv)) != argv


# ── Windows 探测 ─────────────────────────────────────────────────────────

def test_windows_probe_healthy_no_token_login_and_variants(monkeypatch, tmp_path):
    env = _win_env(monkeypatch, tmp_path)
    install_dir = _install_dir_for(env)
    _make_install(install_dir)
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("DQ_FAKE_SIDECAR_MODE", "normal")
    monkeypatch.setenv("DQ_FAKE_SIDECAR_LOG", str(calls))
    monkeypatch.setenv("DQ_JIMENG_TOKEN", TOKEN)
    probe_env = {**env, "DQ_JIMENG_TOKEN": TOKEN}

    result = sidecar_setup.probe_windows_sidecar(
        install_dir=str(install_dir), env=probe_env, timeout=10.0,
        secret_values=(TOKEN,))
    assert result["healthy"] is True
    assert result["status"] == "healthy" and result["code"] == ""
    assert result["protocol"] == 1
    assert result["gm_version"] == "3.0.194"
    for cap in sidecar_setup.REQUIRED_CAPABILITIES:
        assert cap in result["capabilities"]
    methods = [json.loads(line)["method"] for line in
               calls.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert methods == ["hello", "shutdown"]
    assert "login" not in methods
    assert TOKEN not in json.dumps(result, ensure_ascii=False)

    # 缺失安装
    missing = tmp_path / "missing-install"
    result_missing = sidecar_setup.probe_windows_sidecar(
        install_dir=str(missing), env=env, timeout=5.0)
    assert result_missing["healthy"] is False
    assert result_missing["code"] == "sidecar_not_installed"
    assert result_missing["status"] == "missing"

    # 明确不兼容：旧 sidecar 缺少 configured_simulation_account_v1
    monkeypatch.setenv("DQ_FAKE_SIDECAR_MODE", "old_no_configured")
    old = sidecar_setup.probe_windows_sidecar(
        install_dir=str(install_dir), env=env, timeout=10.0)
    assert old["healthy"] is False
    assert old["code"] == "sidecar_outdated"
    assert "configured_simulation_account_v1" in old["message"]

    # sdk 缺失（明确不兼容）
    monkeypatch.setenv("DQ_FAKE_SIDECAR_MODE", "sdk_missing")
    sdk_missing = sidecar_setup.probe_windows_sidecar(
        install_dir=str(install_dir), env=env, timeout=10.0)
    assert sdk_missing["healthy"] is False
    assert sdk_missing["code"] == "sdk_missing"

    # 版本不符
    monkeypatch.setenv("DQ_FAKE_SIDECAR_MODE", "normal")
    other_version_dir = tmp_path / "other-version"
    _make_install(other_version_dir, version="3.0.193")
    version = sidecar_setup.probe_windows_sidecar(
        install_dir=str(other_version_dir), env=env, timeout=10.0)
    assert version["healthy"] is False
    assert version["code"] == "sidecar_version_mismatch"

    # 噪声/非 JSON 行被安全忽略；有效协议响应可用
    noisy_dir = tmp_path / "noisy"
    _make_install(noisy_dir, script=_probe_noise_script())
    noisy = sidecar_setup.probe_windows_sidecar(
        install_dir=str(noisy_dir), env=env, timeout=10.0)
    assert noisy["healthy"] is True

    # 损坏脚本（无有效 hello）
    broken_dir = tmp_path / "broken"
    _make_install(broken_dir, script="print('broken')\n")
    broken = sidecar_setup.probe_windows_sidecar(
        install_dir=str(broken_dir), env=env, timeout=10.0)
    assert broken["healthy"] is False
    assert broken["code"] in ("sidecar_probe_failed", "sidecar_broken")

    # 有界超时（不会无限等待挂起 sidecar）
    hang_dir = tmp_path / "hang"
    _make_install(hang_dir, script="import time\ntime.sleep(10)\n")
    started = time.monotonic()
    hang = sidecar_setup.probe_windows_sidecar(
        install_dir=str(hang_dir), env=env, timeout=0.2)
    assert hang["healthy"] is False
    assert hang["code"] == "sidecar_probe_timeout"
    assert time.monotonic() - started < 5.0


def test_scrubbed_env_removes_credentials():
    scrubbed = sidecar_setup._scrubbed_env({
        "DQ_JIMENG_TOKEN": "tok-1",
        "DQ_JIMENG_ACCOUNT_ID": "acct-1",
        "MY_API_KEY": "k",
        "NORMAL_VAR": "keep",
        "SystemRoot": r"C:\Windows",
    })
    assert "DQ_JIMENG_TOKEN" not in scrubbed
    assert "DQ_JIMENG_ACCOUNT_ID" not in scrubbed
    assert "MY_API_KEY" not in scrubbed
    assert scrubbed["NORMAL_VAR"] == "keep"
    assert scrubbed["SystemRoot"] == r"C:\Windows"


# ── broker 默认解析 / 预检 / 安装 ────────────────────────────────────────

def test_broker_default_windows_healthy_and_macos_structured_error(monkeypatch, tmp_path):
    env = _win_env(monkeypatch, tmp_path)
    install_dir = _install_dir_for(env)
    _make_install(install_dir)
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("DQ_FAKE_SIDECAR_MODE", "normal")
    monkeypatch.setenv("DQ_FAKE_SIDECAR_LOG", str(calls))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    cfg = _cfg()
    with JimengSidecarBroker(cfg, login_timeout=15.0) as broker:
        assert broker.protocol_version == 1
        assert broker.gm_version == "3.0.194"
        assert broker.get_cash()["account_id"] == cfg.account_id
    methods = [json.loads(line)["method"] for line in
               calls.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert methods[0] == "hello" and "login" in methods
    assert methods[-1] == "shutdown"
    assert TOKEN not in calls.read_text(encoding="utf-8")

    # macOS 无显式配置：broker.connect 直接结构化缺失错误，不启动子进程。
    monkeypatch.setattr(sidecar_setup, "platform_name", lambda: "darwin")
    def _no_popen(*args, **kwargs):  # pragma: no cover - 不应被调用
        raise AssertionError("macOS 默认不应启动 sidecar 子进程")
    monkeypatch.setattr(sidecar_setup.subprocess, "Popen", _no_popen)
    with pytest.raises(BrokerError) as excinfo:
        JimengSidecarBroker(_cfg()).connect()
    assert excinfo.value.code == "sidecar_setup_required"
    assert sidecar_setup.SETUP_DOC_URL in str(excinfo.value)


def test_preflight_windows_healthy_skips_install_no_config_change(monkeypatch, tmp_path):
    env = _win_env(monkeypatch, tmp_path)
    install_dir = _install_dir_for(env)
    _make_install(install_dir)
    monkeypatch.setenv("DQ_FAKE_SIDECAR_MODE", "normal")
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("DQ_FAKE_SIDECAR_LOG", str(calls))

    def _forbidden_install(**_kwargs):
        raise AssertionError("健康安装不得调用安装器")

    result = sidecar_setup.preflight_sidecar_setup(
        _cfg(), action="start", env=env, probe_timeout=10.0,
        install_fn=_forbidden_install)
    assert result["ok"] is True and result["mode"] == "windows_local"
    assert result["probed"] is True and result["performed"] is True
    assert result["installed"] is False and result["install_attempted"] is False
    assert result["probe"]["healthy"] is True
    # 探测仅 hello/shutdown，无登录/无凭证
    methods = [json.loads(line)["method"] for line in
               calls.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert methods == ["hello", "shutdown"]


def test_preflight_interactive_default_yes_decline_and_eof(monkeypatch, tmp_path):
    env = _win_env(monkeypatch, tmp_path)
    install_dir = _install_dir_for(env)
    monkeypatch.setenv("DQ_FAKE_SIDECAR_MODE", "normal")
    prompts: list[str] = []
    install_calls: list[dict] = []

    def fake_install(**kwargs):
        install_calls.append(kwargs)
        _make_install(install_dir)
        return {"ok": True, "returncode": 0}

    def default_yes(prompt):
        prompts.append(prompt)
        return "\n"  # 回车默认 Y

    result = sidecar_setup.preflight_sidecar_setup(
        _cfg(), action="start", env=env, interactive=True, as_json=False,
        prompt_fn=default_yes, install_fn=fake_install)
    assert result["ok"] is True and result["installed"] is True
    assert result["authorization"] == "interactive_yes"
    assert prompts and "[Y/n]" in prompts[0] and str(install_dir) in prompts[0]
    assert len(install_calls) == 1
    # 安装日志/结果不含凭证
    assert TOKEN not in json.dumps(result, ensure_ascii=False)
    assert TOKEN not in json.dumps(
        {k: v for k, v in install_calls[0].items() if k != "secret_values"},
        ensure_ascii=False, default=str)

    # 显式拒绝 n
    shutil.rmtree(install_dir, ignore_errors=True)
    declined = sidecar_setup.preflight_sidecar_setup(
        _cfg(), action="start", env=env, interactive=True, as_json=False,
        prompt_fn=lambda _p: "n\n",
        install_fn=lambda **_k: (_ for _ in ()).throw(
            AssertionError("拒绝后不得安装")))
    assert declined["ok"] is False
    assert declined["error_code"] == "sidecar_setup_declined"
    assert sidecar_setup.SETUP_DOC_URL in declined["error"]
    assert not install_dir.exists()

    # EOF 视为未确认（安全失败）
    eof = sidecar_setup.preflight_sidecar_setup(
        _cfg(), action="start", env=env, interactive=True, as_json=False,
        prompt_fn=lambda _p: None,
        install_fn=lambda **_k: (_ for _ in ()).throw(
            AssertionError("EOF 后不得安装")))
    assert eof["ok"] is False
    assert eof["error_code"] == "sidecar_setup_declined"


def test_preflight_noninteractive_json_requires_yes_then_allows_yes_with_stderr(
        monkeypatch, tmp_path):
    env = _win_env(monkeypatch, tmp_path)
    install_dir = _install_dir_for(env)
    monkeypatch.setenv("DQ_FAKE_SIDECAR_MODE", "normal")
    log_stream = io.StringIO()

    denied = sidecar_setup.preflight_sidecar_setup(
        _cfg(), action="start", env=env, interactive=False,
        as_json=True, assume_yes=False,
        install_fn=lambda **_k: (_ for _ in ()).throw(
            AssertionError("缺 --yes 不得安装")))
    assert denied["ok"] is False
    assert denied["error_code"] == "sidecar_setup_authorization_required"
    assert "--yes" in denied["error"]
    assert sidecar_setup.SETUP_DOC_URL in denied["error"]
    assert not install_dir.exists()

    json_tty_denied = sidecar_setup.preflight_sidecar_setup(
        _cfg(), action="start", env=env, interactive=True,
        as_json=True, assume_yes=False,
        install_fn=lambda **_k: (_ for _ in ()).throw(
            AssertionError("--json 即使 TTY 也需 --yes")))
    assert json_tty_denied["ok"] is False
    assert json_tty_denied["error_code"] == "sidecar_setup_authorization_required"

    def fake_install(**kwargs):
        # 安装过程写入含 token 的日志，验证日志脱敏且只进 stderr 流
        sidecar_setup._emit_log(
            "installer output begins\n" + TOKEN + "\n",
            kwargs.get("log_stream"), kwargs.get("secret_values") or ())
        _make_install(install_dir)
        return {"ok": True, "returncode": 0}

    allowed = sidecar_setup.preflight_sidecar_setup(
        _cfg(), action="start", env=env, interactive=False,
        as_json=True, assume_yes=True, log_stream=log_stream,
        install_fn=fake_install)
    assert allowed["ok"] is True and allowed["installed"] is True
    assert allowed["authorization"] == "yes_flag"
    logs = log_stream.getvalue()
    assert "installer output begins" in logs
    assert TOKEN not in logs and "***REDACTED***" in logs
    assert TOKEN not in json.dumps(allowed, ensure_ascii=False, default=str)


def test_preflight_repair_install_failure_and_verify_failure(monkeypatch, tmp_path):
    env = _win_env(monkeypatch, tmp_path)
    install_dir = _install_dir_for(env)
    monkeypatch.setenv("DQ_FAKE_SIDECAR_MODE", "normal")

    # 旧/缺能力安装 -> 修复成功
    _make_install(
        install_dir,
        script=FAKE_SIDECAR.read_text(encoding="utf-8").replace(
            '"configured_simulation_account_v1"', '"legacy_only"'))
    repaired = sidecar_setup.preflight_sidecar_setup(
        _cfg(), action="start", env=env, interactive=False, as_json=True,
        assume_yes=True, probe_timeout=10.0,
        install_fn=lambda **_k: (_make_install(install_dir), {"ok": True})[1])
    assert repaired["ok"] is True and repaired["installed"] is True
    assert repaired["probe"]["healthy"] is True

    # 安装失败：稳定失败，不得假成功
    shutil.rmtree(install_dir, ignore_errors=True)
    failed = sidecar_setup.preflight_sidecar_setup(
        _cfg(), action="start", env=env, interactive=False, as_json=True,
        assume_yes=True, probe_timeout=10.0,
        install_fn=lambda **_k: {"ok": False, "returncode": 5,
                                 "error_code": "sidecar_install_failed",
                                 "error": "安装器失败（退出码 5）"})
    assert failed["ok"] is False
    assert failed["error_code"] == "sidecar_install_failed"
    assert "退出码 5" in failed["error"]
    assert failed["installed"] is False

    # 安装器返回 0 但独立重探测仍失败：拒绝继续
    shutil.rmtree(install_dir, ignore_errors=True)
    unverified = sidecar_setup.preflight_sidecar_setup(
        _cfg(), action="start", env=env, interactive=False, as_json=True,
        assume_yes=True, probe_timeout=10.0,
        install_fn=lambda **_k: {"ok": True, "returncode": 0})
    assert unverified["ok"] is False
    assert unverified["error_code"] == "sidecar_install_verify_failed"
    assert unverified["installed"] is False
    assert unverified["probe"]["healthy"] is False


def test_preflight_reprobe_under_lock_concurrency_and_lock_outside_install(
        monkeypatch, tmp_path):
    env = _win_env(monkeypatch, tmp_path)
    install_dir = _install_dir_for(env)

    # 进入安装锁后重探测发现已健康（其他进程刚装完）：不重复安装/覆盖
    responses = [
        {"healthy": False, "code": "sidecar_not_installed", "status": "missing",
         "message": "missing", "install_dir": str(install_dir)},
        {"healthy": True, "code": "", "status": "healthy", "message": "",
         "detail": "", "protocol": 1, "gm_version": "3.0.194",
         "capabilities": list(sidecar_setup.REQUIRED_CAPABILITIES),
         "install_dir": str(install_dir)},
    ]

    def sequence_probe(**_kwargs):
        return responses.pop(0)

    result = sidecar_setup.preflight_sidecar_setup(
        _cfg(), action="start", env=env, interactive=False, as_json=True,
        assume_yes=True, probe_fn=sequence_probe,
        install_fn=lambda **_k: (_ for _ in ()).throw(
            AssertionError("重探测已健康不得再次安装")))
    assert result["ok"] is True and result["installed"] is False
    assert result["skipped"] == "became_healthy"
    # 资源锁位于安装目录外，且失败/正常退出均释放
    lock_parent = Path(env["LOCALAPPDATA"])
    lock_files = list(lock_parent.rglob("sidecar_setup__*.lock"))
    assert lock_files, "安装目录外的专用资源锁文件未创建"
    assert all(install_dir not in path.parents for path in lock_files)

    # 并发两个 preflight：按安装目录串行；后到者重探测健康，不重复安装/覆盖
    marker = tmp_path / "installed.marker"
    install_calls: list[int] = []

    def concurrent_probe(**_kwargs):
        if marker.exists():
            return {
                "healthy": True, "code": "", "status": "healthy",
                "message": "", "detail": "", "protocol": 1,
                "gm_version": "3.0.194",
                "capabilities": list(sidecar_setup.REQUIRED_CAPABILITIES),
                "install_dir": str(install_dir)}
        return {"healthy": False, "code": "sidecar_not_installed",
                "status": "missing", "message": "missing",
                "install_dir": str(install_dir)}

    def slow_install(**_kwargs):
        install_calls.append(1)
        time.sleep(0.2)
        marker.write_text("ok", encoding="utf-8")
        return {"ok": True, "returncode": 0}

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                sidecar_setup.preflight_sidecar_setup, _cfg(),
                action="start", env=env, interactive=False, as_json=True,
                assume_yes=True, probe_fn=concurrent_probe,
                install_fn=slow_install)
            for _ in range(2)
        ]
        results = [future.result(timeout=10) for future in futures]
    assert all(item["ok"] is True for item in results)
    assert len(install_calls) == 1, "并发安装应只执行一次"
    assert sum(1 for item in results if item["installed"]) == 1
    assert sum(1 for item in results if item.get("skipped") == "became_healthy") == 1


def test_preflight_active_same_account_and_in_use_other_account_do_not_install(
        monkeypatch, tmp_path):
    env = _win_env(monkeypatch, tmp_path)
    install_dir = _install_dir_for(env)
    monkeypatch.setenv("DQ_FAKE_SIDECAR_MODE", "normal")

    # 同账户已有活跃预留：preflight 跳过，不探测/不安装，生命周期语义优先
    account = "acct-active-same"
    with _fixed_clock("2026-09-07T09:30:00+08:00"):
        session = lifecycle.begin_foreground(
            account, poll_seconds=60, trade_date="2026-09-07",
            selection=None, strategy_params=None, secret_token=TOKEN,
            account_config=_cfg(account_id=account),
            astra_shadow=False)
        try:
            skipped = sidecar_setup.preflight_sidecar_setup(
                _cfg(account_id=account), action="start", env=env,
                interactive=False, as_json=True, assume_yes=True,
                probe_fn=lambda **_k: (_ for _ in ()).throw(
                    AssertionError("活跃同账户不得探测")),
                install_fn=lambda **_k: (_ for _ in ()).throw(
                    AssertionError("活跃同账户不得安装")))
            assert skipped["ok"] is True
            assert skipped["skipped"].startswith("lifecycle_")
            assert skipped["probed"] is False and skipped["performed"] is False
            assert lifecycle.status_account(account)["state"] == "starting"
        finally:
            session.finish("stopped")
            session.release_lease()

    # 其他账户活跃使用默认本地 sidecar：拒绝修复/覆盖在用安装（隔离目录+
    # 恢复真实扫描函数，避免共享测试目录里其他用例记录干扰）。
    lifecycle_dir = tmp_path / "isolated-lifecycle"
    monkeypatch.setattr(lifecycle, "lifecycle_dir", lambda: lifecycle_dir)
    monkeypatch.setattr(
        sidecar_setup, "_active_default_sidecar_other_accounts",
        _REAL_OTHER_ACCOUNT_SCAN)
    other_account = "acct-active-other"
    with _fixed_clock("2026-09-07T09:30:00+08:00"):
        other = lifecycle.begin_foreground(
            other_account, poll_seconds=60, trade_date="2026-09-07",
            selection=None, strategy_params=None, secret_token=TOKEN,
            account_config=_cfg(account_id=other_account),
            astra_shadow=False)
        try:
            refused = sidecar_setup.preflight_sidecar_setup(
                _cfg(account_id="acct-new"), action="start", env=env,
                interactive=False, as_json=True, assume_yes=True,
                probe_timeout=10.0,
                install_fn=lambda **_k: (_ for _ in ()).throw(
                    AssertionError("其他账户在用安装时不得覆盖")))
            assert refused["ok"] is False
            assert refused["error_code"] == "sidecar_install_in_use"
            assert other_account in refused["error"]
            assert not install_dir.exists()
        finally:
            other.finish("stopped")
            other.release_lease()


# ── 安装器 argv/env/stdio/日志/超时 ─────────────────────────────────────

def test_installer_bounded_argv_env_stdio_and_logs(monkeypatch, tmp_path):
    env = _win_env(monkeypatch, tmp_path)
    install_dir = _install_dir_for(env)
    captured: dict = {}
    package_bytes = {
        name: (PACKAGE_DIR / name).read_bytes()
        for name in sidecar_setup.INSTALLER_BUNDLE_FILES
    }

    class _FakeProc:
        returncode = 0

        def __init__(self, argv, kwargs):
            captured["argv"] = list(argv)
            captured["kwargs"] = dict(kwargs)
            ps1_path = Path(argv[argv.index("-File") + 1])
            captured["materialized_dir"] = ps1_path.parent
            captured["materialized"] = {
                name: (ps1_path.parent / name).read_bytes()
                for name in sidecar_setup.INSTALLER_BUNDLE_FILES
            }

        def communicate(self, timeout=None):
            captured["timeout"] = timeout
            return (f"stdout {TOKEN}\n", "stderr line\n")

    monkeypatch.setattr(sidecar_setup.subprocess, "Popen",
                        lambda argv, **kwargs: _FakeProc(argv, kwargs))
    log_stream = io.StringIO()
    child_env = {
        **env,
        "DQ_JIMENG_TOKEN": TOKEN,
        "DQ_JIMENG_ACCOUNT_ID": "acct-1",
        "MY_SECRET_VALUE": "secret",
        "NORMAL_VAR": "keep",
    }
    result = sidecar_setup._run_windows_installer(
        str(install_dir), env=child_env, log_stream=log_stream, timeout=7.5,
        secret_values=(TOKEN,))
    assert result["ok"] is True
    argv = captured["argv"]
    assert argv[0] in ("powershell.exe",) or argv[0].endswith("powershell.exe")
    assert argv[1:] == [
        "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", str(captured["materialized_dir"]
                      / "setup_jimeng_sidecar_windows.ps1"),
        "-InstallDir", str(install_dir),
    ]
    kwargs = captured["kwargs"]
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert "shell" not in kwargs
    assert kwargs["env"]["DQ_WINDOWS_SIDECAR_NO_PAUSE"] == "1"
    assert kwargs["env"]["NORMAL_VAR"] == "keep"
    assert "DQ_JIMENG_TOKEN" not in kwargs["env"]
    assert "DQ_JIMENG_ACCOUNT_ID" not in kwargs["env"]
    assert "MY_SECRET_VALUE" not in kwargs["env"]
    assert captured["timeout"] == 7.5
    assert captured["materialized"] == package_bytes
    logs = log_stream.getvalue()
    assert "stdout" in logs and "stderr line" in logs
    assert TOKEN not in logs and "***REDACTED***" in logs
    assert not captured["materialized_dir"].exists(), "临时目录应清理"

    # 非零返回码：失败诊断非假成功
    class _FailProc(_FakeProc):
        returncode = 3

        def communicate(self, timeout=None):
            return ("out", "boom")

    monkeypatch.setattr(sidecar_setup.subprocess, "Popen",
                        lambda argv, **kwargs: _FailProc(argv, kwargs))
    failed = sidecar_setup._run_windows_installer(
        str(install_dir), env=env, log_stream=io.StringIO(), timeout=5.0)
    assert failed["ok"] is False
    assert failed["error_code"] == "sidecar_install_failed"
    assert "退出码 3" in failed["error"]
    assert "UAC" in failed["error"]

    # 超时：kill + 稳定失败
    class _TimeoutProc:
        killed = False

        def __init__(self):
            self.calls = 0

        def communicate(self, timeout=None):
            self.calls += 1
            if self.calls == 1:
                raise subprocess.TimeoutExpired("cmd", timeout)
            return ("partial", "")

        def kill(self):
            self.killed = True

    timeout_proc = _TimeoutProc()
    original_popen = sidecar_setup.subprocess.Popen
    monkeypatch.setattr(sidecar_setup.subprocess, "Popen",
                        lambda argv, **kwargs: timeout_proc)
    timed_out = sidecar_setup._run_windows_installer(
        str(install_dir), env=env, log_stream=io.StringIO(), timeout=0.1)
    monkeypatch.setattr(sidecar_setup.subprocess, "Popen", original_popen)
    assert timed_out["ok"] is False
    assert timed_out["error_code"] == "sidecar_install_timeout"
    assert timeout_proc.killed is True


def test_installer_missing_powershell_is_actionable_failure(monkeypatch, tmp_path):
    env = _win_env(monkeypatch, tmp_path)
    install_dir = _install_dir_for(env)

    def _boom(*args, **kwargs):
        raise FileNotFoundError("powershell.exe")

    monkeypatch.setattr(sidecar_setup.subprocess, "Popen", _boom)
    result = sidecar_setup._run_windows_installer(
        str(install_dir), env=env, log_stream=io.StringIO(), timeout=5.0)
    assert result["ok"] is False
    assert result["error_code"] == "sidecar_install_failed"
    assert sidecar_setup.SETUP_DOC_URL in result["error"]


def test_materialize_installer_bundle_from_other_cwd(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    dest = tmp_path / "materialized"
    files = sidecar_setup.materialize_installer_bundle(dest)
    assert set(files) == set(sidecar_setup.INSTALLER_BUNDLE_FILES)
    for name in sidecar_setup.INSTALLER_BUNDLE_FILES:
        assert files[name].read_bytes() == (PACKAGE_DIR / name).read_bytes()
    # PS1 需要 BOM 供 Windows PowerShell 正确读取中文；字节原样保留
    assert files["setup_jimeng_sidecar_windows.ps1"].read_bytes().startswith(
        b"\xef\xbb\xbf")


# ── CLI 行为（验证/启动/失败无 worker/耗时顺序/只读零副作用）───────────────

def test_cli_start_preflight_failure_blocks_worker_and_closed_or_invalid_no_install(
        monkeypatch, tmp_path, capsys):
    from dragon_quant.commands import sim_trade as sim_commands

    env = _win_env(monkeypatch, tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("DQ_JIMENG_ACCOUNT_ID", "acct-cli-setup")
    monkeypatch.setenv("DQ_JIMENG_TOKEN", TOKEN)
    monkeypatch.setenv("DQ_JIMENG_STRATEGY_ID", "strat-cli-setup")
    monkeypatch.setenv("DQ_JIMENG_ENDPOINT", "127.0.0.1:7001")
    monkeypatch.delenv("DQ_JIMENG_SIDECAR_CMD", raising=False)
    calls: list[str] = []

    def no_start(*args, **kwargs):  # pragma: no cover - 不应调用
        calls.append("start_run")
        raise AssertionError("preflight 失败/收盘/无效配置不得进入 start_run")

    monkeypatch.setattr(sim_main.lifecycle, "start_run", no_start)
    monkeypatch.setattr(
        sidecar_setup, "_run_windows_installer",
        lambda **kwargs: (_ for _ in ()).throw(
            AssertionError("非交互无 --yes 不得安装")))

    args = SimpleNamespace(
        workspace=None, strategy="builtin:bs_optimized", config=None,
        poll_seconds=60, detach=False, astra_shadow=False, json=True,
        yes=False)
    with _fixed_clock("2026-09-07T09:30:00+08:00"):
        with pytest.raises(SystemExit) as excinfo:
            sim_commands._handle_start(args, True)
    assert excinfo.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error_code"] == "sidecar_setup_authorization_required"
    assert payload["doc_url"] == sidecar_setup.SETUP_DOC_URL
    assert calls == []
    assert not _install_dir_for(env).exists()
    assert not lifecycle.record_path("acct-cli-setup").exists()
    assert TOKEN not in json.dumps(payload, ensure_ascii=False)

    # 已收盘：在 preflight 前拒绝，不探测/不安装
    probe_called = []
    monkeypatch.setattr(
        sidecar_setup, "probe_windows_sidecar",
        lambda **kwargs: probe_called.append(1) or {
            "healthy": False, "code": "sidecar_not_installed",
            "status": "missing", "message": "missing", "install_dir": ""})
    with _fixed_clock("2026-09-07T15:10:00+08:00"):
        with pytest.raises(SystemExit) as excinfo:
            sim_commands._handle_start(args, True)
    assert excinfo.value.code == 1
    out = capsys.readouterr().out
    assert "收盘" in out or "已收盘" in out
    assert probe_called == []

    # 缺配置/无效配置：在 preflight 前失败，不安装
    monkeypatch.delenv("DQ_JIMENG_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("DQ_JIMENG_STRATEGY_ID", raising=False)
    monkeypatch.delenv("DQ_JIMENG_ENDPOINT", raising=False)
    with _fixed_clock("2026-09-07T09:30:00+08:00"):
        with pytest.raises(SystemExit) as excinfo:
            sim_commands._handle_start(args, True)
    assert excinfo.value.code == 1
    out = capsys.readouterr().out
    assert "缺少模拟账户配置" in out
    assert probe_called == []


def test_cli_start_install_before_worker_timer_and_real_start_gate(
        monkeypatch, tmp_path, capsys):
    """慢安装发生在 start_run 之前（不消耗 75s worker 启动预算/预留）。"""
    from dragon_quant.commands import sim_trade as sim_commands

    env = _win_env(monkeypatch, tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("DQ_JIMENG_ACCOUNT_ID", "acct-slow-install")
    monkeypatch.setenv("DQ_JIMENG_TOKEN", TOKEN)
    monkeypatch.setenv("DQ_JIMENG_STRATEGY_ID", "strat-slow-install")
    monkeypatch.setenv("DQ_JIMENG_ENDPOINT", "127.0.0.1:7001")
    monkeypatch.delenv("DQ_JIMENG_SIDECAR_CMD", raising=False)
    install_dir = _install_dir_for(env)

    def slow_install(**kwargs):
        sidecar_setup._emit_log(
            "installer-progress-log\n",
            kwargs.get("log_stream") or sys.stderr,
            kwargs.get("secret_values") or ())
        time.sleep(0.3)
        _make_install(install_dir)
        return {"ok": True, "returncode": 0}

    monkeypatch.setattr(sidecar_setup, "_run_windows_installer", slow_install)

    # 用真实 start_run 但注入快速 helper worker 与 0.2s 启动超时：
    # 若慢安装计入 worker 启动计时，该调用会超时失败；实际成功证明计时在安装后。
    worker_script = tmp_path / "quick_worker.py"
    worker_script.write_text(r'''
import os, sys, time
from datetime import datetime
from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.clock import FixedClock
from dragon_quant.sim_trade import lifecycle
from dragon_quant.infra.storage.lock import process_lock
runtime_clock.set_clock(FixedClock(
    datetime.fromisoformat("2026-09-07T09:30:00+08:00")))
account = os.environ["DQ_SIM_TRADE_ACCOUNT_ID"]
run_id = os.environ["DQ_SIM_TRADE_RUN_ID"]
nonce = os.environ["DQ_SIM_TRADE_NONCE"]
session = lifecycle.ActiveRun(account, run_id, nonce, owner_kind="managed")
session.acquire_lease()
try:
    record = lifecycle.accept_worker_start(account, run_id, nonce)
    with process_lock(lifecycle.run_lock_path(account), busy_error=RuntimeError):
        if not session.mark_running(
                trade_date=record["frozen"]["trade_date"], ready=True):
            sys.exit(1)
        while not session.stop_requested():
            time.sleep(0.02)
        session.finish("stopped")
finally:
    session.release_lease()
''', encoding="utf-8")

    class _QuickLauncher:
        def __init__(self):
            self.procs = []

        def __call__(self, *, account_id, run_id, nonce, log_path):
            env_child = dict(os.environ)
            env_child.update({
                "DQ_SIM_TRADE_ACCOUNT_ID": account_id,
                "DQ_SIM_TRADE_RUN_ID": run_id,
                "DQ_SIM_TRADE_NONCE": nonce,
                "PYTHONUNBUFFERED": "1",
            })
            fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            proc = subprocess.Popen(
                [sys.executable, str(worker_script)],
                stdin=subprocess.DEVNULL, stdout=fd,
                stderr=subprocess.STDOUT, env=env_child, cwd=str(REPO),
                close_fds=True, start_new_session=True)
            os.close(fd)
            self.procs.append(proc)
            return proc

        def cleanup(self):
            for proc in self.procs:
                try:
                    proc.wait(timeout=3)
                except Exception:  # noqa: BLE001
                    try:
                        proc.kill()
                    except Exception:  # noqa: BLE001
                        pass

    launcher = _QuickLauncher()
    real_start = sim_main.lifecycle.start_run
    timestamps: dict[str, float] = {}

    def wrapped_start(cfg, **kwargs):
        timestamps["start_run_at"] = time.monotonic()
        kwargs["launcher"] = launcher
        kwargs["startup_timeout"] = 0.2
        return real_start(cfg, **kwargs)

    monkeypatch.setattr(sim_main.lifecycle, "start_run", wrapped_start)
    args = SimpleNamespace(
        workspace=None, strategy="builtin:bs_optimized", config=None,
        poll_seconds=60, detach=False, astra_shadow=False, json=True,
        yes=True)
    try:
        with _fixed_clock("2026-09-07T09:30:00+08:00"):
            started_at = time.monotonic()
            with pytest.raises(SystemExit) as excinfo:
                sim_commands._handle_start(args, True)
        assert excinfo.value.code == 0
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert payload["ok"] is True and payload["state"] == "running"
        assert payload["ready"] is True
        assert timestamps["start_run_at"] - started_at >= 0.25
        assert install_dir.exists()
        assert "installer-progress-log" in captured.err
        assert TOKEN not in json.dumps(payload, ensure_ascii=False)
        assert TOKEN not in captured.err
    finally:
        try:
            stopped = lifecycle.stop_account("acct-slow-install", timeout=5.0)
            assert stopped.get("ok") is True
        finally:
            launcher.cleanup()


def test_run_check_windows_missing_returns_diagnostic_without_install(
        monkeypatch, tmp_path):
    env = _win_env(monkeypatch, tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("DQ_JIMENG_ACCOUNT_ID", "acct-check-missing")
    monkeypatch.setenv("DQ_JIMENG_TOKEN", TOKEN)
    monkeypatch.setenv("DQ_JIMENG_STRATEGY_ID", "strat-check-missing")
    monkeypatch.setenv("DQ_JIMENG_ENDPOINT", "127.0.0.1:7001")
    monkeypatch.delenv("DQ_JIMENG_SIDECAR_CMD", raising=False)
    monkeypatch.setattr(
        sidecar_setup, "_run_windows_installer",
        lambda **kwargs: (_ for _ in ()).throw(
            AssertionError("check 不得安装")))
    payload = sim_main.run_check(strategy="builtin:bs_optimized")
    assert payload["ok"] is False
    assert payload["error_code"] == "sidecar_setup_required"
    assert payload["doc_url"] == sidecar_setup.SETUP_DOC_URL
    assert sidecar_setup.SETUP_DOC_URL in payload["error"]
    assert not _install_dir_for(env).exists()
    assert TOKEN not in json.dumps(payload, ensure_ascii=False)


def test_cli_run_preflight_and_dry_run_no_probe(monkeypatch, tmp_path, capsys):
    from dragon_quant.commands import sim_trade as sim_commands

    env = _win_env(monkeypatch, tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("DQ_JIMENG_ACCOUNT_ID", "acct-run-setup")
    monkeypatch.setenv("DQ_JIMENG_TOKEN", TOKEN)
    monkeypatch.setenv("DQ_JIMENG_STRATEGY_ID", "strat-run-setup")
    monkeypatch.setenv("DQ_JIMENG_ENDPOINT", "127.0.0.1:7001")
    monkeypatch.delenv("DQ_JIMENG_SIDECAR_CMD", raising=False)

    # dry-run 完全不运行准备/探测/安装
    probe_calls: list[int] = []
    missing_probe = {
        "healthy": False, "status": "missing",
        "code": "sidecar_not_installed", "message": "missing",
        "installable": True,
    }
    monkeypatch.setattr(
        sidecar_setup, "probe_windows_sidecar",
        lambda **kwargs: probe_calls.append(1) or dict(missing_probe))
    monkeypatch.setattr(
        sidecar_setup, "_run_windows_installer",
        lambda **kwargs: (_ for _ in ()).throw(
            AssertionError("dry-run 不得安装")))
    monkeypatch.setattr(
        sim_main, "run_sim_trade",
        lambda **kwargs: {"ok": True, "mode": "dry_run"})
    args_dry = SimpleNamespace(
        workspace=None, strategy=None, config=None, once=True, dry_run=True,
        poll_seconds=60, json=True, astra_shadow=False, account_id=None,
        token=None, strategy_id=None, endpoint=None, sidecar_cmd=None,
        yes=False)
    sim_commands._handle_run(args_dry, None, True)
    capsys.readouterr()
    assert probe_calls == []
    assert not _install_dir_for(env).exists()

    # 非交互/JSON 非 dry-run 缺 --yes：结构化失败、不启动 run_sim_trade
    called: list[int] = []
    monkeypatch.setattr(
        sim_main, "run_sim_trade",
        lambda **kwargs: called.append(1) or {"ok": True})
    args_run = SimpleNamespace(
        **{**vars(args_dry), "dry_run": False})
    with _fixed_clock("2026-09-07T10:00:00+08:00"):
        with pytest.raises(SystemExit) as excinfo:
            sim_commands._handle_run(args_run, None, True)
    assert excinfo.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error_code"] == "sidecar_setup_authorization_required"
    assert payload["doc_url"] == sidecar_setup.SETUP_DOC_URL
    assert called == []
    assert not _install_dir_for(env).exists()


def test_cli_readonly_commands_never_probe_or_install(monkeypatch, tmp_path, capsys):
    from dragon_quant import cli

    env = _win_env(monkeypatch, tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("DQ_JIMENG_ACCOUNT_ID", "acct-readonly")
    monkeypatch.setenv("DQ_JIMENG_TOKEN", TOKEN)
    monkeypatch.setenv("DQ_JIMENG_STRATEGY_ID", "strat-readonly")
    monkeypatch.setenv("DQ_JIMENG_ENDPOINT", "127.0.0.1:7001")
    monkeypatch.delenv("DQ_JIMENG_SIDECAR_CMD", raising=False)

    def _forbidden(*args, **kwargs):
        raise AssertionError("只读/配置/帮助命令不得探测/准备/安装 sidecar")

    monkeypatch.setattr(sidecar_setup, "probe_windows_sidecar", _forbidden)
    monkeypatch.setattr(sidecar_setup, "_run_windows_installer", _forbidden)
    monkeypatch.setattr(sidecar_setup, "preflight_sidecar_setup", _forbidden)

    commands = [
        ["sim-trade", "status", "--json"],
        ["sim-trade", "stop", "--json"],
        ["sim-trade", "logs", "--json"],
        ["sim-trade", "config", "show", "--json"],
    ]
    for argv in commands:
        capsys.readouterr()
        monkeypatch.setattr(sys, "argv", ["dragon-quant", *argv])
        try:
            cli.main()
        except SystemExit as exc:
            assert exc.code in (0, 1), (argv, exc.code)
        capsys.readouterr()
        assert not _install_dir_for(env).exists()
    # 帮助路径直接 argparse 退出，不进入业务准备
    for argv in (["sim-trade", "-h"], ["sim-trade", "start", "-h"],
                 ["sim-trade", "run", "-h"]):
        capsys.readouterr()
        monkeypatch.setattr(sys, "argv", ["dragon-quant", *argv])
        with pytest.raises(SystemExit) as excinfo:
            cli.main()
        assert excinfo.value.code == 0
        out = capsys.readouterr().out
        if argv in (["sim-trade", "start", "-h"],
                    ["sim-trade", "run", "-h"]):
            assert "--yes" in out
        assert not _install_dir_for(env).exists()


# ── 真实 CLI 集成（模拟 Windows 默认路径 + fake sidecar，无真实订单）────────

def _write_cli_sitecustomize(site_dir: Path) -> None:
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "sitecustomize.py").write_text(r'''
import os, sys

# 模拟 Windows 平台路由（POSIX 可执行路径由 _join_path 兼容）
from dragon_quant.sim_trade import sidecar_setup
if os.environ.get("DQ_TEST_PLATFORM") == "win32":
    sidecar_setup.platform_name = lambda: "win32"
    sidecar_setup._join_path = lambda *parts: os.path.join(*parts)
    _install = os.path.join(
        os.environ["LOCALAPPDATA"], sidecar_setup.DEFAULT_INSTALL_DIR_NAME)
    def _fake_canonical():
        from pathlib import Path
        base = Path(_install)
        return {name: (base / name).read_bytes()
                for name in sidecar_setup.SIDECAR_SOURCE_FILES}
    sidecar_setup.canonical_sidecar_bytes = _fake_canonical

_skip = "jimeng_sidecar.py" in " ".join(str(arg) for arg in sys.argv)
if not _skip:
    import socket
    def _deny(*args, **kwargs):
        raise OSError("offline integration network disabled")
    socket.create_connection = _deny
    socket.getaddrinfo = _deny
    socket.socket.connect = _deny
    socket.socket.connect_ex = _deny

    from datetime import datetime
    from dragon_quant.infra import clock as runtime_clock
    from dragon_quant.infra.clock import FixedClock
    runtime_clock.set_clock(FixedClock(
        datetime.fromisoformat("2026-09-07T09:10:00+08:00")))

    from dragon_quant.review_account.live_trade.live_data import LiveMarketData
    def _calendar(self, day):
        return ["2026-09-04", day]
    LiveMarketData.calendar = _calendar

    import dragon_quant.infra.provider.bundle as provider_bundle
    provider_bundle.build_provider_bundle = lambda *args, **kwargs: None
''', encoding="utf-8")


def test_real_cli_windows_default_check_start_stop_with_fake_sidecar(tmp_path):
    site_dir = tmp_path / "site"
    _write_cli_sitecustomize(site_dir)
    data_dir = tmp_path / "data"
    home = tmp_path / "home"
    appdata = tmp_path / "Local AppData" / "John Doe"
    for path in (data_dir, home, appdata):
        path.mkdir(parents=True, exist_ok=True)
    env = _win_env_for_subprocess(appdata)
    install_dir = appdata / sidecar_setup.DEFAULT_INSTALL_DIR_NAME
    _make_install(install_dir)
    # fake sidecar 安装需保证 canonical 源与安装内容一致（sitecustomize 已设 seam）
    calls = tmp_path / "fake_calls.jsonl"
    full_env = {
        **os.environ,
        **env,
        "HOME": str(home),
        "DQ_DATA_DIR": str(data_dir),
        "PYTHONPATH": os.pathsep.join(
            [str(site_dir), str(REPO), os.environ.get("PYTHONPATH", "")]).strip(os.pathsep),
        "DQ_TEST_PLATFORM": "win32",
        "DQ_JIMENG_ACCOUNT_ID": "acct-win-cli",
        "DQ_JIMENG_TOKEN": TOKEN,
        "DQ_JIMENG_STRATEGY_ID": "jimeng-win-strat",
        "DQ_JIMENG_ENDPOINT": "127.0.0.1:7001",
        "DQ_FAKE_SIDECAR_MODE": "normal",
        "DQ_FAKE_SIDECAR_LOG": str(calls),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    full_env.pop("DQ_JIMENG_SIDECAR_CMD", None)

    def _run(args, timeout=40):
        return subprocess.run(
            [sys.executable, "-m", "dragon_quant", *args],
            cwd=str(REPO), env=full_env, capture_output=True, text=True,
            timeout=timeout)

    def _json(proc):
        text = (proc.stdout or "").strip()
        start = text.find("{")
        assert start >= 0, (proc.returncode, proc.stdout, proc.stderr)
        return json.loads(text[start:])

    # check：默认 Windows 本地路径只读探测/登录（不安装、不发单）
    checked = _run(["sim-trade", "check", "--strategy",
                    "builtin:bs_optimized", "--json"])
    assert checked.returncode == 0, (checked.stdout, checked.stderr)
    check_payload = _json(checked)
    assert check_payload["ok"] is True
    assert check_payload["account_id"] == "acct-win-cli"
    assert TOKEN not in checked.stdout and TOKEN not in checked.stderr

    # start：preflight 探测 healthy 直接启动（不调用安装器）；真实 worker 运行
    calls.write_text("", encoding="utf-8")
    started = _run(["sim-trade", "start", "--strategy",
                    "builtin:bs_optimized", "--json"])
    assert started.returncode == 0, (started.stdout, started.stderr)
    start_payload = _json(started)
    assert start_payload["ok"] is True
    assert start_payload["state"] == "running"
    assert start_payload["process_ready"] is True
    assert TOKEN not in started.stdout and TOKEN not in started.stderr
    methods = [json.loads(line)["method"] for line in
               calls.read_text(encoding="utf-8").splitlines() if line.strip()]
    # preflight 探测先 hello/shutdown（无 login），随后 worker 才 hello/login
    assert methods[:2] == ["hello", "shutdown"]
    assert "login" not in methods[:2]
    assert methods.count("hello") >= 2 and "login" in methods
    try:
        stopped = _run(["sim-trade", "stop", "--json"], timeout=20)
        assert stopped.returncode == 0, (stopped.stdout, stopped.stderr)
        stop_payload = _json(stopped)
        assert stop_payload["ok"] is True
        assert stop_payload["verified_stopped"] is True
    finally:
        # 兜底避免测试失败遗留进程
        _run(["sim-trade", "stop", "--json"], timeout=20)


def _win_env_for_subprocess(appdata: Path) -> dict[str, str]:
    return {
        "LOCALAPPDATA": str(appdata),
        "PROCESSOR_ARCHITECTURE": "AMD64",
        "PROCESSOR_ARCHITEW6432": "",
        "USERPROFILE": str(appdata.parent),
    }


def test_real_cli_macos_missing_config_has_structured_doc_error(tmp_path):
    data_dir = tmp_path / "data"
    home = tmp_path / "home"
    data_dir.mkdir(parents=True)
    home.mkdir(parents=True)
    env = {
        **os.environ,
        "HOME": str(home),
        "DQ_DATA_DIR": str(data_dir),
        "PYTHONPATH": os.pathsep.join(
            [str(REPO), os.environ.get("PYTHONPATH", "")]).strip(os.pathsep),
        "DQ_JIMENG_ACCOUNT_ID": "acct-mac-missing",
        "DQ_JIMENG_TOKEN": TOKEN,
        "DQ_JIMENG_STRATEGY_ID": "strat-mac",
        "DQ_JIMENG_ENDPOINT": "127.0.0.1:7001",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    env.pop("DQ_JIMENG_SIDECAR_CMD", None)
    proc = subprocess.run(
        [sys.executable, "-m", "dragon_quant", "sim-trade", "start",
         "--strategy", "builtin:bs_optimized", "--json"],
        cwd=str(REPO), env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    payload = json.loads(proc.stdout.strip())
    assert payload["ok"] is False
    assert payload["error_code"] == "sidecar_setup_required"
    assert payload["doc_url"] == sidecar_setup.SETUP_DOC_URL
    assert sidecar_setup.SETUP_DOC_URL in payload["error"]
    assert TOKEN not in proc.stdout and TOKEN not in proc.stderr
    lc_dir = data_dir / "sim_trade" / "lifecycle"
    if lc_dir.exists():
        assert not list(lc_dir.glob("*.json"))


def test_preflight_unknown_or_timeout_probe_never_installs(monkeypatch, tmp_path):
    env = _win_env(monkeypatch, tmp_path)
    install_dir = _install_dir_for(env)
    calls: list[int] = []

    def _forbid_install(**kwargs):
        calls.append(1)
        raise AssertionError("未知/临时探测失败不得自动安装")

    for code in ("sidecar_probe_timeout", "sidecar_probe_failed",
                 "sidecar_source_unreadable", "unexpected_probe_state"):
        probe = {
            "healthy": False, "status": "broken", "code": code,
            "message": "probe detail", "install_dir": str(install_dir),
        }
        result = sidecar_setup.preflight_sidecar_setup(
            _cfg(), action="start", env=env, interactive=False,
            as_json=True, assume_yes=True,
            probe_fn=lambda _probe=probe, **kwargs: dict(_probe),
            install_fn=_forbid_install)
        assert result["ok"] is False, code
        assert result["error_code"] == code
        assert sidecar_setup.SETUP_DOC_URL in result["error"]
        assert "未自动安装" in result["error"] or "未自动修改" in result["error"]
        assert result["install_attempted"] is False
        assert result["probe"]["installable"] is False
    assert calls == []
    assert not install_dir.exists()

    # 锁内再次探测发现超时/未知：同样禁止安装（不把临时失败当可修复）
    missing = {
        "healthy": False, "status": "missing",
        "code": "sidecar_not_installed", "message": "missing",
        "installable": True, "install_dir": str(install_dir),
    }
    for recheck_code in ("sidecar_probe_timeout", "sidecar_probe_failed"):
        sequence = [
            dict(missing),
            {"healthy": False, "status": "broken", "code": recheck_code,
             "message": "second probe failed", "installable": False,
             "install_dir": str(install_dir)},
        ]
        result = sidecar_setup.preflight_sidecar_setup(
            _cfg(), action="start", env=env, interactive=False,
            as_json=True, assume_yes=True,
            probe_fn=lambda **kwargs: dict(sequence.pop(0)),
            install_fn=_forbid_install)
        assert result["ok"] is False
        assert result["error_code"] == recheck_code
        assert result["install_attempted"] is False
        assert sidecar_setup.SETUP_DOC_URL in result["error"]
    assert calls == []


def test_real_probe_timeout_with_yes_does_not_install(monkeypatch, tmp_path):
    env = _win_env(monkeypatch, tmp_path)
    install_dir = _install_dir_for(env)
    _make_install(install_dir, script="import time\ntime.sleep(5)\n")
    calls: list[int] = []

    result = sidecar_setup.preflight_sidecar_setup(
        _cfg(), action="start", env=env, interactive=False, as_json=True,
        assume_yes=True, probe_timeout=0.15,
        install_fn=lambda **kwargs: calls.append(1) or {"ok": True})
    assert result["ok"] is False
    assert result["error_code"] == "sidecar_probe_timeout"
    assert result["probe"]["installable"] is False
    assert result["install_attempted"] is False
    assert calls == []
    assert sidecar_setup.SETUP_DOC_URL in result["error"]


def test_source_compat_real_canonical_old_source_repair_and_check(
        monkeypatch, tmp_path):
    env = _win_env(monkeypatch, tmp_path)
    install_dir = _install_dir_for(env)
    fake_gm = tmp_path / "fake_gm"
    _write_minimal_gm(fake_gm)
    monkeypatch.setenv("PYTHONPATH", str(fake_gm))
    monkeypatch.setattr(
        sidecar_setup, "canonical_sidecar_bytes", _REAL_CANONICAL_BYTES)
    canonical = _REAL_CANONICAL_BYTES()
    canonical_script = canonical["jimeng_sidecar.py"].decode("utf-8")
    canonical_stub = canonical["gm_strategy_stub.py"]

    # 真实 canonical 源 + fake gm：hello/shutdown + 源一致才 healthy
    _make_install(install_dir, script=canonical_script,
                  stub=canonical_stub, set_canonical=False)
    healthy = sidecar_setup.probe_windows_sidecar(
        install_dir=str(install_dir), env=env, timeout=10.0)
    assert healthy["healthy"] is True
    assert healthy["source_status"] == "ok"
    assert healthy["source_evidence"]["jimeng_sidecar.py"]["match"] is True
    assert healthy["source_evidence"]["gm_strategy_stub.py"]["match"] is True

    # 旧 stub bug 源码：同 gm 3.0.194 / 同 capabilities，内容不同即判待修复
    new_block = (
        "    stub = _stub_import_path(\n"
        "        os.path.join(os.path.dirname(os.path.abspath(__file__)), "
        "\"gm_strategy_stub.py\"))"
    )
    old_block = (
        "    stub = os.path.join(\n"
        "        os.path.dirname(os.path.abspath(__file__)), "
        "\"gm_strategy_stub.py\")"
    )
    if new_block in canonical_script:
        old_script = canonical_script.replace(new_block, old_block)
    else:
        old_script = canonical_script + "\n# old stub path variant\n"
    assert old_script != canonical_script
    old_dir = tmp_path / "old-source-install"
    _make_install(old_dir, script=old_script, stub=canonical_stub,
                  set_canonical=False)
    mismatch = sidecar_setup.probe_windows_sidecar(
        install_dir=str(old_dir), env=env, timeout=10.0)
    assert mismatch["healthy"] is False
    assert mismatch["code"] == "sidecar_source_mismatch"
    assert mismatch["installable"] is True
    assert mismatch["source_status"] == "mismatch"
    assert "jimeng_sidecar.py" in mismatch["source_mismatch_files"]
    # 若 canonical 正是旧源，同 SDK/caps 的 hello/shutdown 仍可通过（证明
    # 判定差异来自源内容兼容证据，而非 gm 版本/capabilities）
    monkeypatch.setattr(
        sidecar_setup, "canonical_sidecar_bytes",
        lambda: {"jimeng_sidecar.py": old_script.encode("utf-8"),
                 "gm_strategy_stub.py": canonical_stub})
    old_ok = sidecar_setup.probe_windows_sidecar(
        install_dir=str(old_dir), env=env, timeout=10.0)
    assert old_ok["healthy"] is True

    # 同版本旧源经 --yes 安装修复：独立源一致 + hello/shutdown 才通过
    monkeypatch.setattr(
        sidecar_setup, "canonical_sidecar_bytes", _REAL_CANONICAL_BYTES)
    _make_install(install_dir, script=old_script, stub=canonical_stub,
                  set_canonical=False)
    install_calls: list[int] = []

    def repair_install(**kwargs):
        install_calls.append(1)
        _make_install(install_dir, script=canonical_script,
                      stub=canonical_stub, set_canonical=False)
        return {"ok": True, "returncode": 0}

    repaired = sidecar_setup.preflight_sidecar_setup(
        _cfg(), action="start", env=env, interactive=False, as_json=True,
        assume_yes=True, probe_timeout=10.0, install_fn=repair_install)
    assert repaired["ok"] is True and repaired["installed"] is True
    assert repaired["probe"]["healthy"] is True
    assert repaired["probe"]["source_status"] == "ok"
    assert len(install_calls) == 1

    # check 默认 Windows 走同一只读健康/源验证：旧源不合格且不安装、不 login
    _make_install(install_dir, script=old_script, stub=canonical_stub,
                  set_canonical=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("DQ_JIMENG_ACCOUNT_ID", "acct-source-check")
    monkeypatch.setenv("DQ_JIMENG_TOKEN", TOKEN)
    monkeypatch.setenv("DQ_JIMENG_STRATEGY_ID", "strat-source-check")
    monkeypatch.setenv("DQ_JIMENG_ENDPOINT", "127.0.0.1:7001")
    monkeypatch.delenv("DQ_JIMENG_SIDECAR_CMD", raising=False)
    log_file = tmp_path / "check-calls.jsonl"
    monkeypatch.setenv("DQ_FAKE_SIDECAR_LOG", str(log_file))
    monkeypatch.setattr(
        sidecar_setup, "_run_windows_installer",
        lambda **kwargs: (_ for _ in ()).throw(
            AssertionError("check 不得安装")))
    check_payload = sim_main.run_check(strategy="builtin:bs_optimized")
    assert check_payload["ok"] is False
    assert check_payload["error_code"] == "sidecar_source_mismatch"
    assert check_payload["doc_url"] == sidecar_setup.SETUP_DOC_URL
    assert check_payload["sidecar_probe"]["source_status"] == "mismatch"
    assert not log_file.exists(), "源不一致应在启动/登录前拒绝，不得 login"


def test_check_windows_default_preserves_explicit_custom_and_busy(
        monkeypatch, tmp_path):
    env = _win_env(monkeypatch, tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("DQ_JIMENG_ACCOUNT_ID", "acct-check-boundary")
    monkeypatch.setenv("DQ_JIMENG_TOKEN", TOKEN)
    monkeypatch.setenv("DQ_JIMENG_STRATEGY_ID", "strat-check-boundary")
    monkeypatch.setenv("DQ_JIMENG_ENDPOINT", "127.0.0.1:7001")
    monkeypatch.delenv("DQ_JIMENG_SIDECAR_CMD", raising=False)

    # 显式 sidecar_cmd 不进入默认本地健康/源验证（交给显式命令路径）
    assert sidecar_setup.check_windows_default_sidecar(
        _cfg(sidecar_cmd='custom-sidecar --stdio "quoted arg"')) is None

    # 自定义 broker_factory 保留（不触发默认本地探测）
    monkeypatch.setattr(
        sidecar_setup, "check_windows_default_sidecar",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("自定义 broker_factory 不应走默认本地探测")))

    def _custom_factory():
        raise BrokerError("injected_broker", "fake broker factory")

    payload = sim_main.run_check(
        strategy="builtin:bs_optimized", broker_factory=_custom_factory)
    assert payload["ok"] is False
    assert payload["error_code"] == "injected_broker"

    # 账户锁忙语义优先：返回 busy，不进入默认本地探测
    class _BusyLock:
        def __enter__(self):
            raise sim_main.SimTradeBusy("busy")

        def __exit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr(sim_main, "_lock_for", lambda account_id: _BusyLock())
    busy = sim_main.run_check(
        strategy="builtin:bs_optimized", broker_factory=_custom_factory)
    assert busy["ok"] is False
    assert busy["state"] == "busy"


def test_preflight_process_check_in_use_unknown_and_missing_dir_skip(
        monkeypatch, tmp_path):
    env = _win_env(monkeypatch, tmp_path)
    install_dir = _install_dir_for(env)
    old_script = FAKE_SIDECAR.read_text(encoding="utf-8").replace(
        '"configured_simulation_account_v1"', '"legacy_only"')
    _make_install(install_dir, script=old_script)
    calls: list[int] = []

    def _forbid_install(**kwargs):
        calls.append(1)
        raise AssertionError("进程检查未通过不得安装")

    monkeypatch.setattr(
        sidecar_setup, "windows_sidecar_processes",
        lambda install_dir, env=None: {
            "known": True, "in_use": True, "pids": [4321],
            "code": "", "message": ""})
    in_use = sidecar_setup.preflight_sidecar_setup(
        _cfg(), action="start", env=env, interactive=False, as_json=True,
        assume_yes=True, probe_timeout=10.0, install_fn=_forbid_install)
    assert in_use["ok"] is False
    assert in_use["error_code"] == "sidecar_install_in_use"
    assert "4321" in in_use["error"]
    assert sidecar_setup.SETUP_DOC_URL in in_use["error"]
    assert calls == []

    monkeypatch.setattr(
        sidecar_setup, "windows_sidecar_processes",
        lambda install_dir, env=None: {
            "known": False, "in_use": False, "pids": [],
            "code": "sidecar_process_check_failed",
            "message": "权限不足"})
    unknown = sidecar_setup.preflight_sidecar_setup(
        _cfg(), action="start", env=env, interactive=False, as_json=True,
        assume_yes=True, probe_timeout=10.0, install_fn=_forbid_install)
    assert unknown["ok"] is False
    assert unknown["error_code"] == "sidecar_process_check_failed"
    assert "权限不足" in unknown["error"]
    assert sidecar_setup.SETUP_DOC_URL in unknown["error"]
    assert calls == []

    # 确认缺失且目录不存在：无需进程检查即可安装
    shutil.rmtree(install_dir, ignore_errors=True)
    monkeypatch.setattr(
        sidecar_setup, "windows_sidecar_processes",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("目录不存在时不应调用进程检查")))
    installed = sidecar_setup.preflight_sidecar_setup(
        _cfg(), action="start", env=env, interactive=False, as_json=True,
        assume_yes=True, probe_timeout=10.0,
        install_fn=lambda **kwargs: (_make_install(install_dir),
                                     {"ok": True, "returncode": 0})[1])
    assert installed["ok"] is True and installed["installed"] is True

    # 健康安装直接使用：不调用进程检查
    monkeypatch.setattr(
        sidecar_setup, "windows_sidecar_processes",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("健康安装不应调用进程检查")))
    healthy = sidecar_setup.preflight_sidecar_setup(
        _cfg(), action="start", env=env, interactive=False, as_json=True,
        assume_yes=True, probe_timeout=10.0,
        install_fn=_forbid_install)
    assert healthy["ok"] is True and healthy["installed"] is False


def test_windows_sidecar_processes_runner_parsing(monkeypatch, tmp_path):
    env = _win_env(monkeypatch, tmp_path)
    install_dir = _install_dir_for(env)
    captured: dict = {}

    def _runner(argv, child_env):
        captured["argv"] = list(argv)
        captured["env"] = dict(child_env)
        return SimpleNamespace(returncode=0, stdout='[{"pid": 123, "match": "exe"}]')

    result = _REAL_PROCESS_CHECK(
        str(install_dir), env={**env, "DQ_JIMENG_TOKEN": TOKEN},
        runner=_runner)
    assert result == {"known": True, "in_use": True, "pids": [123],
                      "code": "", "message": ""}
    argv = captured["argv"]
    assert argv[0].endswith("powershell.exe") or argv[0] == "powershell.exe"
    assert argv[1:4] == ["-NoProfile", "-NonInteractive", "-Command"]
    assert "DQ_JIMENG_TOKEN" not in captured["env"]
    assert captured["env"]["DQ_SIDECAR_CHECK_PY"].endswith("python.exe")
    assert captured["env"]["DQ_SIDECAR_CHECK_SCRIPT"].endswith(
        "jimeng_sidecar.py")
    assert captured["env"]["DQ_SIDECAR_CHECK_EXCLUDE_PID"] == str(os.getpid())
    assert "Get-CimInstance Win32_Process" in argv[4]

    empty = _REAL_PROCESS_CHECK(
        str(install_dir), env=env,
        runner=lambda argv, child_env: SimpleNamespace(
            returncode=0, stdout="[]"))
    assert empty["known"] is True and empty["in_use"] is False
    for bad in (
        SimpleNamespace(returncode=0, stdout="not-json"),
        SimpleNamespace(returncode=0, stdout='{"pid": true}'),
        SimpleNamespace(returncode=1, stdout="[]"),
    ):
        res = _REAL_PROCESS_CHECK(
            str(install_dir), env=env,
            runner=lambda argv, child_env, _bad=bad: _bad)
        assert res["known"] is False
        assert res["code"] == "sidecar_process_check_failed"

    def _raise_runner(argv, child_env):
        raise OSError("powershell missing")

    raised = _REAL_PROCESS_CHECK(
        str(install_dir), env=env, runner=_raise_runner)
    assert raised["known"] is False
    assert raised["code"] == "sidecar_process_check_failed"


def test_installer_timeout_interrupt_marker_and_recovery(monkeypatch, tmp_path):
    env = _win_env(monkeypatch, tmp_path)
    install_dir = _install_dir_for(env)

    class _TimeoutProc:
        killed = False

        def __init__(self):
            self.calls = 0

        def communicate(self, timeout=None):
            self.calls += 1
            if self.calls == 1:
                raise subprocess.TimeoutExpired("cmd", timeout)
            return ("partial", "")

        def kill(self):
            self.killed = True

    timeout_proc = _TimeoutProc()
    original_popen = sidecar_setup.subprocess.Popen
    monkeypatch.setattr(sidecar_setup.subprocess, "Popen",
                        lambda argv, **kwargs: timeout_proc)
    timed_out = sidecar_setup._run_windows_installer(
        str(install_dir), env=env, log_stream=io.StringIO(), timeout=0.1)
    monkeypatch.setattr(sidecar_setup.subprocess, "Popen", original_popen)
    assert timed_out["ok"] is False
    assert timed_out["error_code"] == "sidecar_install_timeout"
    assert timeout_proc.killed is True
    marker = Path(timed_out["incomplete_marker"])
    assert marker.exists()
    assert str(marker) in timed_out["error"]
    assert "派生" in timed_out["error"]

    # 未完成标记存在：拒绝自动覆盖/重装（锁可正常获取；无残留进程）
    calls: list[int] = []
    blocked = sidecar_setup.preflight_sidecar_setup(
        _cfg(), action="start", env=env, interactive=False, as_json=True,
        assume_yes=True, probe_timeout=10.0,
        install_fn=lambda **kwargs: calls.append(1) or {"ok": True})
    assert blocked["ok"] is False
    assert blocked["error_code"] == "sidecar_install_incomplete"
    assert str(marker) in blocked["error"]
    assert calls == []

    # 人工确认/删除标记后可恢复自动安装
    marker.unlink()
    recovered = sidecar_setup.preflight_sidecar_setup(
        _cfg(), action="start", env=env, interactive=False, as_json=True,
        assume_yes=True, probe_timeout=10.0,
        install_fn=lambda **kwargs: (_make_install(install_dir),
                                     {"ok": True, "returncode": 0})[1])
    assert recovered["ok"] is True and recovered["installed"] is True
    assert not marker.exists()

    # Ctrl+C：终止直接子进程、返回结构化失败、保留标记并释放锁
    shutil.rmtree(install_dir, ignore_errors=True)
    class _InterruptProc:
        killed = False
        returncode = None

        def communicate(self, timeout=None):
            if not self.killed:
                raise KeyboardInterrupt()
            return ("", "")

        def kill(self):
            self.killed = True

    interrupt_proc = _InterruptProc()
    monkeypatch.setattr(sidecar_setup.subprocess, "Popen",
                        lambda argv, **kwargs: interrupt_proc)
    interrupted = sidecar_setup._run_windows_installer(
        str(install_dir), env=env, log_stream=io.StringIO(), timeout=5.0)
    assert interrupted["ok"] is False
    assert interrupted["error_code"] == "sidecar_install_interrupted"
    assert interrupt_proc.killed is True
    marker2 = Path(interrupted["incomplete_marker"])
    assert marker2.exists()


def test_preflight_rechecks_same_account_inside_lock(monkeypatch, tmp_path):
    env = _win_env(monkeypatch, tmp_path)
    install_dir = _install_dir_for(env)
    missing = {
        "healthy": False, "status": "missing",
        "code": "sidecar_not_installed", "message": "missing",
        "installable": True, "install_dir": str(install_dir),
    }
    counter = {"n": 0}

    def _skip(account_id):
        counter["n"] += 1
        return "" if counter["n"] == 1 else "lifecycle_running"

    monkeypatch.setattr(sidecar_setup, "_active_lifecycle_skip_reason", _skip)
    calls: list[int] = []
    result = sidecar_setup.preflight_sidecar_setup(
        _cfg(account_id="acct-recheck"), action="start", env=env,
        interactive=False, as_json=True, assume_yes=True,
        probe_fn=lambda **kwargs: dict(missing),
        install_fn=lambda **kwargs: calls.append(1) or {"ok": True})
    assert result["ok"] is True
    assert result["skipped"] == "lifecycle_running"
    assert result["installed"] is False
    assert calls == []
    assert counter["n"] == 2


def test_cli_run_preflight_validation_blocks_install(
        monkeypatch, tmp_path, capsys):
    from dragon_quant.commands import sim_trade as sim_commands

    env = _win_env(monkeypatch, tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("DQ_JIMENG_ACCOUNT_ID", "acct-run-invalid")
    monkeypatch.setenv("DQ_JIMENG_TOKEN", TOKEN)
    monkeypatch.setenv("DQ_JIMENG_STRATEGY_ID", "strat-run-invalid")
    monkeypatch.setenv("DQ_JIMENG_ENDPOINT", "127.0.0.1:7001")
    monkeypatch.delenv("DQ_JIMENG_SIDECAR_CMD", raising=False)
    forbidden_calls: list[str] = []

    def _forbidden(name):
        def _raise(*args, **kwargs):
            forbidden_calls.append(name)
            raise AssertionError(f"{name} 不得在明确不可启动时调用")
        return _raise

    monkeypatch.setattr(sidecar_setup, "probe_windows_sidecar",
                        _forbidden("probe"))
    monkeypatch.setattr(sidecar_setup, "_run_windows_installer",
                        _forbidden("install"))
    monkeypatch.setattr(sim_main, "run_sim_trade", _forbidden("run"))

    base = dict(
        workspace=None, strategy=None, config=None, once=True, dry_run=False,
        poll_seconds=60, json=True, astra_shadow=False, account_id=None,
        token=None, strategy_id=None, endpoint=None, sidecar_cmd=None,
        yes=True)

    def _expect_failure(args, moment, message_part):
        capsys.readouterr()
        with _fixed_clock(moment):
            with pytest.raises(SystemExit) as excinfo:
                sim_commands._handle_run(args, None, True)
        assert excinfo.value.code == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is False
        assert message_part in payload["error"], payload
        assert forbidden_calls == []
        assert not _install_dir_for(env).exists()

    # 参数无效（poll<5）
    _expect_failure(SimpleNamespace(**{**base, "poll_seconds": 1}),
                    "2026-09-07T10:00:00+08:00", "--poll-seconds 不能小于 5")
    # --once 开盘前
    _expect_failure(SimpleNamespace(**base),
                    "2026-09-07T09:20:00+08:00", "当前尚未开盘")
    # --once 午间
    _expect_failure(SimpleNamespace(**base),
                    "2026-09-07T12:00:00+08:00", "当前午间休市")
    # 常驻收盘后
    _expect_failure(SimpleNamespace(**{**base, "once": False}),
                    "2026-09-07T15:10:00+08:00", "当前已收盘")
    # --once 收盘后
    _expect_failure(SimpleNamespace(**base),
                    "2026-09-07T15:10:00+08:00", "当前已收盘")
    # 影子策略无效（非固定 A）
    _expect_failure(SimpleNamespace(**{**base, "astra_shadow": True}),
                    "2026-09-07T10:00:00+08:00", "astra_shadow_target_mismatch")


def test_cli_run_active_or_busy_does_not_install_and_start_shadow_skips_preflight(
        monkeypatch, tmp_path, capsys):
    from dragon_quant.commands import sim_trade as sim_commands

    env = _win_env(monkeypatch, tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("DQ_JIMENG_ACCOUNT_ID", "acct-run-active")
    monkeypatch.setenv("DQ_JIMENG_TOKEN", TOKEN)
    monkeypatch.setenv("DQ_JIMENG_STRATEGY_ID", "strat-run-active")
    monkeypatch.setenv("DQ_JIMENG_ENDPOINT", "127.0.0.1:7001")
    monkeypatch.delenv("DQ_JIMENG_SIDECAR_CMD", raising=False)
    probe_calls: list[int] = []
    monkeypatch.setattr(
        sidecar_setup, "probe_windows_sidecar",
        lambda **kwargs: probe_calls.append(1) or {})
    monkeypatch.setattr(
        sidecar_setup, "_run_windows_installer",
        lambda **kwargs: (_ for _ in ()).throw(
            AssertionError("活跃/忙时不得安装")))

    def _raise_busy(**kwargs):
        raise sim_main.SimTradeBusy("同账户已有活跃运行")

    monkeypatch.setattr(sim_main, "run_sim_trade", _raise_busy)
    with _fixed_clock("2026-09-07T10:00:00+08:00"):
        session = lifecycle.begin_foreground(
            "acct-run-active", poll_seconds=60, trade_date="2026-09-07",
            selection=None, strategy_params=None, secret_token=TOKEN,
            account_config=_cfg(account_id="acct-run-active"),
            astra_shadow=False)
        try:
            args = SimpleNamespace(
                workspace=None, strategy=None, config=None, once=False,
                dry_run=False, poll_seconds=60, json=True,
                astra_shadow=False, account_id=None, token=None,
                strategy_id=None, endpoint=None, sidecar_cmd=None, yes=True)
            with pytest.raises(SystemExit) as excinfo:
                sim_commands._handle_run(args, None, True)
            assert excinfo.value.code == 1
            out = capsys.readouterr().out
            assert "同账户已有活跃运行" in out or "busy" in out
            assert probe_calls == []
        finally:
            session.finish("stopped")
            session.release_lease()

    # start 影子策略无效：低开销预检跳过 preflight（不探测/不安装）
    with _fixed_clock("2026-09-07T09:30:00+08:00"):
        args_start = SimpleNamespace(
            workspace=None, strategy=None, config=None, poll_seconds=60,
            detach=False, astra_shadow=True, json=True, yes=True)
        with pytest.raises(SystemExit) as excinfo:
            sim_commands._handle_start(args_start, True)
        assert excinfo.value.code == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is False
        assert payload["error_code"] == "astra_shadow_target_mismatch"
        assert probe_calls == []
        assert not _install_dir_for(env).exists()


# ── 打包：ZIP 与包资源一致；wheel/sdist 包含资源且隔离 venv 可用 ────────────

def test_zip_bundle_matches_package_resources():
    bundle = REPO / "artifacts" / "dragon-quant-windows-sidecar.zip"
    assert bundle.is_file()
    with zipfile.ZipFile(bundle) as archive:
        assert sorted(archive.namelist()) == sorted(
            sidecar_setup.INSTALLER_BUNDLE_FILES)
        for name in sidecar_setup.INSTALLER_BUNDLE_FILES:
            assert archive.read(name) == (PACKAGE_DIR / name).read_bytes()


def _build_distributions(tmp_path: Path) -> tuple[Path, Path]:
    result = subprocess.run(
        [sys.executable, "-m", "build", "--no-isolation", "--wheel",
         "--sdist", "--outdir", str(tmp_path)],
        cwd=str(REPO), capture_output=True, text=True, timeout=300)
    if result.returncode != 0:
        pytest.skip(f"build unavailable: {result.stderr[-400:]}")
    wheels = sorted(tmp_path.glob("*.whl"))
    sdists = sorted(tmp_path.glob("*.tar.gz"))
    assert wheels and sdists, result.stderr
    return wheels[-1], sdists[-1]


def test_wheel_and_sdist_include_sidecar_resources_and_isolated_venv_materialize(
        tmp_path):
    wheel, sdist = _build_distributions(tmp_path)
    expected_members = {
        f"dragon_quant/sim_trade/{name}"
        for name in sidecar_setup.INSTALLER_BUNDLE_FILES
    }
    with zipfile.ZipFile(wheel) as archive:
        assert expected_members <= set(archive.namelist())
        for name in sidecar_setup.INSTALLER_BUNDLE_FILES:
            assert archive.read(f"dragon_quant/sim_trade/{name}") == (
                PACKAGE_DIR / name).read_bytes()
    with tarfile.open(sdist) as archive:
        names = set(archive.getnames())
        for name in sidecar_setup.INSTALLER_BUNDLE_FILES:
            suffix = f"dragon_quant/sim_trade/{name}"
            matches = [member for member in names if member.endswith(suffix)]
            assert matches, f"sdist 缺少 {suffix}"
            extracted = archive.extractfile(matches[0]).read()
            assert extracted == (PACKAGE_DIR / name).read_bytes()

    venv_dir = tmp_path / "venv"
    subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True,
                   capture_output=True, text=True, timeout=180)
    python = venv_dir / "bin" / "python"
    if not python.exists():
        python = venv_dir / "Scripts" / "python.exe"
    subprocess.run(
        [str(python), "-m", "pip", "install", "--no-deps", "--no-index",
         str(wheel)],
        check=True, capture_output=True, text=True, timeout=180)
    other_cwd = tmp_path / "other-cwd"
    other_cwd.mkdir()
    consumer = tmp_path / "consume.py"
    consumer.write_text(r'''
import hashlib, json, os, sys
from pathlib import Path
import dragon_quant.sim_trade.sidecar_setup as setup

data_dir = Path(os.environ["DQ_DATA_DIR"])
assert not data_dir.exists(), "import 不应创建 DQ_DATA_DIR"
dest = Path(sys.argv[1])
files = setup.materialize_installer_bundle(dest)
result = {}
for name, path in sorted(files.items()):
    raw = path.read_bytes()
    result[name] = [len(raw), hashlib.sha256(raw).hexdigest()]
print(json.dumps(result, sort_keys=True))
assert not data_dir.exists(), "materialize 不应创建 DQ_DATA_DIR"
assert setup.SETUP_DOC_URL.endswith("/docs/guides/sim-trade-setup.md")
''', encoding="utf-8")
    env = {
        "HOME": str(tmp_path / "home"),
        "DQ_DATA_DIR": str(tmp_path / "does-not-exist"),
        "PATH": os.environ.get("PATH", ""),
    }
    (tmp_path / "home").mkdir()
    materialized = tmp_path / "materialized"
    proc = subprocess.run(
        [str(python), "-I", str(consumer), str(materialized)],
        cwd=str(other_cwd), env=env, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    got = json.loads(proc.stdout.strip().splitlines()[-1])
    import hashlib
    expected = {
        name: [len((PACKAGE_DIR / name).read_bytes()),
               hashlib.sha256((PACKAGE_DIR / name).read_bytes()).hexdigest()]
        for name in sidecar_setup.INSTALLER_BUNDLE_FILES
    }
    assert got == expected
