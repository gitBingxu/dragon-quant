# 掘金 gm SDK sidecar Windows 原生安装器（独立 venv，不修改 PATH、不启用 SSH/防火墙/凭据）。
# 用法（在解压后的 bundle 目录内）：
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\setup_jimeng_sidecar_windows.ps1 [-InstallDir <目录>]
# 说明：本脚本不会写入 token，不会安装/启动 SSH 服务，不会改防火墙或 authorized_keys；
# 仅以只读方式检测 sshd 服务并打印后续人工配置提示。
[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'dq-gm-sidecar')
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
} catch {
}

$PythonVersion = '3.13.17'
# 官方校验证据：https://www.python.org/downloads/release/python-31317/ 发布页
# 对 python-3.13.17-amd64.exe 列出该 SHA256；同页 Sigstore bundle
# (python-3.13.17-amd64.exe.sigstore) 的 SHA2_256 messageDigest 解码一致。
$PythonInstallerUrl = 'https://www.python.org/ftp/python/3.13.17/python-3.13.17-amd64.exe'
$PythonInstallerSha256 = '5da012101ba2e17113a9a1cd901e9ce1441086f2b7ecb5de06ec94163899a190'
$GmVersion = '3.0.194'
$VcRedistUrl = 'https://aka.ms/vs/17/release/vc_redist.x64.exe'
$SupportedMinorVersions = @(10, 11, 12, 13)

function Assert-X64Windows {
    if (-not [Environment]::Is64BitOperatingSystem) {
        throw '仅支持 64 位 x64 Windows（当前不是 64 位系统）'
    }
    $arch = [string]$env:PROCESSOR_ARCHITECTURE
    if ($env:PROCESSOR_ARCHITEW6432) {
        $arch = [string]$env:PROCESSOR_ARCHITEW6432
    }
    if ($arch -ne 'AMD64') {
        throw "仅支持 x64 Windows（当前架构: $arch）；拒绝在 32 位或 ARM64 上安装 x64 gm sidecar"
    }
}

function Write-Info([string]$Message) {
    Write-Host "[dq-sidecar] $Message"
}

function Save-Download([string]$Url, [string]$Destination) {
    Write-Info "下载: $Url"
    try {
        Invoke-WebRequest -Uri $Url -OutFile $Destination -UseBasicParsing -TimeoutSec 300
    } catch {
        throw "下载失败: $Url ($($_.Exception.Message))"
    }
    if (-not (Test-Path -LiteralPath $Destination)) {
        throw "下载未生成文件: $Destination"
    }
}

function Get-PythonInfo([string]$Exe, [string[]]$PrefixArgs = @()) {
    $probe = 'import platform, struct, sys, sysconfig; print(''DQPY|%d|%d|%d|%d|%s|%s|%s|%s'' % (sys.version_info[0], sys.version_info[1], sys.version_info[2], struct.calcsize(''P'') * 8, sys.implementation.name, platform.machine(), sysconfig.get_platform(), sys.executable))'
    try {
        $output = & $Exe @PrefixArgs -c $probe 2>$null
        if ($LASTEXITCODE -ne 0) {
            return $null
        }
    } catch {
        return $null
    }
    foreach ($line in @($output)) {
        $text = [string]$line
        if ($text -match '^DQPY\|(\d+)\|(\d+)\|(\d+)\|(\d+)\|([^|]+)\|([^|]+)\|([^|]+)\|(.+)$') {
            $major = [int]$Matches[1]
            $minor = [int]$Matches[2]
            $patch = [int]$Matches[3]
            $bits = [int]$Matches[4]
            $implementation = $Matches[5].ToLowerInvariant()
            $machine = $Matches[6].ToLowerInvariant()
            $platformTag = $Matches[7].ToLowerInvariant()
            $executable = $Matches[8]
            $isX64Machine = ($machine -eq 'amd64' -or $machine -eq 'x86_64') -and ($platformTag -eq 'win-amd64')
            $compatible = ($major -eq 3 -and $SupportedMinorVersions -contains $minor -and $bits -eq 64 -and $implementation -eq 'cpython' -and $isX64Machine)
            return [pscustomobject]@{
                Major = $major
                Minor = $minor
                Patch = $patch
                Bits = $bits
                Implementation = $implementation
                Machine = $machine
                Platform = $platformTag
                Executable = $executable
                Version = "$major.$minor.$patch"
                Compatible = $compatible
            }
        }
    }
    return $null
}

