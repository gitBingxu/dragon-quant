"""Windows 原生 gm sidecar：打包、脚本安全约束、SSH 命令解析与离线协议回归。"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from dragon_quant.sim_trade import config as sim_config
from dragon_quant.sim_trade import jimeng_sidecar
from dragon_quant.sim_trade.broker import BrokerError
from dragon_quant.sim_trade.jimeng import JimengSidecarBroker

REPO = Path(__file__).resolve().parents[2]
BUILD_SCRIPT = REPO / "scripts" / "build_jimeng_sidecar_windows_bundle.py"
PACKAGE_DIR = REPO / "dragon_quant" / "sim_trade"
PS1 = PACKAGE_DIR / "setup_jimeng_sidecar_windows.ps1"
CMD = PACKAGE_DIR / "setup_jimeng_sidecar_windows.cmd"
WRAPPER_CMD = REPO / "scripts" / "setup_jimeng_sidecar_windows.cmd"
WRAPPER_PS1 = REPO / "scripts" / "setup_jimeng_sidecar_windows.ps1"
SIDECAR = PACKAGE_DIR / "jimeng_sidecar.py"
STUB = PACKAGE_DIR / "gm_strategy_stub.py"
FAKE_SIDECAR = REPO / "dragon_quant" / "tests" / "e2e" / "fixtures" / "fake_jimeng_sidecar.py"
TRACKED_BUNDLE = REPO / "artifacts" / "dragon-quant-windows-sidecar.zip"
README = REPO / "README.md"
TRADING_DOC = REPO / "docs" / "agent" / "trading.md"

DOC_SSH_CMD = (
    r'ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=15 '
    r'-o ServerAliveInterval=15 user@win-host "cmd.exe /d /c call '
    r'\"C:\Users\John Doe\AppData\Local\dq-gm-sidecar\run-sidecar.cmd\""'
)
EXPECTED_REMOTE = r'cmd.exe /d /c call "C:\Users\John Doe\AppData\Local\dq-gm-sidecar\run-sidecar.cmd"'


def _cfg(**overrides) -> sim_config.SimAccountConfig:
    base = dict(account_id="acct-0001", token="tok-secret-1234",
                strategy_id="strat-0001", endpoint="127.0.0.1:7001",
                sidecar_cmd="")
    base.update(overrides)
    return sim_config.SimAccountConfig(**base)


def test_bundle_zip_contains_only_single_source_files(tmp_path):
    output = tmp_path / "dq-sidecar.zip"
    result = subprocess.run(
        [sys.executable, str(BUILD_SCRIPT), "--output", str(output)],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert output.is_file()
    expected = {
        "setup_jimeng_sidecar_windows.cmd": CMD,
        "setup_jimeng_sidecar_windows.ps1": PS1,
        "jimeng_sidecar.py": SIDECAR,
        "gm_strategy_stub.py": STUB,
    }
    with zipfile.ZipFile(output) as zf:
        names = sorted(zf.namelist())
        assert names == sorted(expected)
        for name, source in expected.items():
            assert zf.read(name) == source.read_bytes()
        assert zf.testzip() is None
    assert TRACKED_BUNDLE.is_file(), "仓库内可分发包制品缺失"
    assert TRACKED_BUNDLE.read_bytes() == output.read_bytes(), (
        "artifacts/dragon-quant-windows-sidecar.zip 与当前打包源不一致，"
        "请重跑 scripts/build_jimeng_sidecar_windows_bundle.py"
    )


def test_windows_installer_scripts_static_contract():
    assert PS1.read_bytes().startswith(b"\xef\xbb\xbf")
    assert all(byte < 128 for byte in CMD.read_bytes())
    ps1 = PS1.read_text(encoding="utf-8-sig")
    cmd = CMD.read_text(encoding="utf-8")
    # 固定 Python/哈希/Authenticode 与独立 venv/VC++/离线验证契约
    assert "https://www.python.org/ftp/python/3.13.17/python-3.13.17-amd64.exe" in ps1
    assert "5da012101ba2e17113a9a1cd901e9ce1441086f2b7ecb5de06ec94163899a190" in ps1
    assert "Get-AuthenticodeSignature" in ps1
    assert "CN=Python Software Foundation" in ps1
    assert "gm==$GmVersion" in ps1 and "$GmVersion = '3.0.194'" in ps1
    assert "& $Exe @PrefixArgs -c $probe 2>$null" in ps1
    assert "sys.implementation.name" in ps1
    assert "platform.machine()" in ps1
    assert "sysconfig.get_platform()" in ps1
    assert "$implementation -eq 'cpython'" in ps1
    assert "$platformTag -eq 'win-amd64'" in ps1
    assert "Assert-X64Windows" in ps1 and "PROCESSOR_ARCHITECTURE" in ps1
    assert "ARM64" in ps1
    assert "InstallAllUsers=0" in ps1 and "PrependPath=0" in ps1
    assert "PIP_USER = '0'" in ps1
    assert "https://aka.ms/vs/17/release/vc_redist.x64.exe" in ps1
    assert "Microsoft Corporation" in ps1
    assert "hello" in ps1 and "shutdown" in ps1 and "sdk_available" in ps1
    assert "Get-Service -Name sshd" in ps1
    assert "dragon-quant sim-trade config set --sidecar-cmd" in ps1
    assert r'''$remoteForConfig = $remoteCommand.Replace('"', '\"')''' in ps1
    assert "BatchMode=yes" in ps1 and "StrictHostKeyChecking=yes" in ps1
    pip_lines = [line for line in ps1.splitlines()
                 if "-m pip install" in line]
    assert len(pip_lines) == 1
    assert "--only-binary=:all:" in pip_lines[0]
    assert "--user" not in pip_lines[0]
    # 禁止自动修改网络/SSH/防火墙/authorized_keys（注释/提示文本除外）
    code_lines = [line for line in ps1.splitlines()
                  if not line.lstrip().startswith("#")]
    code = "\n".join(code_lines)
    forbidden = (
        "Set-Service", "Start-Service", "Stop-Service", "New-NetFirewallRule",
        "Enable-NetFirewallRule", "Add-WindowsCapability", "Enable-PSRemoting",
        "netsh advfirewall", "Set-ItemProperty",
    )
    for token in forbidden:
        assert token not in code, f"安装器不应自动修改系统/SSH: {token}"
    for line in code_lines:
        if "authorized_keys" in line:
            assert "Write-Host" in line, f"安装器不能写入 authorized_keys: {line}"
    # .cmd 入口只调用同包 PowerShell 并保留退出码
    assert "setup_jimeng_sidecar_windows.ps1" in cmd
    assert "-ExecutionPolicy Bypass -File" in cmd
    assert "exit /b %RC%" in cmd
    # scripts/ 旧入口仅为薄兼容 wrapper，指向唯一 canonical 包资源，不维护副本
    old_cmd_bytes = WRAPPER_CMD.read_bytes()
    old_ps1_bytes = WRAPPER_PS1.read_bytes()
    assert all(byte < 128 for byte in old_cmd_bytes)
    assert all(byte < 128 for byte in old_ps1_bytes)
    old_cmd = old_cmd_bytes.decode("ascii")
    old_ps1 = old_ps1_bytes.decode("ascii")
    assert r"dragon_quant\sim_trade\setup_jimeng_sidecar_windows.cmd" in old_cmd
    assert r"dragon_quant\sim_trade\setup_jimeng_sidecar_windows.ps1" in old_ps1
    assert "exit /b %ERRORLEVEL%" in old_cmd
    assert "& $canonical @args" in old_ps1
    assert "Assert-X64Windows" not in old_ps1
    assert "Start-Process" not in old_ps1
    build_script = BUILD_SCRIPT.read_text(encoding="utf-8")
    assert "/private/tmp/dq-gmtrade-20261230" not in build_script
    assert 'DEFAULT_OUTPUT = REPO / "artifacts" / "dragon-quant-windows-sidecar.zip"' in build_script
    assert 'PACKAGE_DIR = REPO / "dragon_quant" / "sim_trade"' in build_script
    assert 'REPO / "scripts" / "setup_jimeng_sidecar_windows' not in build_script
    readme = README.read_text(encoding="utf-8")
    assert "/private/tmp/dq-gmtrade-20261230" not in readme
    assert "artifacts/dragon-quant-windows-sidecar.zip" in readme
    trading = TRADING_DOC.read_text(encoding="utf-8")
    assert "artifacts/dragon-quant-windows-sidecar.zip" in trading
    assert ".venv/bin/python scripts/build_jimeng_sidecar_windows_bundle.py" in trading


def test_python_probe_runs_with_c_and_reports_platform_fields():
    ps1 = PS1.read_text(encoding="utf-8-sig")
    probe_line = next(
        line.strip() for line in ps1.splitlines()
        if line.strip().startswith("$probe = '")
    )
    probe = probe_line[len("$probe = '"):-1].replace("''", "'")
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stdout.splitlines()
             if line.startswith("DQPY|")]
    assert len(lines) == 1
    parts = lines[0].split("|")
    assert len(parts) == 9
    major, minor, patch, bits, implementation, machine, platform_tag, executable = parts[1:]
    assert major == "3" and int(minor) >= 10 and int(bits) == 64
    assert implementation == "cpython"
    assert machine and platform_tag and Path(executable).is_file()
    # 非 Windows x64 平台必须不被兼容性检查接受；ARM64/PyPy 同理由静态契约拒绝。
    machine_l = machine.lower()
    is_win_x64 = (machine_l in {"amd64", "x86_64"}
                  and platform_tag.lower() == "win-amd64")
    if sys.platform != "win32":
        assert is_win_x64 is False


def test_documented_ssh_command_shlex_and_shell_quoting():
    argv = shlex.split(DOC_SSH_CMD)
    assert argv[0] == "ssh"
    assert argv[1] == "-T"
    options = {}
    index = 2
    while index < len(argv) and argv[index] == "-o":
        key, value = argv[index + 1].split("=", 1)
        options[key] = value
        index += 2
    assert options == {
        "BatchMode": "yes",
        "StrictHostKeyChecking": "yes",
        "ConnectTimeout": "15",
        "ServerAliveInterval": "15",
    }
    assert argv[index] == "user@win-host"
    assert argv[index + 1] == EXPECTED_REMOTE
    assert len(argv) == index + 2
    assert "tok-secret" not in " ".join(argv)
    assert "StrictHostKeyChecking=no" not in DOC_SSH_CMD

    readme = README.read_text(encoding="utf-8")
    trading = TRADING_DOC.read_text(encoding="utf-8")
    readme_line = next(
        line.strip() for line in readme.splitlines()
        if line.strip().startswith(
            "dragon-quant sim-trade config set --sidecar-cmd 'ssh ")
    )
    assert readme_line.endswith("'")
    readme_cmd = readme_line.split("--sidecar-cmd '", 1)[1][:-1]
    readme_argv = shlex.split(readme_cmd)
    assert readme_argv[0] == "ssh" and readme_argv[1] == "-T"
    assert readme_argv[-2] == "user@win-host"
    assert readme_argv[-1] == (
        r'cmd.exe /d /c call "C:\Users\me\AppData\Local\dq-gm-sidecar\run-sidecar.cmd"')
    spaced_argv = shlex.split(readme_cmd.replace(r"C:\Users\me", r"C:\Users\John Doe"))
    assert spaced_argv[-1] == EXPECTED_REMOTE
    for text in (readme, trading):
        assert "BatchMode=yes" in text
        assert "StrictHostKeyChecking=yes" in text
        assert "ConnectTimeout=15" in text
        assert "ServerAliveInterval=15" in text
        assert "cmd.exe /d /c call" in text
        assert "127.0.0.1:7001" in text
        assert "退役" in text
        assert "run-sidecar.cmd" in text
    assert "build_jimeng_sidecar_windows_bundle.py" in readme
    assert "artifacts/dragon-quant-windows-sidecar.zip" in readme
    assert "setup_jimeng_sidecar_windows.cmd" in readme
    assert "不会启用/安装 SSH" in readme
    assert "不会自动启用/修改 SSH" in trading or "不自动启用/安装 SSH" in trading
    assert "```mermaid" in readme and "```mermaid" in trading
    # 文档不得声称真实 Windows 已实测
    assert "真实 Windows 尚未验证" in readme or "未在真实 Windows" in readme
    assert "尚未在本环境执行" in trading or "尚未" in trading


def test_docker_deployment_retired_no_live_references():
    removed = [
        REPO / "docker" / "jimeng-sidecar" / "Dockerfile",
        REPO / "scripts" / "setup_jimeng_sidecar.sh",
    ]
    for path in removed:
        assert not path.exists(), path
    assert not (REPO / "docker").exists()

    runtime_and_skills = [
        REPO / "dragon_quant" / "cli.py",
        PACKAGE_DIR / "jimeng.py",
        PACKAGE_DIR / "sidecar_setup.py",
        REPO / "skills" / "dragon-quant" / "references" / "commands.md",
        REPO / "skills" / "dragon-quant" / "references" / "safety.md",
        REPO / "skills" / "dragon-quant" / "references" / "sim-trade.md",
    ]
    for path in runtime_and_skills:
        text = path.read_text(encoding="utf-8")
        for forbidden in ("Docker", "docker/", "setup_jimeng_sidecar.sh"):
            assert forbidden not in text, (path, forbidden)

    current_docs = [
        README,
        TRADING_DOC,
        REPO / "docs" / "guides" / "sim-trade-setup.md",
        REPO / "docs" / "agent" / "development.md",
    ]
    for path in current_docs:
        text = path.read_text(encoding="utf-8")
        for forbidden in (
                "docker run", "setup_jimeng_sidecar.sh",
                "docker/jimeng-sidecar", "Dockerfile", "重建镜像"):
            assert forbidden not in text, (path, forbidden)
        for line in text.splitlines():
            if "docker" in line.lower():
                assert "退役" in line, (path, line)
    guide = (REPO / "docs" / "guides" / "sim-trade-setup.md").read_text(
        encoding="utf-8")
    assert "旧 Docker 部署已退役" in guide

    bs_doc = (REPO / "dragon_quant" / "review_account" /
              "BS_SIM_TRADE.md").read_text(encoding="utf-8")
    assert "../../docker/jimeng-sidecar/Dockerfile" not in bs_doc
    assert "Docker 部署路径已退役" in bs_doc

    historical = [
        REPO / "docs" / "solutions" / "2026-12-23-sim-trade-jimeng-design.md",
        REPO / "docs" / "solutions" / "2026-12-25-sim-trade-agent-lifecycle-design.md",
        REPO / "docs" / "solutions" / "2026-12-27-sim-trade-readiness.md",
        REPO / "docs" / "research" / "2026-12-23-sim-account-broker-research.md",
        REPO / "docs" / "research" / "workspace" / "sim-account-broker" /
        "draft.md",
        REPO / "docs" / "research" / "workspace" / "sim-account-broker" /
        "notes" / "thread-b-jimeng.md",
        REPO / "archived_md" / "review_account" /
        "2026-12-24-sim-trade-execution-review.md",
    ]
    for path in historical:
        text = path.read_text(encoding="utf-8")
        assert "superseded" in text, path
        assert "sim-trade-setup.md" in text, path


def _write_fake_ssh(tmp_path: Path) -> Path:
    fake_dir = tmp_path / "fake ssh dir"
    fake_dir.mkdir()
    script = fake_dir / "fake ssh"
    code = f"""#!{sys.executable}
