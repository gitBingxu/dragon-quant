import { useMemo, useState } from "react";
import type { ReactNode } from "react";
import type { ScanQuality } from "../api/research";
import { Badge } from "./Badge";
import { EmptyState } from "./EmptyState";
import { Skeleton, SkeletonMetricCell } from "./Skeleton";
import { HintIcon } from "./HintIcon";
import { IconAlert } from "./icons-extra";
import { fmtNum, fmtPct, fmtPoints, pnlClass } from "../lib/format";
import {
  computeHorizonView,
  horizonOptions,
  primaryHorizon,
  type Horizon,
  type HorizonDimensionView,
  type HorizonGroupMetrics,
  type HorizonView,
} from "../lib/scanCompute";

const STATUS_HINTS: Record<string, string> = {
  no_scan_in_range: "所选区间没有扫描记录（空区间不是错误，也没有补造样本）。",
  scan_read_error: "扫描日志读取失败，本次没有可用样本；可稍后重试。",
  no_mature_samples: "有扫描记录，但所选窗口尚无成熟收益样本；未成熟样本保留，不填 0。",
  local_bars_truncated: "本地日 K 覆盖超出单次上限，已整体停止统计；请缩小日期区间后重试。",
};

function GroupBars({
  dimension,
  baseline,
  selectedKey,
  onSelect,
}: {
  dimension: HorizonDimensionView;
  baseline: HorizonGroupMetrics;
  selectedKey: string | null;
  onSelect: (row: HorizonGroupMetrics) => void;
}) {
  const validRows = dimension.rows.filter((row) => row.valid > 0);
  const maxAbs = Math.max(
    1,
    ...validRows
      .map((row) => Math.abs(row.meanNetReturnPct ?? 0))
      .concat(Math.abs(baseline.meanNetReturnPct ?? 0))
  );
  return (
    <div className="group-chart" data-dimension={dimension.key}>
      <div className="group-chart-head">
        <span className="text-body font-semibold text-ink">{dimension.title}</span>
        <span className="text-caption text-ink-3">有效样本 / 净收益均值</span>
      </div>
      {dimension.rows.length === 0 ? (
        <p className="py-2 text-body text-ink-3">暂无分组：该维度没有可用样本。</p>
      ) : (
        <div className="grid gap-1.5">
          {dimension.rows.map((row) => {
            const value = row.meanNetReturnPct;
            const width =
              value == null
                ? 0
                : Math.max(4, (Math.abs(value) / maxAbs) * 50);
            const positive = (value ?? 0) >= 0;
            return (
              <button
                key={`${dimension.key}-${row.key}`}
                type="button"
                className="bar-row"
                data-active={selectedKey === `${dimension.key}:${row.key}`}
                onClick={() => onSelect(row)}
                aria-label={`${dimension.title} ${row.label}：有效样本 ${row.valid}，净收益均值 ${fmtPct(value)}`}
              >
                <span className="bar-label">
                  {row.label}
                  {row.valid === 0 ? (
                    <span className="ml-1 text-caption text-warning">无有效样本</span>
                  ) : null}
                </span>
                <span className="bar-track" aria-hidden="true">
                  <span className="bar-zero" />
                  {value != null ? (
                    <span
                      className={`bar-fill ${positive ? "bar-up" : "bar-down"}`}
                      style={{
                        width: `${width}%`,
                        left: positive ? "50%" : `${50 - width}%`,
                      }}
                    />
                  ) : null}
                </span>
                <span className={`num bar-value ${pnlClass(value)}`}>
                  {fmtPct(value)}
                </span>
                <span className="num bar-meta">
                  {row.valid}/{row.samples}
                </span>
              </button>
            );
          })}
        </div>
      )}
      <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-caption text-ink-3">
        <span>
          全部候选基线：
          <span className={`num ml-1 ${pnlClass(baseline.meanNetReturnPct)}`}>
            {fmtPct(baseline.meanNetReturnPct)}
          </span>
        </span>
        <span className="num">有效 {baseline.valid}</span>
        <span className="num">覆盖 {baseline.days} 天 / {baseline.stocks} 股</span>
      </div>
    </div>
  );
}