function Find-CompatiblePython([string]$BundledPath) {
    if (Test-Path -LiteralPath $BundledPath) {
        $info = Get-PythonInfo -Exe $BundledPath
        if ($null -eq $info) {
            throw "已存在的捆绑 Python 无法运行: $BundledPath；请删除或换 -InstallDir 后重跑"
        }
        if (-not $info.Compatible) {
            throw "已存在的捆绑 Python 不受支持（$($info.Version), $($info.Bits)-bit, $($info.Implementation), $($info.Machine)/$($info.Platform)）: $BundledPath；仅支持 CPython 3.10-3.13 x64，请删除或换 -InstallDir 后重跑"
        }
        Write-Info "复用安装目录内 Python: $BundledPath ($($info.Version), $($info.Bits)-bit)"
        return $info
    }

    $candidates = New-Object System.Collections.ArrayList
    $pyLauncher = Get-Command 'py.exe' -ErrorAction SilentlyContinue
    if ($null -ne $pyLauncher) {
        foreach ($minor in @(13, 12, 11, 10)) {
            $null = $candidates.Add(@{ Exe = $pyLauncher.Source; Args = @("-3.$minor") })
        }
    }
    foreach ($name in @('python.exe', 'python')) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($null -ne $cmd) {
            $null = $candidates.Add(@{ Exe = $cmd.Source; Args = @() })
        }
    }
    foreach ($minor in @(13, 12, 11, 10)) {
        $common = Join-Path $env:LOCALAPPDATA "Programs\Python\Python3$minor\python.exe"
        if (Test-Path -LiteralPath $common) {
            $null = $candidates.Add(@{ Exe = $common; Args = @() })
        }
        $common32 = Join-Path $env:ProgramFiles "Python3$minor\python.exe"
        if (Test-Path -LiteralPath $common32) {
            $null = $candidates.Add(@{ Exe = $common32; Args = @() })
        }
    }

    $seen = @{}
    foreach ($candidate in $candidates) {
        $key = ($candidate.Exe + '|' + ($candidate.Args -join ' '))
        if ($seen.ContainsKey($key)) { continue }
        $seen[$key] = $true
        $info = Get-PythonInfo -Exe $candidate.Exe -PrefixArgs $candidate.Args
        if ($null -ne $info -and $info.Compatible) {
            Write-Info "检测到可用 Python: $($info.Executable) ($($info.Version), $($info.Bits)-bit)"
            return $info
        }
    }
    return $null
}

function Install-BundledPython([string]$PythonDir, [string]$TempDir) {
    Assert-X64Windows
    $installer = Join-Path $TempDir "python-$PythonVersion-amd64.exe"
    Save-Download -Url $PythonInstallerUrl -Destination $installer
    $actualHash = (Get-FileHash -LiteralPath $installer -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actualHash -ne $PythonInstallerSha256.ToLowerInvariant()) {
        throw "Python 安装包 SHA256 不匹配（期望 $PythonInstallerSha256，实际 $actualHash）"
    }
    $sig = Get-AuthenticodeSignature -LiteralPath $installer
    if (($sig.Status -ne 'Valid') -or ($null -eq $sig.SignerCertificate) -or ($sig.SignerCertificate.Subject -notmatch 'CN=Python Software Foundation')) {
        throw "Python 安装包 Authenticode 校验失败（Status=$($sig.Status)）"
    }
    Write-Info "已核对 Python $PythonVersion 安装包 SHA256 与 Authenticode（$($sig.SignerCertificate.Subject)）"

    if (Test-Path -LiteralPath $PythonDir) {
        $existing = @(Get-ChildItem -LiteralPath $PythonDir -Force -ErrorAction SilentlyContinue)
        if ($existing.Count -gt 0) {
            throw "目标 Python 目录非空: $PythonDir；请清理该目录或使用新的 -InstallDir"
        }
    } else {
        New-Item -ItemType Directory -Force -Path $PythonDir | Out-Null
    }

    $argLine = (
        '/quiet InstallAllUsers=0 Include_pip=1 Include_test=0 Include_doc=0 ' +
        'Include_tcltk=0 Include_tools=0 Include_launcher=0 InstallLauncherAllUsers=0 ' +
        'AssociateFiles=0 Shortcuts=0 PrependPath=0 AppendPath=0 ' +
        ('TargetDir="{0}"' -f $PythonDir)
    )
    Write-Info "静默安装 Python $PythonVersion 到 $PythonDir"
    $proc = Start-Process -FilePath $installer -ArgumentList $argLine -Wait -PassThru
    if ($proc.ExitCode -ne 0) {
        throw "Python 静默安装失败（退出码 $($proc.ExitCode)）"
    }
    $bundledPython = Join-Path $PythonDir 'python.exe'
    $info = Get-PythonInfo -Exe $bundledPython
    if ($null -eq $info -or -not $info.Compatible) {
        throw "安装后未找到可用 Python: $bundledPython"
    }
    if ($info.Version -ne $PythonVersion) {
        throw "安装后 Python 版本不符（期望 $PythonVersion，实际 $($info.Version)）"
    }
    return $info
}

