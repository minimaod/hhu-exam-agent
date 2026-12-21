import { useCallback, useRef, useState } from "react";
import type { AdminRangeDays } from "../lib/adminApi";
import AdminDiagnostics, { type DiagnosticsFilterHint } from "./AdminDiagnostics";
import AdminEvalCenter from "./AdminEvalCenter";
import AdminOverview from "./AdminOverview";

type AdminTab = "overview" | "evals" | "diagnostics";

const RANGE_OPTIONS: Array<{ value: AdminRangeDays; label: string }> = [
  { value: 1, label: "今日" },
  { value: 7, label: "近 7 天" },
  { value: 30, label: "近 30 天" },
  { value: 0, label: "全部累计" },
];

const TABS: Array<{ key: AdminTab; label: string }> = [
  { key: "overview", label: "运营总览" },
  { key: "evals", label: "Agent 评测中心" },
  { key: "diagnostics", label: "轮次诊断与 Bad Case" },
];

/**
 * R013：管理员一体化看板外壳。
 * 统一托管时间窗口（今日 / 7 天 / 30 天 / 全部累计）与三 Tab 下钻联动。
 */
export default function AdminConsole() {
  const [activeTab, setActiveTab] = useState<AdminTab>("overview");
  const [days, setDays] = useState<AdminRangeDays>(7);
  const [refreshSeq, setRefreshSeq] = useState(0);
  const [diagHint, setDiagHint] = useState<DiagnosticsFilterHint | null>(null);
  const hintSeqRef = useRef(0);

  const openDiagnostics = useCallback(
    (filter?: {
      status?: string;
      scenarioTag?: string;
      badCaseOnly?: boolean;
      focusTarget?: { conversationId: string; requestId: string };
    }) => {
      hintSeqRef.current += 1;
      setDiagHint({
        status: filter?.status ?? "",
        scenarioTag: filter?.scenarioTag ?? "",
        badCaseOnly: filter?.badCaseOnly ?? false,
        focusTarget: filter?.focusTarget ?? null,
        seq: hintSeqRef.current,
      });
      setActiveTab("diagnostics");
    },
    [],
  );

  return (
    <div className="admin-console" data-testid="admin-console">
      <header className="admin-console-header">
        <div className="admin-console-title-row">
          <div>
            <p className="eyebrow">管理员后台 · 运营与评测一体化</p>
            <h1>运营数据与 Agent 评测看板</h1>
          </div>
          <div className="admin-toolbar">
            <div className="admin-chip-group" role="group" aria-label="统计时间范围">
              {RANGE_OPTIONS.map((opt) => (
                <button
                  key={opt.value}
                  type="button"
                  aria-pressed={days === opt.value}
                  className={days === opt.value ? "admin-chip is-active" : "admin-chip"}
                  onClick={() => setDays(opt.value)}
                >
                  {opt.label}
                </button>
              ))}
            </div>
            <button
              type="button"
              className="quiet-button"
              onClick={() => setRefreshSeq((n) => n + 1)}
            >
              刷新数据
            </button>
          </div>
        </div>

        <nav className="admin-tab-bar" role="tablist" aria-label="管理看板分区">
          {TABS.map((tab) => (
            <button
              key={tab.key}
              type="button"
              role="tab"
              aria-selected={activeTab === tab.key}
              className={activeTab === tab.key ? "admin-tab is-active" : "admin-tab"}
              onClick={() => setActiveTab(tab.key)}
            >
              {tab.label}
            </button>
          ))}
        </nav>
      </header>

      <div className="admin-console-body">
        {activeTab === "overview" && (
          <AdminOverview
            days={days}
            refreshSeq={refreshSeq}
            onOpenEvalCenter={() => setActiveTab("evals")}
            onOpenDiagnostics={openDiagnostics}
          />
        )}
        {activeTab === "evals" && (
          <AdminEvalCenter
            days={days}
            refreshSeq={refreshSeq}
            onOpenDiagnostics={openDiagnostics}
          />
        )}
        {activeTab === "diagnostics" && (
          <AdminDiagnostics
            days={days}
            embedded
            refreshSeq={refreshSeq}
            filterHint={diagHint}
          />
        )}
      </div>
    </div>
  );
}
