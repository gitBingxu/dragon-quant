import type { PositionChartMarker } from "../../api/account";
import { Badge } from "../../components/Badge";
import { fmtNum } from "../../lib/format";

function precisionText(marker: PositionChartMarker): string | null {
  if (marker.time_precision === "intraday") return null;
  if (marker.synthetic_time) {
    return "日K兜底近似合成时间，仅按日期展示（非精确盘中成交时刻）";
  }
  if (marker.time_issue === "missing_fill_timestamp") {
    return "缺少成交时间戳，仅按日期展示";
  }
  if (marker.time_issue === "invalid_fill_timestamp") {
    return "成交时间戳非法，仅按日期展示";
  }
  if (marker.time_issue === "fill_timestamp_date_mismatch") {
    return "成交时间戳与成交日期不一致，仅按日期展示";
  }
  if (marker.time_issue) {
    return `成交时间不可用（${marker.time_issue}），仅按日期展示`;
  }
  return "仅按日期展示";
}

export function markerPrecisionShort(marker: PositionChartMarker): string {
  if (marker.time_precision === "intraday") return "";
  if (marker.synthetic_time) return "仅日期 · 日K兜底合成";
  if (marker.time_issue === "missing_fill_timestamp") {
    return "仅日期 · 缺成交时间";
  }
  if (marker.time_issue === "invalid_fill_timestamp") {
    return "仅日期 · 时间戳非法";
  }
  if (marker.time_issue === "fill_timestamp_date_mismatch") {
    return "仅日期 · 时间戳日期不符";
  }
  return "仅日期 · 无精确时间";
}

export function markerTimeCompact(marker: PositionChartMarker): string {
  if (marker.time_precision === "intraday" && marker.time_label) {
    return marker.time_label;
  }
  return markerPrecisionShort(marker);
}

export function markerReasonText(marker: PositionChartMarker): string {
  if (marker.reason_text && marker.reason_code) {
    return `${marker.reason_text}（${marker.reason_code}）`;
  }
  return marker.reason_text || marker.reason_code || "未记录原因";
}

export function markerDetailTitle(
  marker: PositionChartMarker,
  annotationNote?: string
): string {
  const side = marker.side === "BUY" ? "B 买入" : "S 卖出";
  const price =
    marker.price_known && marker.price != null
      ? `¥${fmtNum(marker.price)}`
      : "价格未知";
  const qty =
    marker.qty_known && marker.qty != null ? `×${marker.qty}` : "数量未知";
  const source = marker.source === "trade" ? "成交记录" : "持仓记录兜底";
  return `${side} ${marker.date} ${markerTimeCompact(marker)} ${price} ${qty} · ${markerReasonText(marker)} · ${source}${annotationNote ? ` · ${annotationNote}` : ""}`;
}

/** 图表上点击/悬停 B/S 后的固定槽紧凑明细（完整字段在底部折叠明细/title）。 */
export function MarkerCompactDetail({
  marker,
  annotationNote,
  compact = false,
}: {
  marker: PositionChartMarker;
  annotationNote?: string;
  compact?: boolean;
}) {
  const isBuy = marker.side === "BUY";
  const timeText = markerTimeCompact(marker);
  const isDayOnly = marker.time_precision !== "intraday";
  const reason = markerReasonText(marker);
  const price =
    marker.price_known && marker.price != null
      ? `¥${fmtNum(marker.price)}`
      : "价格未知";
  const qty =
    marker.qty_known && marker.qty != null ? `×${marker.qty}` : "数量未知";
  const sideTag = (
    <span
      className={`inline-flex h-[18px] shrink-0 items-center rounded border px-1.5 text-[11px] font-semibold leading-none ${
        isBuy
          ? "border-up bg-up-soft text-up"
          : "border-down bg-down-soft text-down"
      }`}
    >
      {isBuy ? "B 买入" : "S 卖出"}
    </span>
  );
  const fullTitle = markerDetailTitle(marker, annotationNote);
  if (compact) {
    return (
      <span
        className="grid h-full w-full min-w-0 grid-rows-2 items-center gap-0 overflow-hidden text-[11px] leading-[18px]"
        data-testid="active-marker-detail"
        data-marker-id={marker.id}
        title={fullTitle}
      >
        <span className="flex min-w-0 items-center gap-x-1 overflow-hidden whitespace-nowrap">
          {sideTag}
          <span className="num shrink-0 text-ink">{marker.date}</span>
          <span
            className={`num min-w-0 truncate ${
              isDayOnly ? "text-warning-text" : "text-ink-2"
            }`}
          >
            {timeText}
          </span>
        </span>
        <span className="flex min-w-0 items-center gap-x-1 overflow-hidden whitespace-nowrap">
          <span
            className={`num shrink-0 ${isBuy ? "text-up" : "text-down"}`}
          >
            {price}
          </span>
          <span className="num shrink-0 text-ink-2">{qty}</span>
          {annotationNote ? (
            <span className="shrink-0 text-[10px] text-ink-3">
              {annotationNote}
            </span>
          ) : null}
          <span className="min-w-0 flex-1 truncate text-ink-2" title={reason}>
            {reason}
          </span>
        </span>
      </span>
    );
  }
  return (
    <span
      className="flex h-full w-full min-w-0 items-center gap-x-1.5 overflow-hidden whitespace-nowrap text-[13px] leading-5"
      data-testid="active-marker-detail"
      data-marker-id={marker.id}
      title={fullTitle}
    >
      {sideTag}
      <span className="num shrink-0 text-ink">{marker.date}</span>
      <span
        className={`num shrink-0 ${
          isDayOnly ? "text-warning-text" : "text-ink-2"
        }`}
      >
        {timeText}
      </span>
      <span className={`num shrink-0 ${isBuy ? "text-up" : "text-down"}`}>
        {price}
      </span>
      <span className="num shrink-0 text-ink-2">{qty}</span>
      {annotationNote ? (
        <span
          className="shrink-0 text-[11px] text-ink-3"
          data-testid="marker-annotation-note"
        >
          {annotationNote}
        </span>
      ) : null}
      <span className="min-w-0 flex-1 truncate text-ink-2" title={reason}>
        {reason}
      </span>
      <span className="hidden shrink-0 text-ink-3 md:inline">
        {marker.source === "trade" ? "成交记录" : "持仓记录兜底"}
      </span>
    </span>
  );
}

