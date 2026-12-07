import { useId, useRef, useState } from "react";
import type { AttachmentInput, AttachmentView, QuestionCard, QuestionCodeBlock } from "../lib/conversationsApi";
import AnswerForm from "./AnswerForm";
import type { ExerciseDraftImage } from "./ExerciseCard";
import MathText from "./MathText";
import { ProcessImageDrafts, ProcessImageInputs } from "./ProcessImagePicker";

const TYPE_LABELS: Record<QuestionCard["question_type"], string> = {
  choice: "选择题",
  fill: "填空题",
  code: "编程题",
  solve: "解答题",
  proof: "证明题",
  judge: "判断题",
};

export type QuestionAction = "select" | "explain" | "view" | "exercise" | "record" | "answer";
export const questionCardKey = (card: QuestionCard) =>
  `${card.question_id}:${card.build_id}:${card.content_sha256}`;

export type QuestionContinuation = { requestId: string; answer: string; solution: string; attachments?: AttachmentView[] };
export type StudyPlanQuestionPosition = { unit: number; total: number; topic: string; canPracticeAfterReveal?: boolean };
export type OnQuestionAction = (
  action: QuestionAction, card: QuestionCard, answer?: string, solutionText?: string, attachments?: AttachmentInput[],
) => void;
export type QuestionImageControls = {
  images?: Readonly<Record<string, ExerciseDraftImage[]>>;
  notices?: Readonly<Record<string, string | null>>;
  blocked?: boolean;
  add: (key: string, files: File[], limit: number) => void;
  remove: (key: string, localId: string) => void;
  retry: (key: string, localId: string) => void;
};

type QuestionCardProps = {
  card: QuestionCard;
  busy?: boolean;
  compact?: boolean;
  continuation?: QuestionContinuation;
  planPosition?: StudyPlanQuestionPosition;
  onAction?: OnQuestionAction;
  processImages?: QuestionImageControls;
};

function sourceTitle(card: QuestionCard): string {
  const title = card.source.paper_title || card.source.paper_id;
  const year = card.source.academic_year;
  const normalizeYear = (value: string) => value.replace(/\s/gu, "").replace(/[‐‑–—－至]/gu, "-");
  return year && !normalizeYear(title).includes(normalizeYear(year))
    ? `${title} · ${year}`
    : title;
}

function isCodePlaceholder(text: string | null | undefined): boolean {
  const value = (text ?? "").trim();
  return !value || /^\[?参考代码\]?$/.test(value) || value === "见代码块";
}

function pageLabel(pages: number[] | undefined): string | null {
  return pages?.length ? pages.map((page) => `第 ${page} 页`).join("、") : null;
}

function AssetImage({
  card,
  asset,
}: {
  card: QuestionCard;
  asset: QuestionCard["assets"][number];
}) {
  const [failed, setFailed] = useState(false);
  if (failed) {
    return (
      <p className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
        题图加载失败，可打开原卷
        {asset.page != null ? `第 ${asset.page} 页` : ""}核对。
      </p>
    );
  }
  return (
    <img
      src={asset.url}
      alt={asset.description ?? `第 ${card.number_label} 题题面图`}
      className="max-h-80 max-w-full rounded-lg border border-slate-200 object-contain"
      loading="lazy"
      onError={() => setFailed(true)}
    />
  );
}

