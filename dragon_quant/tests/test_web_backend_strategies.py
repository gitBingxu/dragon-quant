"""Web 策略端点：列表/当前/持久切换，冲突 409、非法 400、跨站拒绝。"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from dragon_quant.workspace import config
from dragon_quant.workspace import main as workspace_main
from web_ui.backend.app import create_app
from web_ui.backend.settings import DashboardSettings


def _client(tmp_path, **settings_kwargs):
    root = tmp_path / "ws"
    workspace_main.init_workspace(str(root))
    settings_kwargs.setdefault("workspace_writes_enabled", True)
    settings = DashboardSettings(workspace_path=str(root), **settings_kwargs)
    return TestClient(create_app(settings), base_url="http://localhost"), root


def test_list_and_current(tmp_path):
    client, root = _client(tmp_path)
    listing = client.get("/api/strategies")
    assert listing.status_code == 200
    data = listing.json()
    ids = [item["id"] for item in data["strategies"]]
    assert ids == ["builtin:bs_optimized",
                   "user:example_momentum", "user:example_meanrev"]
    assert data["current"] == "builtin:bs_optimized"
    # 页面展示的是有效参数值（默认值），不是 schema 本身。
    momentum = next(item for item in data["strategies"]
                    if item["id"] == "user:example_momentum")
    assert momentum["effective_parameters"]["min_open_gap_pct"] == 1.0
    # 参数 schema 原样返回给前端，携带可选的展示元数据。
    spec = momentum["parameters"]["min_open_gap_pct"]
    assert spec["label"] == "最小开盘涨幅"
    assert spec["unit"] == "%"
    assert isinstance(spec["help"], str) and spec["help"]
    builtin = next(item for item in data["strategies"]
                   if item["id"] == "builtin:bs_optimized")
    assert builtin["parameters"]["max_hold_days"]["label"] == "最大持有天数"
    assert builtin["parameters"]["take_profit_pct"]["help"]
    assert builtin["effective_parameters"]["require_rising_ma5"] is True

    current = client.get("/api/strategies/current")
    assert current.json()["strategy_id"] == "builtin:bs_optimized"


def test_list_uninitialized_workspace_falls_back_to_builtin_read_only(tmp_path):
    root = tmp_path / "not-initialized"
    client = TestClient(create_app(DashboardSettings(
        workspace_path=str(root), workspace_writes_enabled=False)),
        base_url="http://localhost")

    response = client.get("/api/strategies")

    assert response.status_code == 200
    data = response.json()
    assert data["workspace"] is None
    assert data["workspace_id"] is None
    assert data["revision"] is None
    assert data["current"] == "builtin:bs_optimized"
    assert [item["id"] for item in data["strategies"]] == ["builtin:bs_optimized"]
    builtin = data["strategies"][0]
    assert builtin["id"] == "builtin:bs_optimized"
    assert builtin["current"] is True

    current = client.get("/api/strategies/current")
    assert current.status_code == 200
    assert current.json() == {
        "workspace": None,
        "workspace_id": None,
        "revision": None,
        "strategy_id": "builtin:bs_optimized",
        "parameters": {},
    }


def test_list_corrupt_workspace_still_reports_error(tmp_path):
    root = tmp_path / "corrupt"
    root.mkdir()
    (root / "workspace.json").write_text("{broken", encoding="utf-8")
    client = TestClient(create_app(DashboardSettings(workspace_path=str(root))),
                        base_url="http://localhost")

    response = client.get("/api/strategies")

    assert response.status_code == 500
    assert "workspace.json 无法解析" in response.json()["error"]


def test_list_never_imports_user_code(tmp_path):
    client, root = _client(tmp_path)
    (root / "strategies" / "example_momentum" / "strategy.py").write_text(
        "raise RuntimeError('boom')\n", encoding="utf-8")
    assert client.get("/api/strategies").status_code == 200


def test_select_persists_and_cli_reads_same_state(tmp_path):
    client, root = _client(tmp_path)
    revision = client.get("/api/strategies").json()["revision"]
    response = client.post("/api/strategies/selection",
                           json={"strategy_id": "user:example_meanrev",
                                 "expected_revision": revision})
    assert response.status_code == 200, response.text
    assert response.json()["current"] == "user:example_meanrev"
    # CLI 侧读同一保存状态
    assert workspace_main.current_selection(str(root))["strategy_id"] == "user:example_meanrev"


def test_selection_revision_conflict_is_409(tmp_path):
    client, root = _client(tmp_path)
    revision = client.get("/api/strategies").json()["revision"]
    response = client.post("/api/strategies/selection",
                           json={"strategy_id": "user:example_meanrev",
                                 "expected_revision": revision + 9})
    assert response.status_code == 409
    assert "revision" in response.json()["error"]


def test_unknown_strategy_is_400(tmp_path):
    client, root = _client(tmp_path)
    response = client.post("/api/strategies/selection",
                           json={"strategy_id": "user:nope"})
    assert response.status_code == 400
    assert "未知策略" in response.json()["error"]


def test_retired_builtin_selection_is_400_with_replacement(tmp_path):
    client, root = _client(tmp_path)
    for retired in ("builtin:dragon_pullback_daily", "dragon_pullback_daily"):
        response = client.post("/api/strategies/selection",
                               json={"strategy_id": retired})
        assert response.status_code == 400
        assert "退役" in response.json()["error"]
        assert "builtin:bs_optimized" in response.json()["error"]
    assert workspace_main.current_selection(str(root))["strategy_id"] == \
        config.BUILTIN_STRATEGY_ID


def test_account_run_without_strategy_or_workspace_uses_sole_builtin_default(tmp_path):
    from web_ui.backend.deps import account_repository, run_account_backtest

    captured = {}

    class _Account:
        def get_review_account_run(self, run_id):
            return {"id": run_id}

    def sentinel(**kwargs):
        captured.update(kwargs)
        return {"run_id": 9}

    app = create_app(DashboardSettings(workspace_path=str(tmp_path / "missing")))
    app.dependency_overrides[run_account_backtest] = lambda: sentinel
    app.dependency_overrides[account_repository] = lambda: _Account()
    client = TestClient(app, base_url="http://localhost")
    body = {"date_from": "2026-11-02", "date_to": "2026-11-06"}
    response = client.post("/api/account/runs", json=body)
    assert response.status_code == 201, response.text
    assert captured["strategy_name"] == "builtin:bs_optimized"
    assert "selection" not in captured  # 无选择 → service 默认唯一内建 profile

    retired = client.post("/api/account/runs",
                          json={**body, "strategy_id": "builtin:dragon_pullback_daily"})
    assert retired.status_code == 400
    assert "退役" in retired.json()["error"]

    # 旧 payload 裸名兼容映射到唯一内建；显式退役 canonical 旧 ID 仍拒绝。
    bare = client.post("/api/account/runs",
                       json={**body, "strategy_name": "dragon_pullback_daily"})
    assert bare.status_code == 201, bare.text
    assert captured["strategy_name"] == "builtin:bs_optimized"
    retired_name = client.post(
        "/api/account/runs",
        json={**body, "strategy_name": "builtin:dragon_pullback_daily"})
    assert retired_name.status_code == 400
    assert "退役" in retired_name.json()["error"]


def test_cross_site_origin_rejected(tmp_path):
    client, root = _client(tmp_path)
    response = client.post("/api/strategies/selection",
                           json={"strategy_id": "user:example_meanrev"},
                           headers={"Origin": "http://evil.example"})
    assert response.status_code == 400


def test_writes_disabled_returns_403(tmp_path):
    client, root = _client(tmp_path, workspace_writes_enabled=False)
    response = client.post("/api/strategies/selection",
                           json={"strategy_id": "user:example_meanrev"})
    assert response.status_code == 403


def test_account_run_gate_blocks_user_strategy_when_disabled_or_cross_site(tmp_path):
    from web_ui.backend.deps import run_account_backtest

    root = tmp_path / "ws"
    workspace_main.init_workspace(str(root))
    calls: list[str] = []

    def sentinel(**kwargs):
        calls.append("entered")
        raise ValueError("sentinel")

    app = create_app(DashboardSettings(workspace_path=str(root),
                                       workspace_writes_enabled=False))
    app.dependency_overrides[run_account_backtest] = lambda: sentinel
    client = TestClient(app, base_url="http://localhost")
    body = {"strategy_id": "user:example_momentum", "date_from": "2026-11-01",
            "date_to": "2026-11-10"}
    evil = client.post("/api/account/runs", json=body,
                       headers={"Origin": "http://evil.example"})
    assert evil.status_code == 400
    assert calls == []
    disabled = client.post("/api/account/runs", json=body)
    assert disabled.status_code == 400
    assert "未启用" in disabled.json()["error"]
    assert calls == []


HTTP_STRATEGY = '''
import os
from pathlib import Path

Path({marker!r}).write_text(str(os.getpid()))
from dragon_quant.strategy_sdk import StrategyIntent


class Threshold:
    def __init__(self, params):
        params = dict(params or {{}})
        self.threshold = float(params.get("min_open_gap_pct", 1.0))

    def evaluate_entry(self, ctx):
        row = ctx.row
        if not row or ctx.phase != "open":
            return None
        gap = row.get("open_gap_pct")
        if gap is None or gap < self.threshold:
            return None
        return StrategyIntent(action="buy", reason_code="http_threshold_buy",
                              priority=100, position_pct=50.0,
                              evidence={{"open_gap_pct": gap, "pid": os.getpid(),
                                        "factors": sorted(ctx.factors)}})

    def evaluate_exit(self, ctx):
        if ctx.phase != "late" or not ctx.position:
            return None
        return StrategyIntent(action="sell", reason_code="http_same_day_exit",
                              priority=100, exit_fraction=1.0)


def create_strategy(params):
    return Threshold(params)
'''


def _account_fixture(tmp_path, monkeypatch, *, account_defaults=None):
    """真实 HTTP 账户路径的离线数据层：合成日K + 候选池 + 因子值（不 mock 撮合/运行时）。"""
    from datetime import date, timedelta

    from dragon_quant.infra.models import KBar
    from dragon_quant.review_account import service as service_mod
    from dragon_quant.review_account import simulator as simulator_mod
    from dragon_quant.review_account.market import at
    from dragon_quant.strategy_sdk import FACTOR_STATUS_OK, FactorValue

    root = tmp_path / "ws"
    workspace_main.init_workspace(str(root))
    strategy_pid = tmp_path / "strategy-pid"
    factor_pid = tmp_path / "factor-pid"
    (root / "strategies" / "example_momentum" / "strategy.py").write_text(
        HTTP_STRATEGY.format(marker=str(strategy_pid)), encoding="utf-8")
    descriptor = root / "strategies" / "example_momentum" / "strategy.json"
    meta = json.loads(descriptor.read_text(encoding="utf-8"))
    meta["parameters"]["min_open_gap_pct"] = {
        "type": "number", "default": 1.0, "min": 0.0, "max": 100.0}
    meta["required_factors"] = ["x"]
    if account_defaults is not None:
        meta["account_defaults"] = account_defaults
    descriptor.write_text(json.dumps(meta), encoding="utf-8")
    (root / "factors" / "custom.py").write_text(
        "import os\nfrom pathlib import Path\n"
        f"Path({str(factor_pid)!r}).write_text(str(os.getpid()))\n"
        "SPECS=[FactorSpec(name='x', label='x', frequency='1d', "
        "source='computed', compute=None, impl_key='x')]\n", encoding="utf-8")
    cfg = config.load_workspace(root)
    cfg.factors = ["factors/custom.py"]
    config.write_workspace(cfg)

    days, day = [], date(2026, 9, 1)
    while len(days) < 45:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day += timedelta(days=1)
    window = [d for d in days if "2026-11-02" <= d <= "2026-11-06"]
    series, price = {}, 10.0
    for day_text in days:
        open_px = round(price * 1.05, 2)
        close = round(open_px * 1.01, 2)
        series[day_text] = KBar(
            at(day_text, "15:00"), 1_000_000, open_px,
            round(max(open_px, close) * 1.01, 2),
            round(min(open_px, close) * 0.99, 2), close, 0, 5.0, 1.0,
            10_000_000)
        price = close

    class OfflineMarket:
        def __init__(self, provider=None, cache=None, offline=False):
            self._series = series

        def calendar(self, start, end, include_today=False):
            return [d for d in days if start <= d <= end]

        def daily(self, code, start, refresh=False):
            return [self._series[d] for d in days]

        def try_intraday(self, code, day, until=None):
            return None

        def intraday(self, code, day, until=None):
            from dragon_quant.review_account.market import DataCoverageError
            raise DataCoverageError("offline fixture has no intraday")

    candidate = {"code": "600001", "name": "样本", "rank": 1,
                 "composite_score": 80, "is_true_dragon": True,
                 "trade_date": window[0]}

    class _Reader:
        def __init__(self, names):
            self.names = list(names)

        def values_for(self, **kwargs):
            return {name: FactorValue(name=name, value=1.0,
                                      status=FACTOR_STATUS_OK)
                    for name in self.names}

    monkeypatch.setattr(simulator_mod, "MarketData", OfflineMarket)
    monkeypatch.setattr(simulator_mod, "candidate_loader",
                        lambda source: (lambda day, **kw: [dict(candidate)]))
    monkeypatch.setattr(simulator_mod, "load_market_sentiment",
                        lambda *args, **kwargs: None)
    monkeypatch.setattr(service_mod, "_factor_reader_factory",
                        lambda names, versions: _Reader(names))
    return root, window, strategy_pid, factor_pid


def test_http_account_run_executes_user_strategy_and_factor_off_parent(tmp_path,
                                                                     monkeypatch):
    """D4：真实 HTTP 账户入口 + 离线数据层，用户策略在 worker、因子父进程不导入。"""
    import os
    from types import SimpleNamespace

    from dragon_quant.commands import dashboard

    root, window, strategy_pid, factor_pid = _account_fixture(tmp_path, monkeypatch)
    body = {"strategy_id": "user:example_momentum",
            "date_from": window[0], "date_to": window[-1]}

    # 1) 门禁：未启用本地写 → 完全不执行用户代码。
    disabled = TestClient(create_app(DashboardSettings(
        workspace_path=str(root), workspace_writes_enabled=False)),
        base_url="http://localhost")
    blocked = disabled.post("/api/account/runs", json=body)
    assert blocked.status_code == 400
    assert "未启用" in blocked.json()["error"]
    assert not strategy_pid.exists() and not factor_pid.exists()

    # 2) 跨站 Origin 同样在用户代码之前拒绝。
    monkeypatch.delenv("DQ_DASHBOARD_WORKSPACE_WRITES", raising=False)
    cli_default_writes = dashboard._resolve_workspace_writes(SimpleNamespace())
    assert cli_default_writes is True
    client = TestClient(create_app(DashboardSettings(
        workspace_path=str(root),
        workspace_writes_enabled=cli_default_writes)),
        base_url="http://localhost")
    evil = client.post("/api/account/runs", json=body,
                       headers={"Origin": "http://evil.example"})
    assert evil.status_code == 400
    assert not strategy_pid.exists() and not factor_pid.exists()

    # 3) 真实账户创建路径：不 override run_account_backtest，真实撮合与运行时。
    response = client.post("/api/account/runs", json=body)
    assert response.status_code == 201, response.text
    run = response.json()["data"]
    assert run["trade_count"] > 0
    ref = run["run_meta"]["strategy_ref"]
    assert ref["strategy_id"] == "user:example_momentum"
    assert ref["snapshot_id"] and ref["params_hash"]
    # 策略模块/工厂/eval 都在 worker 子进程（PID 与 HTTP 父进程不同）。
    assert strategy_pid.exists()
    strategy_process = int(strategy_pid.read_text())
    assert strategy_process != os.getpid()
    # 因子模块的顶层代码从未执行（父进程与 worker 都不 import 用户因子）。
    assert not factor_pid.exists()


def test_http_account_run_uses_account_defaults_and_explicit_override(
        tmp_path, monkeypatch):
    """真实隔离 Web 创建：普通表单仅给策略生效 2；显式 strategy_params=1 覆盖。"""
    root, window, strategy_pid, _factor_pid = _account_fixture(
        tmp_path, monkeypatch, account_defaults={"max_daily_buys": 2})
    client = TestClient(create_app(DashboardSettings(
        workspace_path=str(root), workspace_writes_enabled=True)),
        base_url="http://localhost")
    ordinary = {
        "strategy_id": "user:example_momentum",
        "date_from": window[0],
        "date_to": window[-1],
    }
    assert "strategy_params" not in ordinary

    response = client.post("/api/account/runs", json=ordinary)
    assert response.status_code == 201, response.text
    run_default = response.json()["data"]
    assert run_default["strategy_params"]["max_daily_buys"] == 2
    assert strategy_pid.exists()

    explicit = {**ordinary, "strategy_params": {"max_daily_buys": 1}}
    response = client.post("/api/account/runs", json=explicit)
    assert response.status_code == 201, response.text
    run_explicit = response.json()["data"]
    assert run_explicit["strategy_params"]["max_daily_buys"] == 1

    invalid = {**ordinary, "strategy_params": {"max_daily_buys": 0}}
    response = client.post("/api/account/runs", json=invalid)
    assert response.status_code == 400, response.text
    assert "max_daily_buys" in response.json()["error"]


class _IncrementalAccount:
    def __init__(self):
        self.calls: list[int] = []
        self.runs = {
            1: {"id": 1, "date_from": "2026-11-03", "date_to": "2026-11-04",
                "run_meta": {"strategy_ref": {
                    "strategy_id": "user:example_momentum"}}},
            2: {"id": 2, "date_from": "2026-11-03", "date_to": "2026-11-04",
                "run_meta": {"strategy_ref": {
                    "strategy_id": "builtin:bs_optimized"}}},
            3: {"id": 3, "date_from": "2026-11-03", "date_to": "2026-11-04",
                "run_meta": {}},
            4: {"id": 4, "date_from": "2026-11-03", "date_to": "2026-11-04",
                "run_meta": {"strategy_ref": {"strategy_id": 123}}},
            7: {"id": 7, "date_from": "2026-11-03", "date_to": "2026-11-05",
                "run_meta": {}},
        }

    def get_review_account_run(self, run_id):
        self.calls.append(run_id)
        run = self.runs.get(run_id)
        return dict(run) if run is not None else None


def _incremental_app(account, run_incremental, *, writes):
    from web_ui.backend.deps import (
        account_repository,
        run_incremental_account_backtest,
    )

    app = create_app(DashboardSettings(workspace_writes_enabled=writes))
    app.dependency_overrides[account_repository] = lambda: account
    app.dependency_overrides[run_incremental_account_backtest] = (
        lambda: run_incremental)
    return TestClient(app, base_url="http://localhost")


def test_incremental_user_strategy_gate_enabled_disabled_and_cross_site():
    account = _IncrementalAccount()
    calls: list[tuple[int, bool]] = []

    def fake_incremental(run_id, *, verbose=True):
        calls.append((run_id, verbose))
        return {"run_id": 7}

    enabled = _incremental_app(account, fake_incremental, writes=True)
    ok = enabled.post("/api/account/runs/incremental", json={"run_id": 1})
    assert ok.status_code == 201, ok.text
    assert ok.json()["run_id"] == 7
    assert calls == [(1, False)]

    evil = enabled.post("/api/account/runs/incremental", json={"run_id": 1},
                        headers={"Origin": "http://evil.example"})
    assert evil.status_code == 400
    assert "跨站" in evil.json()["error"]
    assert calls == [(1, False)]
    # Origin 拒绝先于基准读取与执行。
    assert account.calls == [1, 7]

    disabled_account = _IncrementalAccount()
    disabled_calls: list[int] = []

    def disabled_incremental(run_id, *, verbose=True):
        disabled_calls.append(run_id)
        return {"run_id": 7}

    disabled = _incremental_app(disabled_account, disabled_incremental,
                                writes=False)
    blocked = disabled.post("/api/account/runs/incremental",
                            json={"run_id": 1})
    assert blocked.status_code == 400
    error = blocked.json()["error"]
    assert "未启用" in error
    assert "默认开启" in error
    assert "--no-workspace-writes" in error
    assert "DQ_DASHBOARD_WORKSPACE_WRITES=0" in error
    assert disabled_calls == []
    assert disabled_account.calls == [1]  # 只读了基准，未调用续算服务

    # 显式关闭不阻断内建续算，锁在拒绝后已释放。
    builtin = disabled.post("/api/account/runs/incremental",
                            json={"run_id": 2})
    assert builtin.status_code == 201, builtin.text
    assert disabled_calls == [2]


def test_incremental_missing_or_invalid_ref_still_reaches_service():
    account = _IncrementalAccount()

    def reject_missing_ref(run_id, *, verbose=True):
        raise ValueError("基准记录缺少可证明的策略版本（无 strategy_ref）")

    disabled = _incremental_app(account, reject_missing_ref, writes=False)
    missing = disabled.post("/api/account/runs/incremental",
                            json={"run_id": 3})
    assert missing.status_code == 400
    assert "strategy_ref" in missing.json()["error"]
    assert account.calls == [3]

    invalid_ref = disabled.post("/api/account/runs/incremental",
                                json={"run_id": 4})
    assert invalid_ref.status_code == 400
    assert "strategy_ref" in invalid_ref.json()["error"]
    assert account.calls == [3, 4]

    # 既有参数错误 / 缺失基准语义保持不变。
    assert disabled.post("/api/account/runs/incremental",
                         json={}).json() == {"error": "missing run_id"}
    assert disabled.post("/api/account/runs/incremental",
                         json={"run_id": 999}).json() == {"error": "run not found"}


def test_account_run_use_market_cache_payload_contract_and_lock(tmp_path):
    """KR2：仅 JSON true 传 use_market_cache；false/省略不新增 kwargs；非 bool 400。"""
    from web_ui.backend.deps import account_repository, run_account_backtest
    from web_ui.backend.routers.account import _account_run_lock

    captured = []

    class _Account:
        def get_review_account_run(self, run_id):
            return {"id": run_id}

    def sentinel(**kwargs):
        captured.append(kwargs)
        return {"run_id": 9}

    app = create_app(DashboardSettings(workspace_path=str(tmp_path / "missing")))
    app.dependency_overrides[run_account_backtest] = lambda: sentinel
    app.dependency_overrides[account_repository] = lambda: _Account()
    client = TestClient(app, base_url="http://localhost")
    body = {"date_from": "2026-11-02", "date_to": "2026-11-06"}

    # true：显式透传布尔 True；既有策略注入仍保留。
    response = client.post("/api/account/runs",
                           json={**body, "use_market_cache": True,
                                 "strategy_name": "dragon_pullback_daily"})
    assert response.status_code == 201, response.text
    assert captured[-1].get("use_market_cache") is True
    assert captured[-1]["strategy_name"] == "builtin:bs_optimized"

    # false / 省略：走普通路径且不向注入调用方新增 kwargs。
    for payload in ({**body, "use_market_cache": False}, body):
        response = client.post("/api/account/runs", json=payload)
        assert response.status_code == 201, response.text
        assert "use_market_cache" not in captured[-1]

    # 非 bool（字符串/数字/null/数组/对象）→ 400，不进入服务。
    count = len(captured)
    for bad in ("true", 1, 0, 1.0, None, [], ["true"], {}):
        response = client.post("/api/account/runs",
                               json={**body, "use_market_cache": bad})
        assert response.status_code == 400, (bad, response.text)
        assert "use_market_cache" in response.json()["error"]
    assert len(captured) == count

    # 单飞锁与跨站校验保持不变。
    with _account_run_lock:
        locked = client.post("/api/account/runs",
                             json={**body, "use_market_cache": True})
        assert locked.status_code == 409
        assert locked.json() == {"error": "account run already in progress"}
    evil = client.post("/api/account/runs",
                       json={**body, "use_market_cache": True},
                       headers={"Origin": "http://evil.example"})
    assert evil.status_code == 400
    assert len(captured) == count
