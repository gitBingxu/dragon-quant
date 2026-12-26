// Review 口径（严格 / 宽松）到物理字段的映射。
//
// 服务端 /api/dragons 已按所选口径完成筛选、排序与派生状态；前端只在渲染
// 与客户端排序时把「逻辑字段」映射到行内对应字段，不写 if strict/loose 分支。

import type { Dragon, ReviewCaliber } from "../api/dragons";

/** 逻辑字段键：两种口径共用，渲染/排序时经 CALIBER_FIELD 取物理列。 */
export type CaliberField =
  | "buy_date"
  | "buy_price"
  | "max_return_5d"
  | "max_drawdown_5d"
  | "max_return_hold_days"
  | "status";

export const CALIBER_FIELD: Record<
  ReviewCaliber,
  Record<CaliberField, keyof Dragon>
> = {
  strict: {
    buy_date: "strict_buy_date",
    buy_price: "strict_buy_price",
    max_return_5d: "strict_max_return_5d",
    max_drawdown_5d: "strict_max_drawdown_5d",
    max_return_hold_days: "strict_max_return_hold_days",
    status: "derived_status",
  },
  loose: {
    buy_date: "buy_date",
    buy_price: "buy_price",
    max_return_5d: "max_return_5d",
    max_drawdown_5d: "max_drawdown_5d",
    max_return_hold_days: "max_return_hold_days",
    status: "derived_status",
  },
};

/** 前端固定 v2：仅显式 loose 才宽松，其余按严格口径。 */
export function effectiveCaliber(caliber?: ReviewCaliber): ReviewCaliber {
  return caliber === "loose" ? "loose" : "strict";
}

// 选股明细的状态默认与选项；后端 derived_status 是唯一精确真源，前端只做展示筛。
export const DEFAULT_DRAGON_STATUS = "completed";
export const STRICT_ONLY_STATUSES = new Set(["pending_recompute", "cannot_evaluate"]);
export const DRAGON_STATUS_OPTIONS = [
  { value: "completed", label: "已完成" },
  { value: "", label: "全部状态" },
  { value: "pending", label: "待回测" },
  { value: "pending_recompute", label: "待重算" },
  { value: "cannot_evaluate", label: "无法评估" },
  { value: "no_entry", label: "无介入" },
  { value: "error", label: "失败" },
];
const DRAGON_STATUS_VALUES = new Set(DRAGON_STATUS_OPTIONS.map((option) => option.value));

export function dragonStatusOptions(caliber: ReviewCaliber) {
  return caliber === "loose"
    ? DRAGON_STATUS_OPTIONS.filter((option) => !STRICT_ONLY_STATUSES.has(option.value))
    : DRAGON_STATUS_OPTIONS;
}

export function dragonStatusLabel(status: string): string {
  return (
    DRAGON_STATUS_OPTIONS.find((option) => option.value === status)?.label ??
    (status || "全部状态")
  );
}

export function normalizeDragonStatus(
  status: unknown,
  caliber: ReviewCaliber
): string {
  const value = typeof status === "string" ? status : DEFAULT_DRAGON_STATUS;
  if (!DRAGON_STATUS_VALUES.has(value)) return DEFAULT_DRAGON_STATUS;
  if (caliber === "loose" && STRICT_ONLY_STATUSES.has(value)) return "";
  return value;
}

/** 与原表状态渲染同源：优先服务端 derived_status，旧数据回退 review_status。 */
export function displayStatus(row: Dragon): string | null {
  return row.derived_status != null ? row.derived_status : row.review_status;
}

export function filterDragonsByStatus(rows: Dragon[], status: string): Dragon[] {
  if (!status) return rows;
  return rows.filter((row) => displayStatus(row) === status);
}

export function caliberField(
  caliber: ReviewCaliber,
  field: CaliberField
): keyof Dragon {
  return CALIBER_FIELD[caliber][field];
}

/** 逻辑排序键 → 物理字段；非口径字段（code/rank/…）原样返回。 */
export function resolveSortField(
  caliber: ReviewCaliber,
  key: string
): keyof Dragon {
  const mapped = CALIBER_FIELD[caliber] as Record<string, keyof Dragon>;
  return mapped[key] ?? (key as keyof Dragon);
}