function Test-VcRuntimeInstalled {
    $keys = @(
        'HKLM:\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64',
        'HKLM:\SOFTWARE\WOW6432Node\Microsoft\VisualStudio\14.0\VC\Runtimes\x64'
    )
    foreach ($key in $keys) {
        if (Test-Path -LiteralPath $key) {
            $props = Get-ItemProperty -LiteralPath $key -ErrorAction SilentlyContinue
            if (($null -ne $props) -and ($props.PSObject.Properties.Name -contains 'Installed') -and ([int]$props.Installed -eq 1)) {
                return $true
            }
        }
    }
    return $false
}

function Ensure-VcRuntime([string]$TempDir) {
    if (Test-VcRuntimeInstalled) {
        Write-Info '已检测到 VC++ 2015-2022 x64 运行时（只读检测）'
        return $false
    }
    Write-Info '未检测到 VC++ 2015-2022 x64 运行时，准备安装 Microsoft 官方 vc_redist.x64.exe（会请求管理员权限/UAC）'
    $vcPath = Join-Path $TempDir 'vc_redist.x64.exe'
    Save-Download -Url $VcRedistUrl -Destination $vcPath
    $vcSig = Get-AuthenticodeSignature -LiteralPath $vcPath
    if (($vcSig.Status -ne 'Valid') -or ($null -eq $vcSig.SignerCertificate) -or ($vcSig.SignerCertificate.Subject -notmatch 'Microsoft Corporation')) {
        throw "VC++ 运行时分发包 Authenticode 校验失败（Status=$($vcSig.Status)）"
    }
    $vcHash = (Get-FileHash -LiteralPath $vcPath -Algorithm SHA256).Hash.ToLowerInvariant()
    Write-Info "VC++ 运行时分发包 Authenticode 已验证（Microsoft Corporation），SHA256=$vcHash"
    try {
        $proc = Start-Process -FilePath $vcPath -ArgumentList '/install /quiet /norestart' -Verb RunAs -Wait -PassThru
    } catch {
        throw "无法安装 VC++ 运行时（可能取消 UAC 或缺少管理员权限）: $($_.Exception.Message)"
    }
    if (@(0, 3010, 1638) -notcontains $proc.ExitCode) {
        throw "VC++ 运行时安装失败（退出码 $($proc.ExitCode)）"
    }
    if ($proc.ExitCode -eq 3010) {
        Write-Info 'VC++ 运行时安装返回 3010（需要重启后生效）；将继续做 import/hello 验证'
    }
    if (-not (Test-VcRuntimeInstalled)) {
        Write-Info '警告: 安装后暂未在注册表检测到 VC++ x64 运行时；若下面的 import/hello 失败，请重启后重跑本脚本'
    }
    return $true
}

function Resolve-SidecarSources {
    $names = @('jimeng_sidecar.py', 'gm_strategy_stub.py')
    $localOk = $true
    foreach ($name in $names) {
        if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot $name))) {
            $localOk = $false
        }
    }
    if ($localOk) {
        return $PSScriptRoot
    }
    $repoCandidate = Join-Path (Split-Path -Parent $PSScriptRoot) 'dragon_quant\sim_trade'
    $repoOk = $true
    foreach ($name in $names) {
        if (-not (Test-Path -LiteralPath (Join-Path $repoCandidate $name))) {
            $repoOk = $false
        }
    }
    if ($repoOk) {
        return $repoCandidate
    }
    throw '找不到 jimeng_sidecar.py / gm_strategy_stub.py；请使用完整解压的 sidecar ZIP 包运行本脚本'
}