function GroupDetail({
  row,
  dimension,
  view,
}: {
  row: HorizonGroupMetrics;
  dimension: HorizonDimensionView;
  view: HorizonView;
}) {
  const group = row.group;
  return (
    <div className="rounded-lg border border-hairline bg-raise px-3.5 py-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <Badge tone="outline">{dimension.title}</Badge>
          <span className="text-body font-semibold text-ink">{row.label}</span>
          <Badge tone={view.isPrimary ? "normal" : "neutral"}>
            {view.horizon} 日窗口
          </Badge>
        </div>
        <span className="text-caption text-ink-3">
          分组仅提供汇总，不借用最终榜单冒充逐股名单
        </span>
      </div>
      <div className="mt-2 grid grid-cols-2 gap-x-4 gap-y-2 sm:grid-cols-3 lg:grid-cols-6">
        <DetailItem label="有效样本" value={`${row.valid}`} sub={`总样本 ${row.samples}`} />
        <DetailItem label="覆盖" value={`${row.days} 天`} sub={`${row.stocks} 股`} />
        <DetailItem
          label="净收益均值"
          value={<span className={pnlClass(row.meanNetReturnPct)}>{fmtPct(row.meanNetReturnPct)}</span>}
        />
        <DetailItem
          label="正收益率"
          value={row.winRatePct == null ? "—" : `${row.winRatePct.toFixed(1)}%`}
        />
        <DetailItem
          label="相对全候选均值差"
          value={
            <span className={pnlClass(row.diffVsBaselinePct)}>
              {fmtPoints(row.diffVsBaselinePct)}
            </span>
          }
        />
        {view.isPrimary ? (
          <DetailItem
            label="主窗口额外指标"
            value={`中位 ${fmtPct(group?.median_net_return_pct ?? null)}`}
            sub={`日期等权 ${fmtPct(group?.date_equal_mean_return_pct ?? null)}`}
          />
        ) : (
          <DetailItem
            label="主窗口额外指标"
            value="—"
            sub={`中位数/日期等权只在主窗口 ${view.primary} 日展示`}
          />
        )}
      </div>
      {view.isPrimary && group?.missed_opportunity_rate != null ? (
        <div className="mt-2 text-caption text-ink-3">
          主窗口机会指标：错失机会率{" "}
          <span className="num">
            {(group.missed_opportunity_rate * 100).toFixed(1)}%
          </span>
          {" · "}平均最大机会{" "}
          <span className="num">
            {fmtPct(group.mean_max_opportunity_pct)}
          </span>
          {group.median_net_return_pct != null ? (
            <>
              {" · "}中位净收益{" "}
              <span className="num">{fmtPct(group.median_net_return_pct)}</span>
            </>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

function DetailItem({
  label,
  value,
  sub,
}: {
  label: string;
  value: ReactNode;
  sub?: string;
}) {
  return (
    <div className="min-w-0">
      <div className="text-caption text-ink-3">{label}</div>
      <div className="num mt-0.5 text-title text-ink">{value}</div>
      {sub ? <div className="mt-0.5 text-caption text-ink-3">{sub}</div> : null}
    </div>
  );
}

function StatusNotice({ data }: { data: ScanQuality }) {
  if (data.status === "ok") return null;
  const reason = data.reason ?? "insufficient_data";
  return (
    <div className="rounded-lg border border-warning-line bg-warning-soft px-3.5 py-2.5 text-body text-warning">
      <span className="font-semibold">证据不足：</span>
      {STATUS_HINTS[reason] ?? `暂无可展示样本（${reason}）。`}
      {data.read_errors?.length ? (
        <ul className="mt-1 grid gap-0.5 font-mono text-caption">
          {data.read_errors.map((item, index) => (
            <li key={`${index}-${item}`}>· {item}</li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}

export function ScanQualityPanel({
  data,
  loading,
  error,
  onRetry,
  horizon,
  onHorizonChange,
  title = "筛选诊断",
  compact = false,
}: {
  data: ScanQuality | null;
  loading: boolean;
  error: string | null;
  onRetry: () => void;
  horizon: Horizon;
  onHorizonChange: (horizon: Horizon) => void;
  title?: string;
  compact?: boolean;
}) {
  const [selected, setSelected] = useState<{
    dimensionKey: string;
    key: string;
  } | null>(null);
  const options = useMemo(() => horizonOptions(data), [data]);
  const view = useMemo(
    () => (data ? computeHorizonView(data, horizon) : null),
    [data, horizon]
  );
  const primary = primaryHorizon(data);
  const horizonHasData = Boolean(view?.horizonHasData);
  const selectedDimension = view?.dimensions.find(
    (dimension) => dimension.key === selected?.dimensionKey
  );
  const selectedRow = selectedDimension?.rows.find((row) => row.key === selected?.key);

  const errorBlock = error ? (
    <div className="alert-danger flex flex-wrap items-center justify-between gap-2 rounded-lg px-3.5 py-2.5 text-body">
      <span className="inline-flex items-center gap-2">
        <IconAlert size={15} />
        扫描质量加载失败：{error}
      </span>
      <button type="button" className="btn btn-ghost btn-sm" onClick={onRetry}>
        重试
      </button>
    </div>
  ) : null;

  const head = (
    <div className="panel-head flex-wrap">
      <div className="min-w-0">
        <h2 className="panel-title">
          {title}
          <HintIcon label="扫描质量口径说明" align="start">
            原始扫描候选按日 + 代码去重；T+1 开盘、排除一字板、持有期末收盘、扣接口成本。样本单位：股票日，与最终入榜榜单分母不同。
          </HintIcon>
        </h2>
        <p className="panel-desc hidden sm:block">
          原始候选按日 + 代码去重；T+1 开盘、排除一字板、期末收盘、扣接口成本。
        </p>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <div className="seg" role="group" aria-label="持有窗口">
          {options.map((option) => (
            <button
              key={option}
              type="button"
              className="seg-item"
              data-active={option === horizon}
              aria-pressed={option === horizon}
              onClick={() => onHorizonChange(option)}
            >
              {option} 日
            </button>
          ))}
        </div>
        {data && view ? (
          <Badge tone={horizon === primary ? "normal" : "outline"}>
            {horizon === primary ? `主窗口 ${horizon} 日` : `${horizon} 日窗口`}
          </Badge>
        ) : null}
      </div>
    </div>
  );

  if (errorBlock) {
    return (
      <section className="panel" data-testid="scan-quality-panel">
        {head}
        <div className="panel-body">{errorBlock}</div>
      </section>
    );
  }
  if (loading && !data) {
    return (
      <section
        className="panel"
        data-testid="scan-quality-panel"
        aria-busy="true"
      >
        {head}
        <div className="panel-body grid gap-2 sm:gap-2.5">
          <span className="sr-only" role="status">
            正在加载扫描质量…
          </span>
          <div
            className="metric-strip grid-cols-2 sm:grid-cols-4"
            aria-hidden="true"
          >
            {[0, 1, 2, 3].map((index) => (
              <SkeletonMetricCell key={index} />
            ))}
          </div>
          <div className="group-chart" aria-hidden="true">
            <div className="group-chart-head">
              <Skeleton className="skeleton-line" style={{ width: 180 }} />
              <Skeleton className="skeleton-line" style={{ width: 210 }} />
            </div>
            <div className="grid gap-1.5">
              {[0, 1, 2].map((index) => (
                <div key={index} className="bar-row bar-row-static">
                  <Skeleton className="skeleton-line" style={{ width: "70%" }} />
                  <Skeleton
                    className="skeleton-line"
                    style={{ width: "100%", height: 6, borderRadius: 999 }}
                  />
                  <Skeleton className="skeleton-line" style={{ width: 56 }} />
                  <Skeleton className="skeleton-line" style={{ width: 48 }} />
                </div>
              ))}
            </div>
          </div>
          <div className="grid gap-2" aria-hidden="true">
            <Skeleton className="skeleton-line" style={{ width: "72%" }} />
            <div className="flex flex-wrap gap-2">
              {[64, 72, 92].map((width) => (
                <Skeleton
                  key={width}
                  className="skeleton-button"
                  style={{ width, height: 28, borderRadius: 7 }}
                />
              ))}
            </div>
            <div className="grid gap-2 border-t border-hairline pt-2 sm:grid-cols-4">
              {[0, 1, 2, 3].map((index) => (
                <div key={index} className="grid gap-1.5">
                  <Skeleton className="skeleton-line" style={{ width: "72%" }} />
                  <Skeleton className="skeleton-line" style={{ width: "54%", height: "1rem" }} />
                </div>
              ))}
            </div>
            <Skeleton className="skeleton-line" style={{ width: "88%" }} />
            <Skeleton className="skeleton-line" style={{ width: "62%" }} />
            <div className="flex flex-wrap gap-2">
              <Skeleton
                className="skeleton-button"
                style={{ width: 52, height: 24, borderRadius: 6 }}
              />
              <Skeleton
                className="skeleton-button"
                style={{ width: 68, height: 24, borderRadius: 6 }}
              />
            </div>
            <div className="hidden gap-1.5 sm:grid">
              <Skeleton className="skeleton-line" style={{ width: "90%" }} />
              <Skeleton className="skeleton-line" style={{ width: "74%" }} />
              <Skeleton className="skeleton-line" style={{ width: "56%" }} />
            </div>
          </div>
        </div>
      </section>
    );
  }
  if (!data) {
    return (
      <section className="panel" data-testid="scan-quality-panel">
        {head}
        <div className="panel-body">
          <EmptyState title="暂无扫描质量数据" description="选择日期区间后查询，或执行一次扫描。" />
        </div>
      </section>
    );
  }
  if (!view || !horizonHasData) {
    return (
      <section className="panel" data-testid="scan-quality-panel">
        {head}
        <div className="panel-body grid gap-3">
          <StatusNotice data={data} />
          <p className="text-caption text-ink-3">
            {view ? `当前 ${view.horizon} 日窗口暂无有效样本；` : ""}
            没有候选研究数据时仍可查看下方最终入榜结果；两者分母与样本范围不同。
          </p>
        </div>
      </section>
    );
  }

  const main = view.passed ?? view.rejected ?? view.baseline;
  return (
    <section className="panel" data-testid="scan-quality-panel">
      {head}
      <div className="panel-body grid gap-2 sm:gap-2.5">
        {data.status !== "ok" ? (
          <div className="rounded-lg border border-warning-line bg-warning-soft px-3.5 py-2 text-caption text-warning">
            整体状态提醒：{STATUS_HINTS[data.reason ?? "insufficient_data"] ?? "样本不足"}
            当前 {view.horizon} 日窗口有有效样本，按该窗口口径展示。
          </div>
        ) : null}
        <div className="metric-strip grid-cols-2 sm:grid-cols-4">
          <div className="metric-cell">
            <div className="metric-label">
              {view.passed ? "通过组" : "全部候选"}均净收益 ·&nbsp;{view.horizon}&nbsp;日
            </div>
            <div className={`metric-value ${pnlClass(main.meanNetReturnPct)}`}>
              {fmtPct(main.meanNetReturnPct)}
            </div>
            <div className="metric-sub num">
              全候选 {fmtPct(view.baseline.meanNetReturnPct)}
            </div>
          </div>
          <div className="metric-cell">
            <div className="metric-label">正收益率</div>
            <div className="metric-value">
              {main.winRatePct == null ? "—" : `${main.winRatePct.toFixed(1)}%`}
            </div>
            <div className="metric-sub num">
              全候选{" "}
              {view.baseline.winRatePct == null
                ? "—"
                : `${view.baseline.winRatePct.toFixed(1)}%`}
            </div>
          </div>
          <div
            className="metric-cell"
            aria-label="相对全候选均值差（百分点）"
            title="相对全候选均值差（百分点）"
          >
            <div className="metric-label">相对均值差（百分点）</div>
            <div className={`metric-value ${pnlClass(main.diffVsBaselinePct)}`}>
              {main.diffVsBaselinePct == null
                ? "—"
                : `${main.diffVsBaselinePct >= 0 ? "+" : ""}${main.diffVsBaselinePct.toFixed(2)}`}
            </div>
            <div className="metric-sub">较全候选均值</div>
          </div>
          <div className="metric-cell">
            <div className="metric-label">有效样本数</div>
            <div className="metric-value num">{main.valid}</div>
            <div className="metric-sub num">
              <span>样本 {main.samples}</span>
              <span className="hidden sm:inline">
                {" "}· 覆盖 {main.days} 天 / {main.stocks} 股
              </span>
            </div>
          </div>
        </div>

        <div
          className="group-chart"
          data-dimension="gate_overview"
        >
          <div className="group-chart-head">
            <span className="text-body font-semibold text-ink">
              通过组 / 否决组 / 全部候选
            </span>
            <span className="hidden text-caption text-ink-3 sm:inline">
              条形宽度按窗口内净收益均值（可正可负）
            </span>
          </div>
            <div className="grid gap-1.5">
              {[view.passed, view.rejected, view.baseline].filter(Boolean).map((row) => {
                const item = row as HorizonGroupMetrics;
                const key = item.key;
                const width =
                  item.meanNetReturnPct == null
                    ? "0%"
                    : `${Math.max(4, Math.min(100, Math.abs(item.meanNetReturnPct) / Math.max(1, Math.abs(view.baseline.meanNetReturnPct ?? 1), Math.abs(view.passed?.meanNetReturnPct ?? 1)) * 50))}%`;
                const positive = (item.meanNetReturnPct ?? 0) >= 0;
                const content = (
                  <>
                    <span className="bar-label">{item.label}</span>
                    <span className="bar-track" aria-hidden="true">
                      <span className="bar-zero" />
                      {item.meanNetReturnPct != null ? (
                        <span
                          className={`bar-fill ${positive ? "bar-up" : "bar-down"}`}
                          style={{ width, left: positive ? "50%" : `${50 - parseFloat(width)}%` }}
                        />
                      ) : null}
                    </span>
                    <span className={`num bar-value ${pnlClass(item.meanNetReturnPct)}`}>
                      {fmtPct(item.meanNetReturnPct)}
                    </span>
                    <span className="num bar-meta">{item.valid} 有效</span>
                  </>
                );
                return item.key === "baseline" ? (
                  <div key={`main-${key}`} className="bar-row bar-row-static">
                    {content}
                  </div>
                ) : (
                  <button
                    key={`main-${key}`}
                    type="button"
                    className="bar-row bar-row-static"
                    aria-label={`查看${item.label} ${view.horizon} 日分组明细`}
                    onClick={() =>
                      setSelected({ dimensionKey: "gate", key: item.key })
                    }
                  >
                    {content}
                  </button>
                );
              })}
            </div>
          <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-caption text-ink-3">
            <span className="num">
              原始贡献 {view.coverage.rawContributions} · 去重后 {view.coverage.canonicalCandidates}
            </span>
            <span className="num">重复贡献 {view.coverage.duplicateContributions}</span>
            <span className="num">
              未成熟 {view.coverage.horizonImmature} · 缺退出 K {view.coverage.horizonMissingExitBar}
            </span>
            <span className="hidden num sm:inline">
              一字板 {view.coverage.excludedOneWord} · 入场无效 {view.coverage.excludedEntryInvalid}
            </span>
          </div>
        </div>

        {!compact ? (
          <div className="grid gap-3 md:grid-cols-2">
            {view.dimensions.slice(1).map((dimension) => (
              <GroupBars
                key={dimension.key}
                dimension={dimension}
                baseline={view.baseline}
                selectedKey={
                  selected?.dimensionKey === dimension.key
                    ? `${dimension.key}:${selected.key}`
                    : null
                }
                onSelect={(row) =>
                  setSelected({ dimensionKey: dimension.key, key: row.key })
                }
              />
            ))}
          </div>
        ) : (
          <div className="flex flex-wrap gap-2">
            {view.dimensions.slice(1).map((dimension) => (
              <button
                key={dimension.key}
                type="button"
                className="seg-item panel-chip"
                data-active={selected?.dimensionKey === dimension.key}
                onClick={() =>
                  setSelected((prev) =>
                    prev?.dimensionKey === dimension.key
                      ? null
                      : {
                          dimensionKey: dimension.key,
                          key: dimension.rows[0]?.key ?? "",
                        }
                  )
                }
              >
                {dimension.title}
              </button>
            ))}
          </div>
        )}

        {compact && selectedDimension ? (
          <GroupBars
            dimension={selectedDimension}
            baseline={view.baseline}
            selectedKey={
              selected ? `${selected.dimensionKey}:${selected.key}` : null
            }
            onSelect={(row) =>
              setSelected({ dimensionKey: selectedDimension.key, key: row.key })
            }
          />
        ) : null}

        {view.coverageGap ? (
          <p className="rounded-lg border border-warning-line bg-warning-soft px-3.5 py-2 text-caption text-warning">
            覆盖缺口：{view.coverageGap}
          </p>
        ) : null}

        {view.isPrimary && view.mainWindowExtra ? (
          <div className="grid gap-x-4 gap-y-1 border-t border-hairline pt-2.5 text-caption text-ink-2 sm:grid-cols-2 lg:grid-cols-4">
            <span>
              主窗口中位数净收益{" "}
              <span className="num text-ink">
                {fmtPct(view.mainWindowExtra.baselineMedian)}
              </span>
            </span>
            <span>
              日期等权均值{" "}
              <span className="num text-ink">
                {fmtPct(view.mainWindowExtra.baselineDateEqual)}
              </span>
            </span>
            <span>
              错失机会率{" "}
              <span className="num text-ink">
                {view.mainWindowExtra.baselineMissedOpportunity == null
                  ? "—"
                  : `${view.mainWindowExtra.baselineMissedOpportunity.toFixed(1)}%`}
              </span>
            </span>
            <span>
              通过 − 否决{" "}
              <span className="num text-ink">
                {fmtPoints(view.mainWindowExtra.spreadValue)}
              </span>
              {view.mainWindowExtra.spreadLow != null &&
              view.mainWindowExtra.spreadHigh != null ? (
                <span className="num text-ink-3">
                  {" "}
                  （描述性区间 {fmtNum(view.mainWindowExtra.spreadLow)} ~{" "}
                  {fmtNum(view.mainWindowExtra.spreadHigh)}，非显著性）
                </span>
              ) : (
                <span className="text-ink-3">（样本不足不出区间）</span>
              )}
            </span>
          </div>
        ) : null}

        {!view.isPrimary ? (
          <p className="text-caption text-ink-3">
            当前 {view.horizon} 日窗口只展示该窗口的有效样本与均值/正收益/差值；
            中位数、日期等权、机会率与描述性区间只在主窗口 {primary} 日展示，不混用。
          </p>
        ) : null}

        {selectedDimension && selectedRow ? (
          <GroupDetail row={selectedRow} dimension={selectedDimension} view={view} />
        ) : null}

        <p className="text-caption text-ink-3">
          事后描述不等于策略有效性结论；不改扫描门槛与候选池。缺否决候选时不推断漏选率。
        </p>
      </div>
    </section>
  );
}
