import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  createAccountExperiment,
  fetchAccountExperiments,
  type AccountExperiment,
} from "../../api/account";
import { IconAlert } from "../../components/icons-extra";
import { Badge } from "../../components/Badge";
import { CollapsibleSection } from "../../components/CollapsibleSection";
import { EmptyState } from "../../components/EmptyState";
import { Section } from "../../components/Section";
import { fmtPct, fmtPoints, pnlClass } from "../../lib/format";
import {
  buildExperimentReportView,
  type PhaseMetrics,
  type VariantReportRow,
} from "../../lib/experimentView";
import { fetchBsOverview } from "../../api/bs";

const STATUS_LABELS: Record<string, string> = {
  evaluated: "已评估",
  ok: "正常",
  insufficient_data: "数据不足",
  insufficient_evidence: "证据不足",
  no_change: "与基线相同",
  no_holdout: "无测试期",
  unknown: "未知",
};

function statusTone(status?: string): "normal" | "warning" | "muted" | "neutral" {
  if (status === "evaluated" || status === "ok") return "normal";
  if (status === "insufficient_data" || status === "insufficient_evidence") {
    return "warning";
  }
  if (status === "no_change") return "neutral";
  return "muted";
}

function PhaseTable({
  phase,
  title,
  description,
  rows,
  read,
}: {
  phase: "validation" | "test" | "stress";
  title: string;
  description: string;
  rows: VariantReportRow[];
  read: (row: VariantReportRow) => PhaseMetrics;
}) {
  return (
    <div className="grid gap-1.5" data-phase={phase}>
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h3 className="text-body font-semibold text-ink">{title}</h3>
        <span className="text-caption text-ink-3">{description}</span>
      </div>
      <div className="dt-wrap rounded-lg border border-hairline">
        <table className="dt" style={{ minWidth: 820 }}>
          <thead>
            <tr>
              <th>变体</th>
              <th>状态</th>
              <th className="text-right">收益</th>
              <th className="text-right">最大回撤</th>
              <th className="text-right">已平仓</th>
              {phase !== "stress" ? (
                <th className="text-right">相对基线差</th>
              ) : null}
              <th>说明</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => {
              const metrics = read(row);
              const phaseDiffKey =
                phase === "validation"
                  ? "diff_vs_baseline_validation"
                  : phase === "test"
                    ? "diff_vs_baseline_test"
                    : null;
              const rowTerminal = [
                "no_change",
                "insufficient_data",
                "insufficient_evidence",
              ].includes(row.status);
              const badgeText = rowTerminal
                ? labelOfStatus(row.status)
                : metrics.status === "evaluated"
                  ? labelOfStatus(row.status)
                  : metrics.status === "untested"
                    ? phase === "validation"
                      ? "无验证记录"
                      : phase === "test"
                        ? "未测试"
                        : "未做压力测试"
                    : "不可用";
              return (
                <tr key={`${phase}-${row.name}`}>
                  <td>
                    <span className="font-medium text-ink">{row.label}</span>
                    {row.flags.length ? (
                      <span className="ml-1.5 inline-flex flex-wrap gap-1">
                        {row.flags
                          .filter((flag) => flag !== "测试期未测" && flag !== "未做压力测试")
                          .map((flag) => (
                            <Badge key={flag} tone="outline">
                              {flag}
                            </Badge>
                          ))}
                      </span>
                    ) : null}
                  </td>
                  <td>
                    <Badge
                      tone={
                        rowTerminal || metrics.status === "evaluated"
                          ? statusTone(row.status)
                          : metrics.status === "untested"
                            ? "warning"
                            : "neutral"
                      }
                    >
                      {badgeText}
                    </Badge>
                  </td>
                  <td className={`num text-right ${pnlClass(metrics.totalReturn)}`}>
                    {metrics.status === "evaluated"
                      ? fmtPct(metrics.totalReturn)
                      : "—"}
                  </td>
                  <td className={`num text-right ${pnlClass(metrics.maxDrawdown)}`}>
                    {metrics.status === "evaluated"
                      ? fmtPct(metrics.maxDrawdown)
                      : "—"}
                  </td>
                  <td className="num text-right">
                    {metrics.status === "evaluated" && metrics.closedCount != null
                      ? metrics.closedCount
                      : "—"}
                  </td>
                  {phase !== "stress" ? (
                    <td
                      className={`num text-right ${pnlClass(metrics.diffVsBaseline)}`}
                      data-diff={phaseDiffKey}
                    >
                      {metrics.status === "evaluated"
                        ? fmtPoints(metrics.diffVsBaseline)
                        : "—"}
                    </td>
                  ) : null}
                  <td className="text-caption text-ink-3">
                    {metrics.reason ?? row.reason ?? "—"}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function labelOfStatus(status: string): string {
  return STATUS_LABELS[status] ?? status;
}

export function ExperimentPanel({
  runId,
  isUserStrategy = false,
}: {
  runId: number;
  isUserStrategy?: boolean;
}) {
  const [history, setHistory] = useState<AccountExperiment[]>([]);
  const [loading, setLoading] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [activeId, setActiveId] = useState<number | null>(null);
  const [sellRules, setSellRules] = useState<string[]>([]);
  const [availableRules, setAvailableRules] = useState<
    Array<{ name: string; label: string }>
  >([]);
  // 跨 run 请求守卫：旧 run 的响应不得覆盖新 run 的组件状态。
  const requestSeq = useRef(0);
  const [reloadToken, setReloadToken] = useState(0);

  const loadHistory = useCallback(async () => {
    const seq = ++requestSeq.current;
    setLoading(true);
    setError(null);
    try {
      const resp = await fetchAccountExperiments(runId);
      if (seq !== requestSeq.current) return;
      const rows = resp.data || [];
      setHistory(rows);
      setActiveId((current) => {
        if (current != null && rows.some((item) => item.id === current)) return current;
        return rows[0]?.id ?? null;
      });
    } catch (exc) {
      if (seq !== requestSeq.current) return;
      setHistory([]);
      setActiveId(null);
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      if (seq === requestSeq.current) setLoading(false);
    }
  }, [runId]);

  useEffect(() => {
    setHistory([]);
    setActiveId(null);
    setSellRules([]);
    // 查看路径只读已保存报告，绝不隐式重算。
    void loadHistory();
  }, [loadHistory, reloadToken]);

  useEffect(() => {
    if (isUserStrategy) {
      setAvailableRules([]);
      return;
    }
    let activeRequest = true;
    fetchBsOverview()
      .then((overview) => {
        if (!activeRequest) return;
        setAvailableRules(
          (overview.strategy?.sell_rules ?? []).map((item) => ({
            name: item.name,
            label: item.label,
          }))
        );
      })
      .catch(() => {
        if (activeRequest) setAvailableRules([]);
      });
    return () => {
      activeRequest = false;
    };
  }, [isUserStrategy]);

  const run = useCallback(async () => {
    setConfirming(false);
    const seq = ++requestSeq.current;
    setLoading(true);
    setError(null);
    try {
      await createAccountExperiment(runId, isUserStrategy ? [] : sellRules);
      if (seq !== requestSeq.current) return;
      await loadHistory();
    } catch (exc) {
      if (seq !== requestSeq.current) return;
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      if (seq === requestSeq.current) setLoading(false);
    }
  }, [runId, sellRules, isUserStrategy, loadHistory]);

  const active = useMemo(
    () => history.find((item) => item.id === activeId) ?? null,
    [history, activeId]
  );
  const view = useMemo(() => buildExperimentReportView(active), [active]);

  return (
    <Section
      title="账户对照实验"
      description="基于当前批次的冻结期间/资金/策略与上游候选母集做下游消融；查看已保存报告不触发计算，只有显式确认后才运行。"
      right={
        <div className="flex flex-wrap items-center justify-end gap-2">
          <button
            type="button"
            className="btn btn-ghost"
            onClick={() => setReloadToken((n) => n + 1)}
            disabled={loading}
          >
            {loading ? "加载中…" : "刷新已存报告"}
          </button>
          <button
            type="button"
            className="btn btn-primary"
            onClick={() => setConfirming(true)}
            disabled={loading}
          >
            运行对照实验
          </button>
        </div>
      }
    >
      {confirming ? (
        <div
          role="alertdialog"
          aria-label="确认运行对照实验"
          className="mb-3 rounded-lg border border-hairline bg-hover px-3.5 py-3 text-body"
        >
          <div className="flex items-center gap-2">
            <IconAlert size={15} />
            将基于 run #{runId} 的冻结区间在本机运行多组变体（可能耗时）；是否访问外部数据取决于已配置数据源。
          </div>
          {isUserStrategy ? (
            <p className="mt-2 rounded-md border border-normal-line bg-normal-soft px-3 py-2 text-caption text-normal-text">
              当前批次使用用户策略：内建卖出规则开关无法改写用户策略逻辑，不提供无效的卖出规则消融；
              实验仅突出时间切分与成本压力评估。
            </p>
          ) : null}
          <div className="mt-2 grid gap-2">
            {!isUserStrategy && availableRules.length ? (
              <fieldset className="text-caption text-ink-2">
                <legend className="mb-1">单条卖出规则消融（可多选）</legend>
                <div className="flex flex-wrap gap-x-3 gap-y-1">
                  {availableRules.map((rule) => (
                    <label key={rule.name} className="flex items-center gap-1">
                      <input
                        type="checkbox"
                        checked={sellRules.includes(rule.name)}
                        onChange={(event) => {
                          setSellRules((current) =>
                            event.currentTarget.checked
                              ? [...current, rule.name]
                              : current.filter((name) => name !== rule.name)
                          );
                        }}
                      />
                      {rule.label}
                    </label>
                  ))}
                </div>
              </fieldset>
            ) : null}
            <div className="flex gap-2">
              <button type="button" className="btn btn-primary" onClick={run}>
                确认运行
              </button>
              <button
                type="button"
                className="btn btn-ghost"
                onClick={() => setConfirming(false)}
              >
                取消
              </button>
            </div>
          </div>
        </div>
      ) : null}

      {error ? (
        <div className="alert-danger mb-3 rounded-lg px-3.5 py-2.5 text-body">
          {error}
        </div>
      ) : null}

      {!active || !view ? (
        <EmptyState
          title="暂无已保存的对照实验"
          description="点击「运行对照实验」显式生成；仅查看不会重算。"
        />
      ) : (
        <div className="grid gap-3">
          <div className="flex flex-wrap items-center gap-2 text-caption text-ink-2">
            <Badge tone="outline">报告 #{view.reportId ?? "—"}</Badge>
            <Badge tone="outline">版本 {view.experimentVersion ?? "—"}</Badge>
            <Badge tone={statusTone(view.status)}>
              {labelOfStatus(view.status)}
            </Badge>
            <span>
              区间{" "}
              <span className="num text-ink">
                {view.periodFrom ?? "—"} ~ {view.periodTo ?? "—"}
              </span>
            </span>
            {view.selected ? (
              <span>
                选中变体 <span className="text-ink">{view.selected}</span>
              </span>
            ) : null}
          </div>

          <div className="grid gap-1.5 rounded-lg border border-hairline bg-raise px-3.5 py-2.5 text-caption text-ink-2">
            {view.candidateUniverseSha256 ? (
              <div className="break-all">
                候选母集指纹：{" "}
                <span className="font-mono">{view.candidateUniverseSha256}</span>
              </div>
            ) : (
              <div className="text-warning">候选母集指纹未提供</div>
            )}
            {view.userStrategyNote ? (
              <div className="text-normal-text">{view.userStrategyNote}</div>
            ) : null}
            {view.isUserStrategy || isUserStrategy ? (
              <div className="text-normal-text">
                用户策略不提供无效的内建卖出规则优化；实验仅突出时间切分与成本压力评估。
              </div>
            ) : null}
            <div>
              本地日线冻结实验用于时间切分与成本压力评估；不代表原回测逐笔复现，也不自动推广参数。
            </div>
            {view.limitations.map((line) => (
              <div key={line}>· {line}</div>
            ))}
          </div>

          {view.isLegacyReport ? (
            <div className="grid gap-2">
              <div className="rounded-lg border border-warning-line bg-warning-soft px-3.5 py-2 text-caption text-warning">
                旧报告无明确分期字段：以下单列历史口径结果，不拆分为验证/测试/压力。
              </div>
              <div className="dt-wrap rounded-lg border border-hairline">
                <table className="dt" style={{ minWidth: 620 }}>
                  <thead>
                    <tr>
                      <th>变体</th>
                      <th>状态</th>
                      <th className="text-right">历史收益</th>
                      <th className="text-right">历史回撤</th>
                      <th className="text-right">已平仓</th>
                      <th>说明</th>
                    </tr>
                  </thead>
                  <tbody>
                    {view.variants.map((row) => (
                      <tr key={row.name}>
                        <td>{row.label}</td>
                        <td>
                          <Badge tone={statusTone(row.status)}>
                            {labelOfStatus(row.status)}
                          </Badge>
                        </td>
                        <td className={`num text-right ${pnlClass(row.legacy?.totalReturn)}`}>
                          {fmtPct(row.legacy?.totalReturn ?? null)}
                        </td>
                        <td className={`num text-right ${pnlClass(row.legacy?.maxDrawdown)}`}>
                          {fmtPct(row.legacy?.maxDrawdown ?? null)}
                        </td>
                        <td className="num text-right">
                          {row.legacy?.closedCount ?? "—"}
                        </td>
                        <td className="text-caption text-ink-3">
                          {row.reason ?? "历史口径"}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          ) : (
            <div className="grid gap-4">
              <PhaseTable
                phase="validation"
                title="验证期（选型）"
                description="同一栏只读 validation；与 diff_vs_baseline_validation 配对。"
                rows={view.variants}
                read={(row) => row.validation}
              />
              <PhaseTable
                phase="test"
                title="测试期（未参与选型）"
                description="同一栏只读 test；无测试记录标为未测试，不回填验证期。"
                rows={view.variants}
                read={(row) => row.test}
              />
              <PhaseTable
                phase="stress"
                title="压力测试（测试期双倍滑点）"
                description="同一栏只读 stress_test；与测试期分开呈现。"
                rows={view.variants}
                read={(row) => row.stress}
              />
            </div>
          )}

          {view.caveats.length ? (
            <div className="grid gap-1 text-caption text-ink-3">
              <div className="font-semibold text-ink-2">报告限制</div>
              {view.caveats.map((line) => (
                <div key={line}>· {line}</div>
              ))}
            </div>
          ) : null}

          {history.length > 1 ? (
            <CollapsibleSection title={`历史报告（${history.length}）`}>
              <ul className="grid gap-1 text-caption">
                {history.map((item) => (
                  <li key={item.id}>
                    <button
                      type="button"
                      className="underline-offset-2 hover:underline"
                      onClick={() => setActiveId(item.id)}
                    >
                      #{item.id} · {item.created_at} · {item.status ?? "—"}
                    </button>
                  </li>
                ))}
              </ul>
            </CollapsibleSection>
          ) : null}
        </div>
      )}
    </Section>
  );
}
