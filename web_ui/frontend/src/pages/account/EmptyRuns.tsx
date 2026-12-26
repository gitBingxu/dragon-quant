import { Section } from "../../components/Section";
import { IconPlus } from "../../components/icons";
import { IconTrendUp } from "../../components/icons-extra";
import { Link } from "../../router";

export function EmptyRuns({ onCreate }: { onCreate: () => void }) {
  return (
    <Section className="overflow-hidden">
      <div className="flex flex-col items-center gap-3 px-6 py-14 text-center">
        <div className="grid h-12 w-12 place-items-center rounded-2xl border border-hairline bg-brand-soft text-brand-bright">
          <IconTrendUp size={22} />
        </div>
        <h2 className="text-title font-semibold text-ink">还没有操盘回测记录</h2>
        <p className="max-w-[440px] text-body leading-relaxed text-ink-2">
          新建一条回测批次：选择日期范围与初始资金，系统将按操盘策略逐日撮合并输出权益曲线、
          回撤、交割单、持仓批次与决策时间线。没有账户回测时也可独立查看选股策略效果。
        </p>
        <div className="mt-1 flex flex-wrap items-center justify-center gap-2">
          <button type="button" className="btn btn-primary" onClick={onCreate}>
            <IconPlus size={15} />
            新建回测
          </button>
          <Link to="/strategies" className="btn btn-ghost">
            操盘策略配置
          </Link>
          <Link to="/" className="btn btn-ghost">
            查看选股表现
          </Link>
        </div>
      </div>
    </Section>
  );
}
