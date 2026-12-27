import type { ReviewCaliber, Summary } from "../../api/dragons";
import { HintIcon } from "../../components/HintIcon";
import { Skeleton } from "../../components/Skeleton";
import type { SelectionTrendPoint } from "../../lib/scanCompute";
import { fmtPct, pnlClass } from "../../lib/format";

function countLabel(point: SelectionTrendPoint): string {
  const parts = [
    `成熟 ${point.matureCount}/${point.totalRows}`,
    `部分 ${point.partialCount}`,
    `待重算 ${point.pendingRecomputeCount}`,
  ];
  if (point.pendingCount > 0) parts.push(`待回测 ${point.pendingCount}`);
  if (point.otherCount > 0) parts.push(`其他 ${point.otherCount}`);
  return parts.join(" · ");
}

function overallDrawdown(points: SelectionTrendPoint[]): number | null {
  let sum = 0;
  let count = 0;
  for (const point of points) {
    if (point.avgDrawdownPct == null || point.drawdownCount <= 0) continue;
    sum += point.avgDrawdownPct * point.drawdownCount;
    count += point.drawdownCount;
  }
  return count ? sum / count : null;
}

export function SelectionTrend({
  points,
  caliber,
  summary,
  granularity,
  onGranularityChange,
  activeKey,
  onSelect,
  loading = false,
}: {
  points: SelectionTrendPoint[];
  caliber: ReviewCaliber;
  summary?: Summary | null;
  granularity: "week" | "month";
  onGranularityChange: (next: "week" | "month") => void;
  activeKey: string | null;
  onSelect: (key: string | null) => void;
  loading?: boolean;
}) {
  const maxAbs = Math.max(
    1,
    ...points.map((point) => Math.abs(point.avgReturnPct ?? 0))
  );
  const isStrict = caliber === "strict";
  const caliberLabel = isStrict ? "严格口径" : "宽松口径";
  const overallWin = isStrict ? summary?.win_rate_strict : summary?.win_rate_loose;
  const overallDen = isStrict
    ? summary?.win_rate_strict_n
    : summary?.win_rate_loose_n;
  const overallAvg = isStrict ? summary?.avg_return_strict : summary?.avg_return;
  const overallDd = overallDrawdown(points);
  return (
    <section
      className="panel selection-trend"
      aria-label="入榜表现趋势"
      aria-busy={loading}
      data-testid="selection-trend"
    >
      <header className="panel-head flex-wrap items-center gap-y-2">
        <div className="flex min-w-0 flex-1 flex-wrap items-center justify-between gap-2">
          <div className="min-w-0">
            <h2 className="panel-title inline-flex items-center gap-1.5">
              最终入榜表现趋势 · {caliberLabel}
              <HintIcon label="入榜趋势口径说明" align="start">
                按入选日期聚合当前口径的成熟样本；命中率要求收益 &gt; 0 且峰值前不利波动 &gt; −5。
              </HintIcon>
            </h2>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <div className="seg" role="group" aria-label="趋势粒度">
              <button
                type="button"
                className="seg-item"
                data-active={granularity === "week"}
                aria-pressed={granularity === "week"}
                onClick={() => onGranularityChange("week")}
              >
                按周
              </button>
              <button
                type="button"
                className="seg-item"
                data-active={granularity === "month"}
                aria-pressed={granularity === "month"}
                onClick={() => onGranularityChange("month")}
              >
                按月
              </button>
            </div>
            {activeKey ? (
              <button
                type="button"
                className="btn btn-subtle btn-sm"
                onClick={() => onSelect(null)}
              >
                清除期间筛选
              </button>
            ) : null}
          </div>
        </div>
        <div className="flex w-full flex-wrap gap-x-3 gap-y-0.5 text-caption text-ink-2">
          {loading ? (
            <div className="flex w-full flex-wrap items-center gap-2" aria-hidden="true">
              <Skeleton className="skeleton-line" style={{ width: 128 }} />
              <Skeleton className="skeleton-line" style={{ width: 122 }} />
              <Skeleton className="skeleton-line" style={{ width: 112 }} />
            </div>
          ) : (
            <>
              <span>
                整体命中率{" "}
                <span className="num text-ink">
                  {overallWin == null ? "—" : `${overallWin.toFixed(1)}%`}
                </span>{" "}
                <span className="num text-ink-3">({summary ? overallDen ?? 0 : "—"} 成熟)</span>
              </span>
              <span>
                均最大潜在涨幅{" "}
                <span className={`num ${pnlClass(overallAvg)}`}>
                  {fmtPct(overallAvg ?? null)}
                </span>
              </span>
              <span>
                峰值前不利波动{" "}
                <span className={`num ${pnlClass(overallDd)}`}>
                  {fmtPct(overallDd)}
                </span>
              </span>
              {points.length > 4 ? (
                <span className="hidden text-caption text-ink-3 lg:inline">
                  列表可滚动查看全部期间
                </span>
              ) : null}
            </>
          )}
        </div>
      </header>
      <div
        className="panel-body selection-trend-body"
        data-testid="selection-trend-body"
        role="region"
        aria-label="入榜表现趋势列表，可滚动查看全部期间"
        tabIndex={loading || points.length > 0 ? 0 : undefined}
      >
        {loading ? (
          <>
            <span className="sr-only" role="status">
              正在加载入榜表现趋势…
            </span>
            <div aria-hidden="true" className="grid">
              {Array.from({ length: 4 }, (_, index) => (
                <div key={index} className="skeleton-trend-row">
                  <div className="flex items-center justify-between gap-2">
                    <Skeleton className="skeleton-line" style={{ width: "44%" }} />
                    <Skeleton className="skeleton-line" style={{ width: 76 }} />
                  </div>
                  <div className="flex items-center gap-2">
                    <Skeleton className="skeleton-line" style={{ width: 84 }} />
                    <Skeleton
                      className="skeleton-line"
                      style={{ width: "100%", height: 6, borderRadius: 999 }}
                    />
                    <Skeleton className="skeleton-line" style={{ width: 56 }} />
                  </div>
                  <Skeleton className="skeleton-line" style={{ width: "68%" }} />
                </div>
              ))}
            </div>
          </>
        ) : points.length === 0 ? (
          <p className="text-body text-ink-3">
            {summary ? "当前筛选下暂无已记录榜单，无法汇总趋势；不会补造样本。" : "入榜表现趋势暂不可用。"}
          </p>
        ) : (
          <div className="grid">
            {points.map((point) => {
              const value = point.avgReturnPct;
              const width =
                value == null
                  ? 0
                  : Math.max(4, (Math.abs(value) / maxAbs) * 50);
              const positive = (value ?? 0) >= 0;
              const hitText =
                point.winRatePct == null
                  ? "—"
                  : `${point.winRatePct.toFixed(1)}%`;
              return (
                <button
                  key={point.key}
                  type="button"
                  className="trend-row"
                  data-active={activeKey === point.key}
                  aria-pressed={activeKey === point.key}
                  onClick={() =>
                    onSelect(activeKey === point.key ? null : point.key)
                  }
                  aria-label={`${point.label} ${point.range} 命中率 ${hitText} ${point.winCount}/${point.matureCount} 平均最大潜在涨幅 ${fmtPct(value)} 样本数 ${point.avgReturnCount} 峰值前不利波动 ${fmtPct(point.avgDrawdownPct)} 回撤样本数 ${point.drawdownCount} ${countLabel(point)}`}
                >
                  <span className="trend-row-head">
                    <span className="min-w-0 truncate text-body text-ink">
                      {point.label}
                      <span className="num ml-1.5 text-caption text-ink-3">
                        {point.range.slice(5)}
                      </span>
                    </span>
                    <span className="num shrink-0 text-body text-ink">
                      命中 {hitText}{" "}
                      <span className="text-caption text-ink-3">
                        ({point.winCount}/{point.matureCount})
                      </span>
                    </span>
                  </span>
                  <span className="trend-row-bar">
                    <span className="shrink-0 text-caption text-ink-3">均最大潜在涨幅</span>
                    <span className="bar-track flex-1" aria-hidden="true">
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
                    <span className={`num shrink-0 text-body font-semibold ${pnlClass(value)}`}>
                      {fmtPct(value)}
                    </span>
                    <span className="trend-row-samples num shrink-0">
                      n={point.avgReturnCount}
                    </span>
                  </span>
                  <span className="trend-row-meta num">
                    <span>
                      峰值前不利波动{" "}
                      <span className={`font-semibold ${pnlClass(point.avgDrawdownPct)}`}>
                        {fmtPct(point.avgDrawdownPct)}
                      </span>
                      <span className="text-ink-3"> n={point.drawdownCount}</span>
                    </span>
                    <span className="text-ink-3">{countLabel(point)}</span>
                  </span>
                </button>
              );
            })}
          </div>
        )}
      </div>
    </section>
  );
}
