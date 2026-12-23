import { useEffect, useState } from "react";
import {
  buildPaperAbsoluteDownloadUrl,
  copyTextToClipboard,
  type InAppBrowserKind,
  type PaperItem,
} from "../lib/papersApi";
import { formatExamDate, type DownloadState } from "../lib/display";

type PaperCardProps = {
  paper: PaperItem;
  cardKey?: string;
  download?: DownloadState | null;
  inAppBrowser?: InAppBrowserKind;
  onDownload: (paper: PaperItem, cardKey?: string) => void;
  onCheckDownload?: (paper: PaperItem, cardKey?: string) => void;
  onAskAi?: (paper: PaperItem) => void;
  onAnalyzePaper?: (paper: PaperItem) => void;
  askAiLabel?: string;
};

const EXAM_TYPE_LABELS: Record<PaperItem["exam_type"], string> = {
  midterm: "期中",
  final: "期末",
  other: "其他",
};

function formatAcademicYear(value: string): string {
  return value === "未标注" ? "—" : `${value} 学年`;
}

/** 一条试卷：展示目录信息并提供下载/打开入口。 */
export default function PaperCard({
  paper,
  cardKey,
  download,
  inAppBrowser = null,
  onDownload,
  onCheckDownload,
  onAskAi,
  onAnalyzePaper,
  askAiLabel = "去 AI 复习这门课",
}: PaperCardProps) {
  const [copyState, setCopyState] = useState<"idle" | "copied" | "fallback">("idle");

  useEffect(() => {
    setCopyState("idle");
  }, [paper.id, download?.phase]);

  const examDate = formatExamDate(paper.exam_date);
  const yearKnown = paper.academic_year !== "未标注";
  const downloading = download?.phase === "downloading";
  const checking = download?.phase === "checking";
  const failed = download?.phase === "error";
  const inAppOpened = download?.phase === "in_app_opened";
  const busy = downloading || checking;
  const absoluteDownloadUrl = buildPaperAbsoluteDownloadUrl(paper);

  function triggerDownload() {
    if (cardKey !== undefined) {
      onDownload(paper, cardKey);
    } else {
      onDownload(paper);
    }
  }

  function triggerCheck() {
    if (!onCheckDownload) {
      triggerDownload();
      return;
    }
    if (cardKey !== undefined) {
      onCheckDownload(paper, cardKey);
    } else {
      onCheckDownload(paper);
    }
  }

  async function handleCopyPaperLink() {
    const ok = await copyTextToClipboard(absoluteDownloadUrl);
    setCopyState(ok ? "copied" : "fallback");
  }

  const buttonLabel = inAppBrowser
    ? checking
      ? "正在检查…"
      : failed
        ? "重新打开"
        : "打开原始 PDF"
    : downloading
      ? "正在下载…"
      : failed
        ? "重新下载"
        : "下载原始 PDF";

  return (
    <li className="paper-index-row">
      <span
        className={`paper-year${yearKnown ? "" : " is-unknown"}`}
        title={yearKnown ? undefined : "学年未标注"}
      >
        {formatAcademicYear(paper.academic_year)}
      </span>
      <div className="paper-description">
        <h3>{paper.title}</h3>
        <p>{paper.course}</p>
      </div>
      <span className="paper-kind"><span className="sheet-badge">{EXAM_TYPE_LABELS[paper.exam_type]}</span></span>
      <span
        className={`paper-date${examDate.known ? "" : " is-unknown"}`}
        title={examDate.known ? `考试日期：${examDate.text}` : undefined}
      >
        {examDate.text}
      </span>
      <div className="paper-row-actions">
        {onAnalyzePaper && (
          <button
            type="button"
            className="primary-button paper-analyze-btn"
            onClick={() => onAnalyzePaper(paper)}
          >
            AI 拆考点
          </button>
        )}
        <button type="button" className="quiet-button paper-download" disabled={busy} onClick={triggerDownload}>
          {buttonLabel}
        </button>
      </div>
      {download?.phase === "triggered" && download.message && (
        <div role="status" className="paper-feedback paper-feedback-row">
          <span>{download.message}</span>
          {onAskAi && (
            <button
              type="button"
              className="paper-feedback-link"
              onClick={() => onAskAi(paper)}
            >
              {askAiLabel}
            </button>
          )}
        </div>
      )}
      {inAppOpened && (
        <div role="status" className="paper-feedback paper-inapp-panel">
          <p>
            {download?.probeResult === "unverified"
              ? "服务响应正常（当前浏览器无法预检文件内容），请再次点击上方「打开原始 PDF」，或复制本卷下载链接到系统浏览器。"
              : download?.checkedOk
                ? "原卷检查正常，请再次点击上方「打开原始 PDF」，或复制本卷下载链接到系统浏览器。"
                : "已尝试打开原卷；若无法查看或需要保存，请点右上角「⋯」在浏览器中打开，或复制本卷下载链接到系统浏览器。"}
          </p>
          <div className="paper-inapp-actions">
            <button
              type="button"
              className="quiet-button"
              onClick={() => void handleCopyPaperLink()}
            >
              {copyState === "copied" ? "已复制试卷下载链接" : "复制试卷下载链接"}
            </button>
            <button
              type="button"
              className="quiet-button"
              disabled={checking}
              onClick={triggerCheck}
            >
              检查原卷状态
            </button>
            {onAskAi && (
              <button
                type="button"
                className="paper-feedback-link"
                onClick={() => onAskAi(paper)}
              >
                {askAiLabel}
              </button>
            )}
          </div>
          {copyState === "fallback" && (
            <div className="paper-copy-fallback">
              <p>当前环境不支持一键复制，请长按全选下方链接后到系统浏览器打开：</p>
              <input
                type="text"
                readOnly
                value={absoluteDownloadUrl}
                aria-label="试卷下载链接"
                className="field-control paper-copy-input"
                onFocus={(event) => event.currentTarget.select()}
              />
            </div>
          )}
        </div>
      )}
      {checking && (
        <p role="status" className="paper-feedback">正在检查原卷是否可用…</p>
      )}
      {download?.phase === "error" && download.message && (
        <p role="alert" className="paper-feedback inline-alert">{download.message}</p>
      )}
    </li>
  );
}