function Invoke-Main {
    Assert-X64Windows
    $fullInstallDir = [System.IO.Path]::GetFullPath($InstallDir)
    if (Test-Path -LiteralPath $fullInstallDir) {
        if (-not (Test-Path -LiteralPath $fullInstallDir -PathType Container)) {
            throw "-InstallDir 不是目录: $fullInstallDir"
        }
    } else {
        New-Item -ItemType Directory -Force -Path $fullInstallDir | Out-Null
    }
    Write-Info "安装目录: $fullInstallDir"

    $sourceDir = Resolve-SidecarSources
    $pythonDir = Join-Path $fullInstallDir 'python'
    $bundledPython = Join-Path $pythonDir 'python.exe'

    $tempDir = Join-Path ([System.IO.Path]::GetTempPath()) ('dq-gm-sidecar-' + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Force -Path $tempDir | Out-Null
    try {
        $pythonInfo = Find-CompatiblePython -BundledPath $bundledPython
        if ($null -eq $pythonInfo) {
            Write-Info "未检测到兼容 Python（3.10-3.13 x64），将从 python.org 下载固定版本 $PythonVersion"
            $pythonInfo = Install-BundledPython -PythonDir $pythonDir -TempDir $tempDir
        }
        $vcReboot = Ensure-VcRuntime -TempDir $tempDir

        $installerFiles = @('jimeng_sidecar.py', 'gm_strategy_stub.py')
        foreach ($name in $installerFiles) {
            $src = Join-Path $sourceDir $name
            if (-not (Test-Path -LiteralPath $src)) {
                throw "缺少 sidecar 源文件: $src"
            }
            if ((Get-Item -LiteralPath $src).Length -le 0) {
                throw "sidecar 源文件为空: $src"
            }
            Copy-Item -LiteralPath $src -Destination (Join-Path $fullInstallDir $name) -Force
        }

        $venvDir = Join-Path $fullInstallDir '.venv'
        $venvPython = Join-Path $venvDir 'Scripts\python.exe'
        $venvOk = $false
        if (Test-Path -LiteralPath $venvPython) {
            $venvInfo = Get-PythonInfo -Exe $venvPython
            if ($null -ne $venvInfo -and $venvInfo.Compatible) {
                $venvOk = $true
            }
        }
        if (-not $venvOk) {
            if (Test-Path -LiteralPath $venvDir) {
                Write-Info '现有 .venv 不可用，重新创建独立虚拟环境'
                Remove-Item -LiteralPath $venvDir -Recurse -Force
            }
            $basePython = $pythonInfo.Executable
            if (-not (Test-Path -LiteralPath $basePython)) {
                $basePython = $bundledPython
            }
            Write-Info "创建独立虚拟环境: $venvDir（基于 $basePython）"
            & $basePython -m venv $venvDir
            if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $venvPython)) {
                throw "创建虚拟环境失败（退出码 $LASTEXITCODE）"
            }
        }

        $env:PIP_USER = '0'
        $env:PIP_DISABLE_PIP_VERSION_CHECK = '1'
        $env:PYTHONNOUSERSITE = '1'
        Write-Info "在独立 .venv 安装 gm==$GmVersion（禁止 --user，使用二进制 wheel）"
        & $venvPython -m pip install --no-input --disable-pip-version-check --only-binary=:all: --upgrade "gm==$GmVersion"
        if ($LASTEXITCODE -ne 0) {
            throw "安装 gm==$GmVersion 失败（退出码 $LASTEXITCODE）；未使用 --user，未修改系统 Python/PATH"
        }

        $launcherPath = Join-Path $fullInstallDir 'run-sidecar.cmd'
        $launcher = "@echo off`r`nsetlocal`r`nset `"PYTHONUTF8=1`"`r`n`"%~dp0.venv\Scripts\python.exe`" -X utf8 -u `"%~dp0jimeng_sidecar.py`" %*`r`nexit /b %ERRORLEVEL%`r`n"
        [System.IO.File]::WriteAllText($launcherPath, $launcher, [System.Text.Encoding]::ASCII)

        $sidecarPath = Join-Path $fullInstallDir 'jimeng_sidecar.py'
        $verifyPath = Join-Path $tempDir 'verify_sidecar.py'
        $verifyCode = @'
import importlib.metadata
import json
import subprocess
import sys

python = sys.executable
sidecar = sys.argv[1]
installed = importlib.metadata.version("gm")
if installed != "3.0.194":
    raise SystemExit(f"gm version mismatch: {installed!r}")
import gm  # noqa: F401
import gm.api  # noqa: F401

requests = [
    {"id": 1, "method": "hello", "params": {}},
    {"id": 2, "method": "shutdown", "params": {}},
]
payload = "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in requests)
proc = subprocess.run(
    [python, "-X", "utf8", "-u", sidecar],
    input=payload, text=True, encoding="utf-8", errors="strict",
    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90,
)
if proc.returncode != 0:
    sys.stderr.write(proc.stderr)
    raise SystemExit(f"sidecar exited {proc.returncode}")
lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
if len(lines) != 2:
    sys.stderr.write(proc.stderr)
    raise SystemExit(f"unexpected sidecar output lines: {len(lines)}")
hello, shutdown = lines
if hello.get("id") != 1 or not hello.get("ok"):
    raise SystemExit(f"hello failed: {hello!r}")
result = hello.get("result") or {}
if result.get("protocol") != 1 or result.get("sdk_available") is not True:
    raise SystemExit(f"hello invalid: {result!r}")
caps = result.get("capabilities") or []
for cap in ("simulation_evidence_v1", "trading_dates_v1", "configured_simulation_account_v1"):
    if cap not in caps:
        raise SystemExit(f"missing capability: {cap}")
if shutdown.get("id") != 2 or not shutdown.get("ok") or not (shutdown.get("result") or {}).get("stopped"):
    raise SystemExit(f"shutdown failed: {shutdown!r}")
print(f"sidecar hello ok: gm={installed} protocol={result.get('protocol')} caps={len(caps)}")
'@
        [System.IO.File]::WriteAllText($verifyPath, $verifyCode, (New-Object System.Text.UTF8Encoding($false)))
        Write-Info '执行独立 venv import/hello/shutdown 离线验证'
        $verifyOut = & $venvPython -X utf8 -u $verifyPath $sidecarPath
        if ($LASTEXITCODE -ne 0) {
            throw "sidecar 离线 import/hello 验证失败（退出码 $LASTEXITCODE）"
        }
        foreach ($line in @($verifyOut)) {
            Write-Host $line
        }

        Write-Info "安装完成：$fullInstallDir"
        Write-Info "Python（独立，未写 PATH）: $venvPython"
        Write-Info "启动器: $launcherPath"
        if ($vcReboot) {
            Write-Info '提醒: VC++ 运行时安装请求重启；如后续连接失败请重启 Windows 后重跑本脚本'
        }

        Write-Host ''
        Write-Host 'SSH 只读前置检查（本脚本不启用/修改 SSH、防火墙、authorized_keys 或网络配置）：'
        $sshd = Get-Service -Name sshd -ErrorAction SilentlyContinue
        if ($null -eq $sshd) {
            Write-Host '  - 未检测到 sshd 服务。需要另行获得授权后，由人工配置 Windows OpenSSH Server、用户公钥与所需防火墙/端口。'
        } elseif ($sshd.Status -ne 'Running') {
            Write-Host "  - 检测到 sshd 服务但状态为 $($sshd.Status)。请由人工配置/启动（本脚本不修改服务状态）。"
        } else {
            Write-Host '  - 检测到 sshd 服务正在运行（只读检测，未修改配置）。'
        }
        Write-Host '  - Mac 首次连接前，请人工核对 Windows 主机密钥指纹；连接参数必须包含 BatchMode=yes 与 StrictHostKeyChecking=yes。'
        Write-Host '  - 确认 Windows 本机可访问掘金终端 endpoint（推荐 127.0.0.1:7001；若保留旧 endpoint，需确保 Windows 侧可达）。'
        Write-Host '  - token 只经 SSH 加密 stdin 的 login JSON 传给 sidecar；不要写入命令行、环境变量或日志。'
        Write-Host ''
        $remoteCommand = 'cmd.exe /d /c call "' + $launcherPath + '"'
        $remoteForConfig = $remoteCommand.Replace('"', '\"')
        $sshCommand = 'ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 <user>@<windows-host> "' + $remoteForConfig + '"'
        Write-Host '建议的 Mac sidecar_cmd（将 <user>@<windows-host> 替换为已核验主机；整段用单引号传给 config set）：'
        Write-Host ("  dragon-quant sim-trade config set --sidecar-cmd '" + $sshCommand + "'")
    } finally {
        if (Test-Path -LiteralPath $tempDir) {
            try {
                Remove-Item -LiteralPath $tempDir -Recurse -Force -ErrorAction SilentlyContinue
            } catch {
            }
        }
    }
}

$exitCode = 0
try {
    Invoke-Main
} catch {
    Write-Host ("[错误] " + $_.Exception.Message) -ForegroundColor Red
    $exitCode = 1
}
exit $exitCode