function MarkerRow({
  marker,
  highlighted,
}: {
  marker: PositionChartMarker;
  highlighted: boolean;
}) {
  const isBuy = marker.side === "BUY";
  const precision = precisionText(marker);
  const timeLabel =
    marker.time_precision === "intraday" && marker.time_label
      ? marker.time_label
      : "仅日期（无精确时间）";
  return (
    <li
      className={`rounded-lg border px-3 py-2 ${
        highlighted
          ? "border-brand bg-brand-soft"
          : "border-hairline bg-raise"
      }`}
      data-testid={`marker-detail-${marker.side}`}
      data-marker-id={marker.id}
    >
      <div className="flex flex-wrap items-center gap-2">
        <Badge tone={isBuy ? "up" : "down"}>{isBuy ? "B 买入" : "S 卖出"}</Badge>
        <span className="num text-body text-ink">{marker.date}</span>
        <span className="num text-body text-ink-2">{timeLabel}</span>
        <span className={`num text-body ${isBuy ? "text-up" : "text-down"}`}>
          {marker.price_known && marker.price != null
            ? `¥${fmtNum(marker.price)}`
            : "价格未知"}
        </span>
        <span className="num text-body text-ink-2">
          {marker.qty_known && marker.qty != null
            ? `数量 ${marker.qty}`
            : "数量未知"}
        </span>
        <Badge tone="outline">
          {marker.source === "trade" ? "成交记录" : "持仓记录兜底"}
        </Badge>
      </div>
      <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-caption text-ink-2">
        <span>
          原因：<span className="font-mono">{marker.reason_code || "—"}</span>
          {marker.reason_text ? ` · ${marker.reason_text}` : ""}
        </span>
        <span>时区：{marker.timezone}</span>
        <span>来源批次：#{marker.provenance_run_id}</span>
        {marker.data_quality ? (
          <span>数据质量：{marker.data_quality}</span>
        ) : null}
        {marker.signal_phase ? <span>信号相位：{marker.signal_phase}</span> : null}
      </div>
      {marker.raw_fill_timestamp_ms != null ? (
        <div className="mt-1 text-caption text-ink-3">
          原始 fill_timestamp：
          <span className="num">{marker.raw_fill_timestamp_ms}</span>
          {marker.raw_fill_time_label
            ? `（${marker.raw_fill_time_label}）`
            : ""}
          {marker.raw_decision_timestamp_ms != null ? (
            <>
              {" · "}decision_timestamp：
              <span className="num">{marker.raw_decision_timestamp_ms}</span>
            </>
          ) : null}
        </div>
      ) : null}
      {precision ? (
        <div className="mt-1 text-caption text-warning-text">{precision}</div>
      ) : null}
      {marker.notes.length > 0 ? (
        <div className="mt-1 text-caption text-ink-3">
          {marker.notes.join("；")}
        </div>
      ) : null}
    </li>
  );
}

export function PositionMarkerList({
  markers,
  title,
  emptyText = "当日无买卖点",
  highlightId = null,
  showHeader = true,
}: {
  markers: PositionChartMarker[];
  title: string;
  emptyText?: string;
  highlightId?: string | null;
  showHeader?: boolean;
}) {
  return (
    <section aria-label={title} className="space-y-2">
      {showHeader ? (
        <div className="flex items-center justify-between gap-2">
          <h4 className="text-body font-semibold text-ink">{title}</h4>
          <Badge tone="outline">{markers.length} 笔</Badge>
        </div>
      ) : null}
      {markers.length === 0 ? (
        <div className="text-caption text-ink-3">{emptyText}</div>
      ) : (
        <ul className="space-y-2">
          {markers.map((marker) => (
            <MarkerRow
              key={marker.id}
              marker={marker}
              highlighted={highlightId === marker.id}
            />
          ))}
        </ul>
      )}
    </section>
  );
}