function CodeBlocks({
  blocks,
  annotations,
}: {
  blocks: QuestionCodeBlock[];
  annotations: QuestionCard["code_annotations"];
}) {
  const groups = new Map<string, QuestionCodeBlock[]>();
  blocks.forEach((block, index) => {
    const key = block.method_label
      || (block.method != null ? `方法 ${block.method}` : "参考代码");
    const entry = groups.get(key) ?? [];
    entry.push({ ...block, block_id: block.block_id ?? `block-${index}` });
    groups.set(key, entry);
  });
  return (
    <div className="mt-2 space-y-3">
      {Array.from(groups.entries()).map(([label, items]) => (
        <section key={label} className="space-y-2">
          <h5 className="text-xs font-medium text-emerald-800">{label}</h5>
          {items.map((block) => (
            <div key={block.block_id ?? block.text.slice(0, 40)}>
              {(block.name || block.pages?.length || block.page != null) ? (
                <div className="mb-1 flex flex-wrap gap-2 text-xs text-emerald-700">
                  {block.name ? <span>{block.name}</span> : null}
                  {block.pages?.length || block.page != null ? (
                    <span>{pageLabel(block.pages) ?? `第 ${block.page} 页`}</span>
                  ) : null}
                </div>
              ) : null}
              <pre className="overflow-x-auto rounded-lg bg-slate-900 px-3 py-2 text-xs leading-6 text-slate-100">
                {block.text}
              </pre>
            </div>
          ))}
        </section>
      ))}
      {annotations?.length ? (
        <ul className="space-y-1 text-xs leading-5 text-emerald-800">
          {annotations.map((item, index) => (
            <li key={`${item.role ?? "annotation"}-${index}`}>
              {item.role ? `${item.role}：` : ""}
              {item.text}
              {item.page != null ? `（第 ${item.page} 页）` : ""}
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}

export function QuestionCardView({ card, busy, compact, continuation, planPosition, onAction, processImages }: QuestionCardProps) {
  const groupId = useId();
  const identity = questionCardKey(card);
  const draftKey = continuation ? `${identity}:${continuation.requestId}` : identity;
  const [choiceDraft, setChoiceDraft] = useState({ key: draftKey, answer: continuation?.answer ?? "" });
  const [textDraft, setTextDraft] = useState({ key: draftKey, answer: continuation?.answer ?? "" });
  const [stepsVisibility, setStepsVisibility] = useState<{ key: string; continuation?: QuestionContinuation; open: boolean }>();
  const stepsOpen = stepsVisibility?.key === identity && stepsVisibility.continuation === continuation
    ? stepsVisibility.open : Boolean(continuation);
  const answerPanel = useRef<HTMLDetailsElement>(null);
  const [openAnswerKey, setOpenAnswerKey] = useState<string | null>(null);
  const [excludedPhotos, setExcludedPhotos] = useState<{ key: string; ids: string[] }>();
  const picked = choiceDraft.key === draftKey ? choiceDraft.answer : continuation?.answer ?? "";
  const draftAnswer = textDraft.key === draftKey ? textDraft.answer : continuation?.answer ?? "";
  const draftSolution = continuation?.solution ?? "";
  const hasChoiceOptions = card.question_type === "choice" && card.options.length > 0;
  const isPlanChoice = Boolean(planPosition && card.question_type === "choice");
  const photoControls = card.question_type !== "choice" ? processImages : undefined;
  const photoKey = `question:${identity}`;
  const photoDrafts = photoControls?.images?.[photoKey] ?? [];
  const excludedPhotoIds = excludedPhotos?.key === draftKey ? excludedPhotos.ids : [];
  const retainedPhotos = (continuation?.attachments ?? []).filter((item) => item.role === "solution" &&
    !excludedPhotoIds.includes(item.id) && !photoDrafts.some(({ uploadedId }) => uploadedId === item.id));
  const photos = [
    ...retainedPhotos.map(({ id, url }) => ({ localId: id, uploadedId: id, previewUrl: url, status: "ready" as const })),
    ...photoDrafts,
  ];
  const readyPhotos: AttachmentInput[] = photos.flatMap(({ uploadedId, status }) =>
    uploadedId && status === "ready" ? [{ id: uploadedId, role: "solution" }] : []);
  const photosPending = photos.some(({ status }) => status !== "ready");
  const canAddPhotos = photoControls && !busy && !photoControls.blocked && photos.length < 2;
  const addPhotos = (files: File[]) => {
    if (!canAddPhotos) return;
    setStepsVisibility({ key: identity, continuation, open: true });
    photoControls.add(photoKey, files, 2 - retainedPhotos.length);
  };
  const canAnswer = hasChoiceOptions && Boolean(onAction) && !card.review.stale;
  const statementAssets = card.assets.filter(
    (asset) => asset.page == null || card.pages.statement.includes(asset.page),
  );
  const revealed = Boolean(!compact && card.answer_revealed && card.answer_detail);
  const canTextAnswer = !compact && card.selected && Boolean(onAction) && !card.review.stale &&
    (!isPlanChoice || !hasChoiceOptions) &&
    (Boolean(continuation) || (!hasChoiceOptions && (!revealed || planPosition?.canPracticeAfterReveal)));
  const statementPage = card.pages.statement[0];
  const statementUrl = card.source_url && statementPage
    ? `${card.source_url}&kind=statement&page=${statementPage}`
    : null;
  const downloadUrl = !card.source.may_show_answer || card.answer_revealed
    ? card.source.download_url
    : null;
  const answerText = card.answer_detail?.text ?? "";
  const blocks = card.code_blocks ?? [];
  const examples = card.code_examples ?? [];
  const solutions = card.independent_solutions ?? [];
  const referenceAction = revealed ? (
    <button type="button" className="answer-form-action" aria-controls={`q-reference-${groupId}`}
      aria-expanded={openAnswerKey === identity}
      onClick={() => { if (answerPanel.current) answerPanel.current.open = !answerPanel.current.open; }}>
      {openAnswerKey === identity ? "收起参考答案" : "展开参考答案"}
    </button>
  ) : !compact && card.answer.available && onAction ? (
    <button type="button" className="answer-form-action" disabled={busy} aria-label="查看参考答案"
      onClick={() => onAction("view", card)}>
      不会做？<span>查看参考答案</span>
    </button>
  ) : null;
  return (
    <article id={`question-${identity}`} className="rounded-2xl practice-sheet question-sheet">
      <header className="sheet-meta">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <span className="sheet-badge">
            第 {card.number_label} 题 · {TYPE_LABELS[card.question_type]}
          </span>
          {planPosition && (
            <span className="question-unit text-xs">
              第 {planPosition.unit}/{planPosition.total} 单元 · {planPosition.topic}
            </span>
          )}
        </div>
        {card.review.stale ? (
          <p className="text-xs text-amber-800">题目内容已更新，请重新查找后再作答。</p>
        ) : null}
        <details className="question-source">
          <summary className="cursor-pointer text-xs font-medium">题目出处</summary>
          <p className="break-words text-xs text-slate-700">{sourceTitle(card)}</p>
          <div className="flex flex-wrap gap-x-3 gap-y-1 text-xs">
            {statementUrl && (
              <a className="text-river underline" href={statementUrl} target="_blank" rel="noreferrer">
                查看题面原页{card.source.may_show_answer ? "（可能含答案）" : ""}
              </a>
            )}
            {downloadUrl && <a className="text-river underline" href={downloadUrl}>下载原卷</a>}
          </div>
          {card.knowledge_points?.length ? (
            <ul className="flex flex-wrap gap-x-3 gap-y-1 text-xs text-slate-600" aria-label="考点">
              {card.knowledge_points.map((point) => <li key={point.slug}><MathText text={point.name} /></li>)}
            </ul>
          ) : null}
        </details>
      </header>

      <div className="min-w-0 space-y-3">
        <p className="lesson-statement break-words"><MathText text={card.statement} /></p>

        {card.formulas.length ? (
          <ul className="formula-stage max-w-full overflow-x-auto">
            {card.formulas.map((formula, index) => (
              <li key={`${formula.text}-${index}`} className="font-mono text-sm">
                <MathText text={formula.text} forceMath display />
              </li>
            ))}
          </ul>
        ) : null}

        {card.code_lines.length ? (
          <pre className="overflow-x-auto rounded-lg bg-slate-900 px-3 py-2 text-xs leading-6 text-slate-100">
            {card.code_lines.join("\n")}
          </pre>
        ) : null}

        {statementAssets.length ? (
          <div className="space-y-2">
            {statementAssets.map((asset) => (
              <AssetImage key={asset.asset_id} card={card} asset={asset} />
            ))}
          </div>
        ) : null}
      </div>

      {card.options.length ? (
        <ul className="mt-3 space-y-1.5">
          {card.options.map((option) => (
            <li key={option.label} className="text-sm text-slate-700">
              <label className={`flex gap-2 rounded-lg px-2 py-1.5 ${canAnswer ? "cursor-pointer hover:bg-slate-50" : ""} ${picked === option.label ? "bg-river/10 ring-1 ring-river/40" : ""}`}>
                {canAnswer ? (
                  <input type="radio" name={groupId} value={option.label}
                    aria-label={`${option.label}. ${option.text}`}
                    checked={picked === option.label} disabled={busy}
                    className="mt-1 accent-river"
                    onChange={() => setChoiceDraft({ key: draftKey, answer: option.label })} />
                ) : null}
                <span className="font-medium text-slate-500">{option.label}.</span>
                <span className="min-w-0 whitespace-pre-wrap break-words"><MathText text={option.text} /></span>
              </label>
            </li>
          ))}
        </ul>
      ) : null}

      {card.question_type === "choice" && card.options.length === 0 ? (
        <p className="mt-3 rounded-lg bg-amber-50 px-3 py-2 text-xs text-amber-800">
          {statementUrl || downloadUrl ? "请在题目出处查看选项，再填写答案。" : "这道题暂时缺少选项。"}
        </p>
      ) : null}

      {canAnswer && !canTextAnswer ? (
        <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
          <button type="button" disabled={busy || !picked}
            className="primary-button"
            onClick={() => { if (picked) onAction?.("answer", card, picked); }}>
            {isPlanChoice ? "核对答案" : "提交并讲解"}
          </button>
          {referenceAction}
        </div>
      ) : null}

      {canTextAnswer ? (
        <AnswerForm
          answer={!hasChoiceOptions ? {
            id: `q-ans-${groupId}`, value: draftAnswer, disabled: busy,
            onChange: (event) => setTextDraft({ key: draftKey, answer: event.target.value }),
            onPaste: photoControls ? (event) => {
              const files = Array.from(event.clipboardData.files).filter(({ type }) => type.startsWith("image/"));
              if (!files.length) return;
              event.preventDefault();
              addPhotos(files);
            } : undefined,
          } : undefined}
          submitLabel={photos.some(({ status }) => status === "uploading") ? "正在上传过程图…" : "提交作答并评价"}
          submitDisabled={busy || photosPending || (!(hasChoiceOptions ? picked : draftAnswer).trim() && !readyPhotos.length)}
          onSubmit={(event) => {
            event.preventDefault();
            const trimmed = (hasChoiceOptions ? picked : draftAnswer).trim();
            const trimmedSolution = draftSolution.trim();
            if (busy || photosPending || (!trimmed && !readyPhotos.length)) return;
            if (readyPhotos.length) {
              onAction?.("answer", card, trimmed, trimmedSolution || undefined, readyPhotos);
            } else if (trimmedSolution) {
              onAction?.("answer", card, trimmed, trimmedSolution);
            } else {
              onAction?.("answer", card, trimmed);
            }
          }}
          actions={(
            <>
              {photoControls && (
                <button type="button" className="answer-form-action" disabled={busy}
                  aria-expanded={stepsOpen} aria-controls={`q-steps-${groupId}`}
                  onClick={() => setStepsVisibility({ key: identity, continuation, open: !stepsOpen })}>
                  {stepsOpen ? "收起步骤" : "上传步骤图片"}
                </button>
              )}
              {referenceAction}
            </>
          )}
        >
          {photoControls && (
            <div id={`q-steps-${groupId}`} hidden={!stepsOpen} className="space-y-2" aria-label="步骤图片">
              <ProcessImageInputs camera onFiles={addPhotos} disabled={!canAddPhotos} />
              {draftSolution && <p className="text-xs text-slate-600">已保留原有文字步骤。</p>}
              <ProcessImageDrafts images={photos} notice={photoControls.notices?.[photoKey]} busy={busy}
                blocked={photoControls.blocked} onRetry={(id) => photoControls.retry(photoKey, id)}
                onRemove={(id) => {
                  const photo = photos.find(({ localId }) => localId === id);
                  if (photo?.uploadedId) setExcludedPhotos({ key: draftKey, ids: [...excludedPhotoIds, photo.uploadedId] });
                  photoControls.remove(photoKey, id);
                }} />
            </div>
          )}
        </AnswerForm>
      ) : null}

      {!compact && !canTextAnswer && !canAnswer && (referenceAction || (!card.selected && onAction)) ? (
        <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
          {!card.selected && onAction ? (
            <button
              type="button"
              className="primary-button"
              disabled={busy}
              onClick={() => onAction("select", card)}
            >
              选这道题
            </button>
          ) : null}
          {referenceAction}
        </div>
      ) : null}

      {revealed ? (
        <details key={identity} id={`q-reference-${groupId}`} ref={answerPanel} data-question-answer className="lesson-answer"
          onToggle={(event) => setOpenAnswerKey(event.currentTarget.open ? identity : null)}>
          <summary hidden>参考答案（已查看，点击展开）</summary>
          {card.source_url && card.pages.answer[0] && (
            <a className="text-xs text-river underline" href={`${card.source_url}&kind=answer&page=${card.pages.answer[0]}`} target="_blank" rel="noreferrer">
              查看答案原页
            </a>
          )}
          {!isCodePlaceholder(answerText) ? (
            <p className="mt-1 whitespace-pre-wrap text-sm leading-6 text-emerald-900">
              <MathText text={answerText} />
            </p>
          ) : null}
          {card.reference_code?.trim() && !blocks.length ? (
            <pre className="mt-2 overflow-x-auto rounded-lg bg-slate-900 px-3 py-2 text-xs leading-6 text-slate-100">
              {card.reference_code}
            </pre>
          ) : null}
          {blocks.length ? <CodeBlocks blocks={blocks} annotations={card.code_annotations} /> : null}
          {blocks.length && card.reference_code?.trim() ? (
            <details className="mt-2 text-xs text-emerald-800">
              <summary className="cursor-pointer">完整参考代码</summary>
              <pre className="mt-2 overflow-x-auto rounded-lg bg-slate-900 px-3 py-2 text-xs leading-6 text-slate-100">
                {card.reference_code}
              </pre>
            </details>
          ) : null}
          {examples.length ? (
            <div className="mt-2 space-y-2">
              <h5 className="text-xs font-medium text-emerald-800">示例</h5>
              {examples.map((example, index) => (
                <pre
                  key={`${example.slice(0, 30)}-${index}`}
                  className="overflow-x-auto rounded-lg bg-slate-900 px-3 py-2 text-xs leading-6 text-slate-100"
                >
                  {example}
                </pre>
              ))}
            </div>
          ) : null}
          {solutions.length ? (
            <div className="mt-2 space-y-2">
              <h5 className="text-xs font-medium text-emerald-800">其他解法</h5>
              {solutions.map((solution, index) => (
                <div key={`${solution.author ?? "solution"}-${index}`} className="text-xs text-emerald-900">
                  {solution.author ? <p className="font-medium">{solution.author}</p> : null}
                  <p className="whitespace-pre-wrap leading-6"><MathText text={solution.text} /></p>
                  {solution.note ? <p className="text-emerald-700">{solution.note}</p> : null}
                </div>
              ))}
            </div>
          ) : null}
          {card.answer_detail?.note ? (
            <p className="mt-2 text-xs text-emerald-700">{card.answer_detail.note}</p>
          ) : null}
        </details>
      ) : null}

      {!compact && onAction && (
        <details className="mt-3">
          <summary className="answer-form-action cursor-pointer">更多操作</summary>
          <div className="mt-2 flex flex-wrap gap-2">
            <button type="button" className="quiet-button" disabled={busy} onClick={() => onAction("explain", card)}>讲解这道题</button>
            <button type="button" className="quiet-button" disabled={busy} onClick={() => onAction("exercise", card)}>生成一道变式</button>
            <button type="button" className="quiet-button" disabled={busy} onClick={() => onAction("record", card)}>保存到错题本</button>
          </div>
        </details>
      )}
    </article>
  );
}

export function QuestionResultList({
  cards,
  status,
  message,
  busy,
  onAction,
  continuations,
  planPositions,
  processImages,
}: {
  cards: QuestionCard[];
  status?: string | null;
  message?: string | null;
  busy?: boolean;
  continuations?: ReadonlyMap<string, QuestionContinuation>;
  planPositions?: ReadonlyMap<string, StudyPlanQuestionPosition>;
  onAction?: OnQuestionAction;
  processImages?: QuestionImageControls;
}) {
  if (!cards.length) {
    return message ? (
      <p className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
        {message}
      </p>
    ) : null;
  }
  const single = cards.length === 1;
  return (
    <section className="space-y-2">
      {!single ? (
        <h4 className="text-xs font-medium text-slate-500">
          相关真题（共 {cards.length} 道）{status === "ok" ? "" : `（${message ?? "部分结果"}）`}
        </h4>
      ) : null}
      {cards.map((card, index) => (
        <div key={`${card.question_id}:${card.build_id}:${card.content_sha256}`} className="flex items-start gap-2">
          {!single ? (
            <span className="mt-2 w-10 shrink-0 text-center text-xs text-slate-400">
              第 {index + 1} 道
            </span>
          ) : null}
          <div className="min-w-0 flex-1">
            <QuestionCardView card={card} compact={!card.selected} busy={busy} onAction={onAction}
              continuation={continuations?.get(questionCardKey(card))}
              planPosition={planPositions?.get(questionCardKey(card))} processImages={processImages} />
            {!card.selected ? <div className="mt-1 flex flex-wrap gap-2">
              <button
                type="button"
                className="primary-button"
                disabled={busy}
                onClick={() => onAction?.("select", card)}
              >
                选第 {index + 1} 道题
              </button>
              <button
                type="button"
                className="rounded-lg border border-river/40 px-3 py-1.5 text-xs text-river disabled:opacity-50"
                disabled={busy}
                onClick={() => onAction?.("explain", card)}
              >
                直接讲解
              </button>
            </div> : null}
          </div>
        </div>
      ))}
    </section>
  );
}

export default QuestionCardView;
