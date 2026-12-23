import PaperCard from "./PaperCard";
import type { InAppBrowserKind, PaperItem } from "../lib/papersApi";
import type { QueryKind, ResultEvent } from "../lib/queryApi";
import type { DownloadState, DownloadStates } from "../lib/display";

type QueryResultProps = {
  result: ResultEvent;
  downloads?: DownloadStates;
  cardKeyPrefix?: string;
  inAppBrowser?: InAppBrowserKind;
  /** 同一段文字已在上方自然语言回复中出现时不再重复。 */
  showMessage?: boolean;
  onDownload: (paper: PaperItem, cardKey?: string) => void;
  onCheckDownload?: (paper: PaperItem, cardKey?: string) => void;
  onAnalyzePaper?: (paper: PaperItem) => void;
};

type NonFoundKind = Exclude<QueryKind, "found">;

const NON_FOUND_COPY: Record<NonFoundKind, { title: string; hint: string }> = {
  empty: {
    title: "没有匹配的试卷",
    hint: "可以换一种课程写法，或检查目录里是否已经登记这份资料。",
  },
  clarification: {
    title: "还需要补充课程",
    hint: "例如直接输入“我要复习高数”，再说明期中或期末。",
  },
  unsupported: {
    title: "当前还不支持",
    hint: "当前支持按课程和期中/期末/其他查询、下载原文件。",
  },
};

function resolveCardDownload(
  downloads: DownloadStates | undefined,
  paperId: string,
  cardKey: string | undefined,
): DownloadState | null {
  if (!downloads) {
    return null;
  }
  if (cardKey && downloads[cardKey]) {
    return downloads[cardKey];
  }
  const byId = downloads[paperId];
  if (!byId) {
    return null;
  }
  // 聊天里同一份卷出现多次时，微信/QQ 直开兼容提示只跟随本次点击的卡片。
  if (cardKey && (byId.phase === "in_app_opened" || byId.phase === "checking")) {
    return null;
  }
  return byId;
}

/** 一份已保存或刚返回的查询结果；实时结果与会话历史共用。 */
export default function QueryResult({
  result,
  downloads,
  cardKeyPrefix,
  inAppBrowser = null,
  showMessage = true,
  onDownload,
  onCheckDownload,
  onAnalyzePaper,
}: QueryResultProps) {
  if (result.kind === "found") {
    return (
      <section className="turn-archive">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <h3 className="text-sm font-semibold text-ink">查询结果</h3>
          <p className="text-xs text-slate-500">共 {result.total} 份</p>
        </div>
        {showMessage && (
          <p className="mt-1 text-sm leading-6 text-slate-700">{result.message}</p>
        )}
        <ul className="paper-index mt-3">
          {result.items.map((paper) => {
            const cardKey = cardKeyPrefix ? `${cardKeyPrefix}:${paper.id}` : undefined;
            return (
              <PaperCard
                key={paper.id}
                paper={paper}
                cardKey={cardKey}
                download={resolveCardDownload(downloads, paper.id, cardKey)}
                inAppBrowser={inAppBrowser}
                onDownload={onDownload}
                onCheckDownload={onCheckDownload}
                onAnalyzePaper={onAnalyzePaper}
              />
            );
          })}
        </ul>
      </section>
    );
  }

  const copy = NON_FOUND_COPY[result.kind];

  return (
    <div className="reading-note">
      <p className="text-sm font-semibold text-ink">{copy.title}</p>
      {showMessage && (
        <p className="mt-1 text-sm leading-6 text-slate-700">{result.message}</p>
      )}
      <p className="mt-2 text-xs leading-5 text-slate-500">{copy.hint}</p>
    </div>
  );
}
