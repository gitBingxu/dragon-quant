"""策略冻结快照：内容哈希、原子发布、篡改检测、路径逃逸拒绝。"""

from __future__ import annotations

import pytest

from dragon_quant.workspace import config, main, snapshots


def _init(tmp_path):
    root = tmp_path / "ws"
    main.init_workspace(str(root))
    return root


def _publish(root, strategy_id="user:example_momentum", params=None):
    selection = main.resolve_selection(str(root), strategy_id)
    selection.parameters = params or selection.parameters
    return main.freeze_strategy(selection)


def test_publish_snapshot_records_files_and_params(tmp_path):
    root = _init(tmp_path)
    ref = _publish(root, params={"min_open_gap_pct": 1.0})
    assert ref["snapshot_id"]
    assert ref["workspace"].endswith("ws")
    assert ref["params"] == {"min_open_gap_pct": 1.0}
    assert "strategies/example_momentum/strategy.py" in ref["files"]
    assert ref["files"]["strategies/example_momentum/strategy.py"]
    manifest = snapshots.read_snapshot(config.load_workspace(root), ref["snapshot_id"])
    assert manifest["strategy_id"] == "user:example_momentum"


def test_helpers_change_produces_new_snapshot(tmp_path):
    root = _init(tmp_path)
    first = _publish(root)
    (root / "helpers" / "shared.py").write_text("VALUE = 1\n", encoding="utf-8")
    second = _publish(root)
    assert first["snapshot_id"] != second["snapshot_id"]
    (root / "helpers" / "shared.py").write_text("VALUE = 2\n", encoding="utf-8")
    third = _publish(root)
    assert third["snapshot_id"] != second["snapshot_id"]


def test_verify_detects_tampering(tmp_path):
    root = _init(tmp_path)
    ref = _publish(root)
    workspace = config.load_workspace(root)
    ok = snapshots.verify_snapshot(workspace, ref["snapshot_id"])
    assert ok["ok"] is True
    target = root / "snapshots" / ref["snapshot_id"] / "strategies" / "example_momentum" / "strategy.py"
    target.write_text("# tampered\n", encoding="utf-8")
    result = snapshots.verify_snapshot(workspace, ref["snapshot_id"])
    assert result["ok"] is False
    assert "strategies/example_momentum/strategy.py" in result["mismatched"]


def _set_account_defaults(root, value):
    import json
    descriptor = root / "strategies" / "example_momentum" / "strategy.json"
    data = json.loads(descriptor.read_text(encoding="utf-8"))
    data["account_defaults"] = value
    descriptor.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_account_defaults_change_creates_new_snapshot_and_keeps_old_readable(tmp_path):
    from dragon_quant.workspace import catalog

    root = _init(tmp_path)
    rel = "strategies/example_momentum/strategy.json"
    old = _publish(root)
    workspace = config.load_workspace(root)
    old_root = snapshots.snapshot_dir(workspace, old["snapshot_id"])
    old_descriptor = catalog.load_user_descriptor(old_root, rel)
    assert old_descriptor.valid is True
    assert old_descriptor.account_defaults == {}

    _set_account_defaults(root, {"max_daily_buys": 2})
    new = _publish(root)
    assert new["snapshot_id"] != old["snapshot_id"]
    assert new["files"][rel] != old["files"][rel]
    assert snapshots.verify_snapshot(workspace, old["snapshot_id"])["ok"] is True
    new_descriptor = catalog.load_user_descriptor(
        snapshots.snapshot_dir(workspace, new["snapshot_id"]), rel)
    assert new_descriptor.valid is True
    assert new_descriptor.account_defaults == {"max_daily_buys": 2}


def test_freeze_rejects_account_defaults_changed_after_selection(tmp_path):
    root = _init(tmp_path)
    selection = main.resolve_selection(str(root), "user:example_momentum")
    _set_account_defaults(root, {"max_daily_buys": 2})
    with pytest.raises(config.WorkspaceError) as exc:
        main.freeze_strategy(selection)
    assert "account_defaults" in str(exc.value)
    assert "冻结" in str(exc.value)


def test_existing_frozen_ref_rejects_account_defaults_mismatch(tmp_path):
    root = _init(tmp_path)
    stale_selection = main.resolve_selection(
        str(root), "user:example_momentum")
    _set_account_defaults(root, {"max_daily_buys": 2})
    fresh_selection = main.resolve_selection(
        str(root), "user:example_momentum")
    ref = main.freeze_strategy(fresh_selection)
    assert main.existing_frozen_ref(fresh_selection)["snapshot_id"] == ref["snapshot_id"]
    with pytest.raises(config.WorkspaceError) as exc:
        main.existing_frozen_ref(stale_selection)
    assert "account_defaults" in str(exc.value)


def test_snapshot_dir_rejects_traversal(tmp_path):
    root = _init(tmp_path)
    workspace = config.load_workspace(root)
    with pytest.raises(config.WorkspaceError):
        snapshots.snapshot_dir(workspace, "../escape")


def test_builtin_ref_is_toolkit_fingerprint():
    ref = snapshots.builtin_ref(strategy_id=config.BUILTIN_STRATEGY_ID,
                                params={"min_score": 50.0})
    assert ref["snapshot_id"].startswith("builtin:")
    assert ref["reproducibility"] == "toolkit_fingerprint"
    again = snapshots.builtin_ref(strategy_id=config.BUILTIN_STRATEGY_ID,
                                  params={"min_score": 50.0})
    assert again["snapshot_id"] == ref["snapshot_id"]
    changed = snapshots.builtin_ref(strategy_id=config.BUILTIN_STRATEGY_ID,
                                    params={"min_score": 60.0})
    assert changed["snapshot_id"] != ref["snapshot_id"]
