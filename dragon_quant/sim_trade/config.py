"""模拟交易账户配置：``<DQ_DATA_DIR>/secrets/sim_trade.json``（POSIX 0600）。

与 ``infra.assets.sync.credentials`` 同一 secrets 约定：文件不进仓库、不写日志/DB；
读取顺序 CLI flag > 环境变量（``DQ_JIMENG_*``）> 配置文件 > 默认值；token 永不
完整回显。导入期零 I/O，仅 ``save_config`` / ``clear_config`` 才触碰文件系统。
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from dragon_quant.infra.storage import paths

FIELDS = ("account_id", "token", "strategy_id", "endpoint", "sidecar_cmd")
REQUIRED_FOR_RUN = ("account_id", "token", "strategy_id", "endpoint")
BINDING_FIELD = "simulation_binding"
BINDING_KEYS = ("account_id", "strategy_id", "endpoint")

ENV_MAP = {
    "account_id": "DQ_JIMENG_ACCOUNT_ID",
    "token": "DQ_JIMENG_TOKEN",
    "strategy_id": "DQ_JIMENG_STRATEGY_ID",
    "endpoint": "DQ_JIMENG_ENDPOINT",
    "sidecar_cmd": "DQ_JIMENG_SIDECAR_CMD",
}

_ENDPOINT_RE = re.compile(r"^[A-Za-z0-9._\-]+:\d{1,5}$")


class SimConfigError(ValueError):
    """配置缺失/非法/权限过宽（统一中文文案，CLI 捕获后 stderr + exit 1）。"""


@dataclass(frozen=True)
class SimAccountConfig:
    account_id: str = ""
    token: str = field(default="", repr=False)
    strategy_id: str = ""
    endpoint: str = ""
    sidecar_cmd: str = ""
    simulation_binding: dict = field(default_factory=dict, repr=False, compare=False)
    simulation_account_confirmed: bool = False
    sources: dict = field(default_factory=dict, repr=False, compare=False)

    def masked_token(self) -> str:
        if not self.token:
            return ""
        if len(self.token) <= 4:
            return "****"
        return "****" + self.token[-4:]

    def public_dict(self) -> dict:
        binding = self.simulation_binding if isinstance(
            self.simulation_binding, dict) else {}
        return {
            "account_id": self.account_id,
            "strategy_id": self.strategy_id,
            "endpoint": self.endpoint,
            "sidecar_cmd": self.sidecar_cmd,
            "token_set": bool(self.token),
            "token_mask": self.masked_token(),
            "simulation_account_confirmed": bool(
                self.simulation_account_confirmed),
            "simulation_authorization": (
                "confirmed_config"
                if self.simulation_account_confirmed else ""),
            "simulation_binding": {
                **{key: str(binding.get(key) or "") for key in BINDING_KEYS},
                "confirmed": bool(self.simulation_account_confirmed),
                "stored": bool(binding),
            },
        }


def config_path() -> Path:
    """配置文件路径（DQ_DATA_DIR 覆盖在每进程导入 paths 时解析）。"""
    return paths.DATA_DIR / "secrets" / "sim_trade.json"


def _check_permissions(path: Path) -> None:
    if os.name != "posix":
        return
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise SimConfigError(
            f"配置文件权限过宽（{oct(mode)}），请执行 chmod 600 {path}")


def _read_raw_file(path: Path) -> dict:
    if not path.exists():
        return {}
    _check_permissions(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SimConfigError(f"无法读取模拟账户配置 {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise SimConfigError("模拟账户配置文件顶层必须是 JSON 对象")
    return data


def _extract_fields(data: dict) -> dict:
    out = {}
    for key in FIELDS:
        value = data.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            raise SimConfigError(f"模拟账户配置字段 {key} 必须是字符串")
        out[key] = value
    return out


def _extract_binding(data: dict) -> dict | None:
    """读取本地仿真账户确认绑定；任何非精确结构一律视为未确认/无绑定。"""
    raw = data.get(BINDING_FIELD)
    if not isinstance(raw, dict) or not raw:
        return None
    if set(raw.keys()) != {*BINDING_KEYS, "confirmed"}:
        return None
    if raw.get("confirmed") is not True:
        return None
    out = {}
    for key in BINDING_KEYS:
        value = raw.get(key)
        if not isinstance(value, str) or not value.strip():
            return None
        out[key] = value.strip()
    if not _ENDPOINT_RE.match(out["endpoint"]):
        return None
    return {**out, "confirmed": True}


def _effective_binding(binding: dict | None, values: Mapping[str, str]) -> bool:
    if not isinstance(binding, dict):
        return False
    for key in BINDING_KEYS:
        if not str(values.get(key) or "").strip():
            return False
        if str(binding.get(key) or "") != str(values.get(key) or ""):
            return False
    return True


def load_config(*, env: Mapping[str, str] | None = None,
                overrides: Mapping[str, str | None] | None = None,
                path: str | Path | None = None) -> SimAccountConfig:
    """解析生效配置与每个字段的来源（flag/env/file/default）。"""
    env_map: Mapping[str, str] = os.environ if env is None else env
    file_path = Path(path) if path is not None else config_path()
    raw_data = _read_raw_file(file_path)
    raw = _extract_fields(raw_data)
    stored_binding = _extract_binding(raw_data)
    values = {key: raw.get(key, "") for key in FIELDS}
    sources = {key: ("file" if raw.get(key) else "default") for key in FIELDS}

    for key, env_name in ENV_MAP.items():
        env_value = env_map.get(env_name)
        if env_value is not None and str(env_value).strip() != "":
            values[key] = str(env_value).strip()
            sources[key] = "env"
    for key in FIELDS:
        if overrides is None:
            continue
        override = overrides.get(key)
        if override is not None and str(override).strip() != "":
            values[key] = str(override).strip()
            sources[key] = "flag"
    confirmed = _effective_binding(stored_binding, values)
    return SimAccountConfig(
        account_id=values["account_id"], token=values["token"],
        strategy_id=values["strategy_id"], endpoint=values["endpoint"],
        sidecar_cmd=values["sidecar_cmd"],
        simulation_binding=dict(stored_binding) if stored_binding else {},
        simulation_account_confirmed=confirmed, sources=sources)


def validate_for_run(cfg: SimAccountConfig) -> None:
    """非 dry-run 运行前校验必填字段与 endpoint 格式。"""
    missing = [key for key in REQUIRED_FOR_RUN if not getattr(cfg, key)]
    if missing:
        raise SimConfigError(
            "缺少模拟账户配置：" + "、".join(missing) +
            "；请先运行 `dragon-quant sim-trade config set "
            "--account-id ... --token-stdin --strategy-id ... --endpoint HOST:PORT`")
    if not _ENDPOINT_RE.match(cfg.endpoint):
        raise SimConfigError(
            f"endpoint 格式应为 HOST:PORT（如 192.168.9.128:7001），当前: {cfg.endpoint!r}")


def _config_lock_root(file_path: Path) -> Path:
    """配置锁根：默认 DATA_DIR（secrets 的父目录）；显式测试路径用其父目录。"""
    parent = Path(file_path).expanduser().parent
    if parent.name == "secrets":
        return parent.parent
    return parent


def save_config(updates: Mapping[str, str | None], *,
                path: str | Path | None = None,
                confirm_simulation_account: bool = False
                ) -> tuple[Path, dict]:
    """局部更新并原子写入（POSIX 0600）。只覆盖传入的非 None 字段。

    读旧文件 → 合并 → 临时文件 + ``os.replace`` 全程持 ``config`` 资源锁，
    避免并发 set 互相覆盖丢失更新。绑定字段（账户/策略/终端）变化且未在同一
    次写入显式确认时，原子清除仿真账户确认绑定。
    """
    from dragon_quant.infra.storage.resource_locks import resource_lock

    file_path = Path(path) if path is not None else config_path()
    with resource_lock("config", "global", root=_config_lock_root(file_path)):
        return _save_config_locked(
            updates, file_path=file_path,
            confirm_simulation_account=bool(confirm_simulation_account))


def _save_config_locked(updates: Mapping[str, str | None], *,
                        file_path: Path,
                        confirm_simulation_account: bool = False
                        ) -> tuple[Path, dict]:
    raw_data = _read_raw_file(file_path)
    existing = _extract_fields(raw_data)
    old_binding = _extract_binding(raw_data)
    merged = dict(existing)
    for key in FIELDS:
        if key not in updates or updates[key] is None:
            continue
        value = str(updates[key]).strip()
        if not value:
            raise SimConfigError(f"{key} 不能为空")
        if key == "endpoint" and not _ENDPOINT_RE.match(value):
            raise SimConfigError(
                f"endpoint 格式应为 HOST:PORT（如 192.168.9.128:7001），当前: {value!r}")
        merged[key] = value
    if not merged and not confirm_simulation_account:
        raise SimConfigError("没有提供任何配置字段（可用: " + ", ".join(FIELDS) + "）")
    if not merged:
        raise SimConfigError(
            "没有可确认的模拟账户配置：请先设置 account_id/token/strategy_id/endpoint")
    tuple_changed = any(
        str(merged.get(key) or "") != str(existing.get(key) or "")
        for key in BINDING_KEYS)
    binding = None
    if confirm_simulation_account:
        missing = [key for key in BINDING_KEYS
                   if not str(merged.get(key) or "").strip()]
        if missing:
            raise SimConfigError(
                "确认仿真账户需要完整配置：" + "、".join(missing))
        endpoint = str(merged.get("endpoint") or "")
        if not _ENDPOINT_RE.match(endpoint):
            raise SimConfigError(
                f"endpoint 格式应为 HOST:PORT（如 192.168.9.128:7001），当前: {endpoint!r}")
        binding = {"confirmed": True,
                   **{key: str(merged[key]).strip() for key in BINDING_KEYS}}
    elif not tuple_changed:
        if old_binding and _effective_binding(old_binding, merged):
            binding = old_binding
    file_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if os.name == "posix":
            os.chmod(file_path.parent, 0o700)
    except OSError:
        pass
    payload = {key: merged[key] for key in FIELDS if key in merged}
    if binding is not None:
        payload[BINDING_FIELD] = binding
    fd, tmp_name = tempfile.mkstemp(prefix=".sim_trade.", dir=str(file_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        if os.name == "posix":
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, file_path)
        if os.name == "posix":
            os.chmod(file_path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return file_path, payload


def clear_config(*, path: str | Path | None = None) -> dict:
    """删除配置文件（不存在也返回 ok=True）；不动数据库与其它文件。

    与 set 共用 ``config`` 资源锁（读取/合并/原子替换/清除互斥）。
    """
    from dragon_quant.infra.storage.resource_locks import resource_lock

    file_path = Path(path) if path is not None else config_path()
    with resource_lock("config", "global", root=_config_lock_root(file_path)):
        removed = False
        if file_path.exists():
            file_path.unlink()
            removed = True
        return {"ok": True, "path": str(file_path), "removed": removed}


def load_account_identity(*, env: Mapping[str, str] | None = None,
                          path: str | Path | None = None) -> str:
    """只解析生效 account_id（保持 env > file 优先级与安全权限检查）。

    不校验/转换 token 或其他非秘密字段，也不返回凭证；供 status/stop 默认账户解析。
    配置文件权限仍安全校验，JSON 顶层必须为对象。
    """
    env_map: Mapping[str, str] = os.environ if env is None else env
    file_path = Path(path) if path is not None else config_path()
    file_account = ""
    if file_path.exists():
        _check_permissions(file_path)
        try:
            data = json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SimConfigError(
                f"无法读取模拟账户配置 {file_path}: {exc}") from exc
        if not isinstance(data, dict):
            raise SimConfigError("模拟账户配置文件顶层必须是 JSON 对象")
        value = data.get("account_id")
        if value is not None:
            if not isinstance(value, str):
                raise SimConfigError("模拟账户配置字段 account_id 必须是字符串")
            file_account = value.strip()
    env_value = env_map.get(ENV_MAP["account_id"])
    if env_value is not None and str(env_value).strip() != "":
        return str(env_value).strip()
    return file_account


def show_config(*, env: Mapping[str, str] | None = None,
                overrides: Mapping[str, str | None] | None = None,
                path: str | Path | None = None) -> dict:
    file_path = Path(path) if path is not None else config_path()
    cfg = load_config(env=env, overrides=overrides, path=file_path)
    payload = {
        "ok": True,
        "path": str(file_path),
        "exists": file_path.exists(),
        "sources": dict(cfg.sources),
    }
    payload.update(cfg.public_dict())
    return payload