import os
import sys

args = sys.argv[1:]
expected_opts = {{
    "BatchMode": "yes",
    "StrictHostKeyChecking": "yes",
    "ConnectTimeout": "15",
    "ServerAliveInterval": "15",
}}
if not args or args[0] != "-T":
    raise SystemExit("missing -T")
opts = {{}}
i = 1
while i < len(args) and args[i] == "-o":
    if i + 1 >= len(args):
        raise SystemExit("missing -o value")
    key, value = args[i + 1].split("=", 1)
    opts[key] = value
    i += 2
if opts != expected_opts:
    raise SystemExit(f"bad options: {{opts!r}}")
if i + 2 != len(args):
    raise SystemExit(f"expected destination + one remote command, got {{args[i:]!r}}")
if args[i] != "user@win-host":
    raise SystemExit(f"bad destination: {{args[i]!r}}")
if args[i + 1] != {EXPECTED_REMOTE!r}:
    raise SystemExit(f"bad remote command: {{args[i + 1]!r}}")
if any("tok-secret" in arg for arg in args):
    raise SystemExit("token leaked into ssh argv")
sidecar = os.environ["DQ_FAKE_SIDECAR_PATH"]
os.execv(sys.executable, [sys.executable, sidecar])
"""
    script.write_text(code, encoding="utf-8")
    script.chmod(0o755)
    return script


def _remote_cmd(fake_ssh: Path) -> str:
    return shlex.join([
        str(fake_ssh), "-T",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "ConnectTimeout=15",
        "-o", "ServerAliveInterval=15",
        "user@win-host", EXPECTED_REMOTE,
    ])


def test_remote_like_subprocess_stdio_utf8_hello_and_shutdown(monkeypatch, tmp_path):
    fake_ssh = _write_fake_ssh(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    monkeypatch.setenv("DQ_FAKE_SIDECAR_PATH", str(FAKE_SIDECAR))
    monkeypatch.setenv("DQ_FAKE_SIDECAR_MODE", "normal")
    monkeypatch.setenv("DQ_FAKE_SIDECAR_LOG", str(log_path))
    monkeypatch.delenv("DQ_FAKE_SIDECAR_FAIL_METHOD", raising=False)
    account_id = "acct-测试-UTF8"
    cfg = _cfg(account_id=account_id, sidecar_cmd=_remote_cmd(fake_ssh))
    with JimengSidecarBroker(cfg, login_timeout=15.0) as broker:
        assert broker.protocol_version == 1
        assert broker.gm_version == "fake-3.0.194"
        cash = broker.get_cash()
        assert cash["account_id"] == account_id
        assert broker.get_positions() == []
    calls = [json.loads(line) for line in
             log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    methods = [call["method"] for call in calls]
    assert methods[0] == "hello" and methods[-1] == "shutdown"
    assert "login" in methods and "get_cash" in methods
    assert len([m for m in methods if m == "shutdown"]) == 1
    login_call = next(call for call in calls if call["method"] == "login")
    assert login_call["params"]["account_id"] == account_id
    assert login_call["params"]["token"] == "***REDACTED***"


def test_remote_like_sidecar_error_does_not_resend_order(monkeypatch, tmp_path):
    fake_ssh = _write_fake_ssh(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    monkeypatch.setenv("DQ_FAKE_SIDECAR_PATH", str(FAKE_SIDECAR))
    monkeypatch.setenv("DQ_FAKE_SIDECAR_MODE", "normal")
    monkeypatch.setenv("DQ_FAKE_SIDECAR_LOG", str(log_path))
    monkeypatch.setenv("DQ_FAKE_SIDECAR_FAIL_METHOD", "order_volume")
    cfg = _cfg(sidecar_cmd=_remote_cmd(fake_ssh))
    broker = JimengSidecarBroker(cfg, login_timeout=15.0)
    try:
        broker.connect()
        with pytest.raises(BrokerError) as excinfo:
            broker.order_volume(symbol="SHSE.600001", volume=100, side="BUY",
                                position_effect="open")
        assert excinfo.value.code == "broker_error"
    finally:
        broker.close()
    calls = [json.loads(line) for line in
             log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    order_calls = [call for call in calls if call["method"] == "order_volume"]
    assert len(order_calls) == 1 and order_calls[0]["ok"] is False
    assert calls[-1]["method"] == "shutdown"


def _gm_import_module_name(filename, sys_path):
    """Mirror observed gm.api.run prefix mapping to import_module name (offline)."""
    normalized = [entry.replace("\\", "/") for entry in sys_path]
    prefix = max((os.path.commonprefix([entry, filename])
                  for entry in normalized), key=len)
    module = filename.replace(prefix, "", 1).lstrip("/")
    if module.endswith(".py"):
        module = module[:-3]
    return module.replace("/", ".").replace("\\", ".")


def test_windows_stub_path_normalized_for_gm_import_and_posix_unchanged():
    sidecar_dir = r"C:\Users\bing\AppData\Local\dq-gm-sidecar"
    raw_stub = sidecar_dir + r"\gm_strategy_stub.py"
    windows_sys_path = [sidecar_dir, sidecar_dir + r"\.venv\Lib\site-packages"]
    # 未规范化时复现真实 Windows 失败：gm 按 '/' 前缀匹配后映射成 .Users.bing...
    buggy = _gm_import_module_name(raw_stub, windows_sys_path)
    assert buggy == ".Users.bing.AppData.Local.dq-gm-sidecar.gm_strategy_stub"
    normalized = jimeng_sidecar._stub_import_path(raw_stub, separator="\\")
    assert normalized == "C:/Users/bing/AppData/Local/dq-gm-sidecar/gm_strategy_stub.py"
    # 保留原绝对文件位置，且 gm 的前缀映射得到可导入的 gm_strategy_stub。
    assert normalized.startswith("C:/Users/bing/AppData/Local/dq-gm-sidecar/")
    assert _gm_import_module_name(normalized, windows_sys_path) == "gm_strategy_stub"
    local_stub = str(SIDECAR.with_name("gm_strategy_stub.py").resolve())
    assert jimeng_sidecar._stub_import_path(local_stub) == local_stub.replace(os.sep, "/")
    if os.sep == "/":
        assert jimeng_sidecar._stub_import_path(local_stub) == local_stub


def _write_fake_gm(root: Path) -> None:
    (root / "gm" / "model").mkdir(parents=True)
    (root / "gm" / "__init__.py").write_text(
        "print('{\\\"id\\\": 1, \\\"ok\\\": true, \\\"result\\\": {\\\"protocol\\\": 999}}')\n"
        "__version__ = '3.0.194'\n",
        encoding="utf-8",
    )
    (root / "gm" / "__version__.py").write_text(
        "__version__ = '3.0.194'\n", encoding="utf-8")
    (root / "gm" / "model" / "__init__.py").write_text("", encoding="utf-8")
    (root / "gm" / "model" / "storage.py").write_text(
        "from types import SimpleNamespace\ncontext = SimpleNamespace(inside_accounts={})\n",
        encoding="utf-8",
    )
    (root / "gm" / "api.py").write_text(
        "import os\nimport time\n"
        "print('{\\\"id\\\": 1, \\\"ok\\\": true, \\\"result\\\": {\\\"protocol\\\": 999}}')\n"
        "MODE_LIVE = 2\n"
        "class _Basic:\n"
        "    def __init__(self):\n"
        "        self.running = True\n"
        "    def run(self, strategy_id, filename, mode, token, serv_addr):\n"
        "        from gm.model.storage import context\n"
        "        filename_log = os.environ.get('DQ_TEST_RUN_FILENAME')\n"
        "        if filename_log:\n"
        "            with open(filename_log, 'w', encoding='utf-8') as fh:\n"
        "                fh.write(filename)\n"
        "        context.inside_accounts[os.environ['DQ_TEST_ACCOUNT']] = {}\n"
        "        while self.running:\n"
        "            time.sleep(0.01)\n"
        "basic = _Basic()\n"
        "class _Query:\n"
        "    def get_cash(self, account_id):\n"
        "        return {'account_id': account_id, 'available': 100000.0, 'nav': 100000.0}\n"
        "    def get_position(self, account_id):\n"
        "        return []\n"
        "class _Trade:\n"
        "    def get_orders(self):\n"
        "        return []\n"
        "    def get_execution_reports(self):\n"
        "        return []\n"
        "query = _Query()\ntrade = _Trade()\n",
        encoding="utf-8",
    )


def test_actual_sidecar_main_fd_redirect_utf8_and_shutdown(monkeypatch, tmp_path):
    fake_gm = tmp_path / "fake_gm"
    _write_fake_gm(fake_gm)
    account_id = "acct-测试-UTF8"
    run_log = tmp_path / "run_filename.txt"
    monkeypatch.setenv("PYTHONPATH", str(fake_gm))
    monkeypatch.setenv("DQ_TEST_ACCOUNT", account_id)
    monkeypatch.setenv("DQ_TEST_RUN_FILENAME", str(run_log))
    cfg = _cfg(account_id=account_id, sidecar_cmd=shlex.join(
        [sys.executable, "-X", "utf8", "-u", str(SIDECAR)]))
    with JimengSidecarBroker(cfg, login_timeout=15.0) as broker:
        assert broker.protocol_version == 1
        assert broker.gm_version == "3.0.194"
        assert broker.login_result["account_id"] == account_id
        cash = broker.get_cash()
        assert cash["account_id"] == account_id
        assert broker.get_positions() == []
    # 模拟 gm 打印的伪造 JSON 未进入协议流（否则 hello protocol=999 会失败）；
    # 同时验证 redirect 后 stderr 收到 gm 噪声。
    assert any("protocol" in line for line in broker._stderr_tail)
    expected_stub = str(SIDECAR.with_name("gm_strategy_stub.py").resolve()).replace(
        os.sep, "/")
    actual_stub = run_log.read_text(encoding="utf-8")
    assert actual_stub == expected_stub
    assert "\\" not in actual_stub
