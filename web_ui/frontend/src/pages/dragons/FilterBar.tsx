import { useState } from "react";
import type { DragonFilters, ReviewCaliber } from "../../api/dragons";
import { Section } from "../../components/Section";
import { Select, TextField } from "../../components/Select";
import { Skeleton } from "../../components/Skeleton";
import {
  IconChevronDown,
  IconChevronUp,
  IconRefresh,
  IconSearch,
} from "../../components/icons";
import { IconSliders } from "../../components/icons-extra";
import {
  dragonStatusOptions,
  effectiveCaliber,
  normalizeDragonStatus,
  STRICT_ONLY_STATUSES,
} from "../../lib/caliber";

interface Props {
  filters: DragonFilters;
  count: number | null;
  onChange: (patch: Partial<DragonFilters>) => void;
  onSearch: () => void;
  onReset: () => void;
  loading?: boolean;
}

export { STRICT_ONLY_STATUSES };

const CALIBER_OPTIONS = [
  { value: "strict", label: "严格口径" },
  { value: "loose", label: "宽松口径" },
];

export function FilterBar({ filters, count, onChange, onSearch, onReset, loading = false }: Props) {
  const [advOpen, setAdvOpen] = useState(false);
  const caliber = effectiveCaliber(filters.review_caliber);
  const statusOptions = dragonStatusOptions(caliber);
  const statusValue = normalizeDragonStatus(filters.status, caliber);

  const onCaliberChange = (value: string) => {
    const nextCaliber: ReviewCaliber = value === "loose" ? "loose" : "strict";
    const patch: Partial<DragonFilters> = { review_caliber: nextCaliber };
    if (nextCaliber === "loose" && STRICT_ONLY_STATUSES.has(filters.status ?? "")) {
      patch.status = "";
    }
    onChange(patch);
  };

  return (
    <Section
      title="筛选"
      description="修改条件后点击查询；回车亦触发"
      right={
        loading ? (
          <span className="inline-flex items-center gap-2">
            <Skeleton className="skeleton-inline" style={{ width: 46 }} />
            <span className="sr-only" role="status">
              正在加载明细条数
            </span>
          </span>
        ) : (
          <span className="text-body text-ink-2">
            共 <span className="num text-ink">{count ?? "—"}</span> 条
          </span>
        )
      }
      bodyClassName="px-4 py-3.5 sm:px-[18px]"
    >
      <div className="grid grid-cols-2 gap-x-3 gap-y-3 md:grid-cols-4 xl:grid-cols-8">
        <Select
          label="口径"
          value={caliber}
          options={CALIBER_OPTIONS}
          onChange={onCaliberChange}
        />
        <Select
          label="状态"
          value={statusValue}
          options={statusOptions}
          onChange={(value) => onChange({ status: value })}
        />
        <TextField
          label="入选起"
          type="date"
          value={(filters.date_from as string) ?? ""}
          onChange={(value) => onChange({ date_from: value })}
        />
        <TextField
          label="入选止"
          type="date"
          value={(filters.date_to as string) ?? ""}
          onChange={(value) => onChange({ date_to: value })}
        />
        <TextField
          label="收益 ≥ %"
          value={(filters.return_min as string) ?? ""}
          placeholder="下限"
          onChange={(value) => onChange({ return_min: value })}
          onEnter={onSearch}
        />
        <TextField
          label="收益 ≤ %"
          value={(filters.return_max as string) ?? ""}
          placeholder="上限"
          onChange={(value) => onChange({ return_max: value })}
          onEnter={onSearch}
        />
        <TextField
          label="回撤 ≥ %"
          value={(filters.drawdown_min as string) ?? ""}
          placeholder="下限"
          onChange={(value) => onChange({ drawdown_min: value })}
          onEnter={onSearch}
        />
        <TextField
          label="回撤 ≤ %"
          value={(filters.drawdown_max as string) ?? ""}
          placeholder="上限"
          onChange={(value) => onChange({ drawdown_max: value })}
          onEnter={onSearch}
        />
      </div>

      {advOpen ? (
        <div className="mt-3 grid grid-cols-2 gap-x-3 gap-y-3 border-t border-hairline pt-3 md:grid-cols-4 xl:grid-cols-7">
          <TextField
            label="代码"
            value={(filters.code as string) ?? ""}
            placeholder="600519"
            onChange={(value) => onChange({ code: value })}
            onEnter={onSearch}
          />
          <TextField
            label="名称"
            value={(filters.name as string) ?? ""}
            placeholder="贵州茅台"
            onChange={(value) => onChange({ name: value })}
            onEnter={onSearch}
          />
          <TextField
            label="综合分 ≥"
            value={(filters.score_min as string) ?? ""}
            placeholder="下限"
            onChange={(value) => onChange({ score_min: value })}
            onEnter={onSearch}
          />
          <TextField
            label="综合分 ≤"
            value={(filters.score_max as string) ?? ""}
            placeholder="上限"
            onChange={(value) => onChange({ score_max: value })}
            onEnter={onSearch}
          />
          <TextField
            label="版本 ≥"
            value={(filters.version_min as string) ?? ""}
            placeholder="0.2"
            onChange={(value) => onChange({ version_min: value })}
            onEnter={onSearch}
          />
          <TextField
            label="版本 ≤"
            value={(filters.version_max as string) ?? ""}
            placeholder="0.2.4"
            onChange={(value) => onChange({ version_max: value })}
            onEnter={onSearch}
          />
        </div>
      ) : null}

      {/* 操作行始终在区块最底部：展开更多筛选后，查询/重置/收起仍在下方可达。 */}
      <div className="mt-3 flex flex-wrap items-center justify-end gap-2">
        <button type="button" className="btn btn-primary" onClick={onSearch}>
          <IconSearch size={14} />
          查询
        </button>
        <button type="button" className="btn btn-ghost" onClick={onReset}>
          <IconRefresh size={14} />
          重置
        </button>
        <button
          type="button"
          className="btn btn-subtle"
          onClick={() => setAdvOpen((prev) => !prev)}
        >
          <IconSliders size={14} />
          更多筛选
          {advOpen ? <IconChevronUp size={13} /> : <IconChevronDown size={13} />}
        </button>
      </div>
    </Section>
  );
}
