import { useId, useState } from "react";
import type { QuestionCard, QuestionCodeBlock } from "../lib/conversationsApi";
import MathText from "./MathText";

const TYPE_LABELS: Record<QuestionCard["question_type"], string> = {
  choice: "选择题",
  fill: "填空题",
  code: "编程题",
  solve: "解答题",
  proof: "证明题",
  judge: "判断题",
};

const STATE_LABELS: Record<QuestionCard["answer"]["state"], string> = {
  original: "原卷答案",
  missing: "原卷未提供答案",
  pending_review: "答案待核对",
  conflict: "答案存在冲突",
};

export type QuestionAction = "select" | "explain" | "view" | "exercise" | "record" | "answer";

type QuestionCardProps = {
  card: QuestionCard;
  busy?: boolean;
  compact?: boolean;
  onAction?: (action: QuestionAction, card: QuestionCard, answer?: string) => void;
};

function sourceTitle(card: QuestionCard): string {
  return card.source.paper_title ?? card.source.paper_id;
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
              <div className="mb-1 flex flex-wrap gap-2 text-xs text-emerald-700">
                {block.name ? <span>{block.name}</span> : null}
                {block.kind && block.kind !== "main" ? <span>类型：{({ helper: "辅助函数", function: "函数", example: "示例" } as Record<string, string>)[block.kind] ?? "参考代码"}</span> : null}
                {block.pages?.length || block.page != null ? (
                  <span>{pageLabel(block.pages) ?? `第 ${block.page} 页`}</span>
                ) : null}
                {block.depends_on?.length ? (
                  <span>依赖：{block.depends_on.join("、")}</span>
                ) : null}
              </div>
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

export function QuestionCardView({ card, busy, compact, onAction }: QuestionCardProps) {
  const groupId = useId();
  const identity = `${card.question_id}:${card.build_id}:${card.content_sha256}`;
  const [choiceDraft, setChoiceDraft] = useState({ identity, answer: "" });
  const [textDraft, setTextDraft] = useState({ identity, answer: "" });
  const picked = choiceDraft.identity === identity ? choiceDraft.answer : "";
  const draftAnswer = textDraft.identity === identity ? textDraft.answer : "";
  const setDraftAnswer = (value: string) => setTextDraft({ identity, answer: value });
  const hasChoiceOptions = card.question_type === "choice" && card.options.length > 0;
  const canAnswer = hasChoiceOptions && Boolean(onAction) && !card.review.stale;
  const statementAssets = card.assets.filter(
    (asset) => asset.page == null || card.pages.statement.includes(asset.page),
  );
  const revealed = Boolean(!compact && card.answer_revealed && card.answer_detail);
  const canTextAnswer = !compact && card.selected && Boolean(onAction) && !hasChoiceOptions && !revealed;
  const answerText = card.answer_detail?.text ?? "";
  const blocks = card.code_blocks ?? [];
  const examples = card.code_examples ?? [];
  const solutions = card.independent_solutions ?? [];
  const statementPage = card.source_url ? card.pages.statement[0] : undefined;
  const hasPageLinks = Boolean(card.source_url && (statementPage !== undefined || card.pages.answer.length));
  const showSourceDetails = hasPageLinks || card.source.may_show_answer;
  const paperFallback = statementPage === undefined && card.source.download_url ? (
    <a className="text-river underline-offset-2 hover:underline"
      href={card.source.download_url} target="_blank" rel="noreferrer">
      查看原卷
    </a>
  ) : null;
  return (
    <article id={`question-${identity}`} className="lesson-sheet min-w-0">
      <header className="sheet-meta mb-3">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <span className="sheet-badge">
            第 {card.number_label} 题 · {TYPE_LABELS[card.question_type]}
          </span>
          <span className="max-w-full break-words text-xs text-slate-600">
            {sourceTitle(card)}
            {card.source.academic_year ? ` · ${card.source.academic_year}` : ""}
          </span>
          {card.knowledge_points?.length ? (
            <ul className="flex flex-wrap gap-1.5">
              {card.knowledge_points.map((point) => (
                <li
                  key={point.slug}
                  className="rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-xs text-slate-600"
                >
                  <MathText text={point.name} />
                </li>
              ))}
            </ul>
          ) : null}
        </div>
        <div className="flex flex-wrap items-center gap-1.5 text-xs text-slate-500">
          <span className="rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5">
            {STATE_LABELS[card.answer.state]}
          </span>
          {card.review.stale ? (
            <span className="rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-amber-700">
              题目内容已变化
            </span>
          ) : null}
        </div>
      </header>

      <div className="min-w-0 space-y-3 overflow-x-auto">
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
                    onChange={() => setChoiceDraft({ identity, answer: option.label })} />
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
          本题结构化选项暂缺，请点击下方“查看题面原页”或“查看原卷”核对选项后，在下方输入你选择的答案提交核对。
        </p>
      ) : null}

      {canAnswer ? (
        <div className="mt-3 flex flex-wrap items-center gap-3">
          <button type="button" disabled={busy || !picked}
            className="primary-button"
            onClick={() => { if (picked) onAction?.("answer", card, picked); }}>
            提交并讲解
          </button>
          <span className="text-xs text-slate-500">{picked ? `已选 ${picked}` : "请选择一个选项"}</span>
        </div>
      ) : null}

      {canTextAnswer ? (
        <form
          className="mt-4 space-y-2.5"
          onSubmit={(event) => {
            event.preventDefault();
            const trimmed = draftAnswer.trim();
            if (!trimmed || busy) return;
            onAction?.("answer", card, trimmed);
            setDraftAnswer("");
          }}
        >
          <div>
            <label
              htmlFor={`q-ans-${groupId}`}
              className="block text-xs font-medium text-slate-600"
            >
              你的答案
            </label>
            <input
              id={`q-ans-${groupId}`}
              type="text"
              value={draftAnswer}
              onChange={(event) => setDraftAnswer(event.target.value)}
              disabled={busy}
              placeholder="输入你的答案，提交后帮你核对"
              aria-label="输入你的答案"
              className="field-control"
            />
          </div>
          <div className="flex flex-wrap items-center gap-3">
            <button
              type="submit"
              disabled={busy || !draftAnswer.trim()}
              className="primary-button disabled:opacity-50"
            >
              提交核对
            </button>
            <span className="text-xs text-slate-400">
              也可以直接在下方输入框发送文字或点 + 上传手写照片作答。
            </span>
          </div>
        </form>
      ) : null}

      {!compact && onAction ? (
        <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-slate-100 pt-2.5">
          {!card.selected ? (
            <button
              type="button"
              className="primary-button"
              disabled={busy}
              onClick={() => onAction("select", card)}
            >
              选这道题
            </button>
          ) : null}
          <button
            type="button"
            className="rounded-lg border border-river/40 px-3 py-1.5 text-xs text-river disabled:opacity-50"
            disabled={busy}
            onClick={() => onAction("explain", card)}
          >
            讲解这道题
          </button>
          {card.answer.available && !revealed ? (
            <button
              type="button"
              className="rounded-lg border border-slate-300 px-3 py-1.5 text-xs text-slate-700 disabled:opacity-50"
              disabled={busy}
              onClick={() => onAction("view", card)}
            >
              查看参考答案
            </button>
          ) : null}
          <button
            type="button"
            className="rounded-lg border border-slate-300 px-3 py-1.5 text-xs text-slate-700 disabled:opacity-50"
            disabled={busy}
            onClick={() => onAction("exercise", card)}
          >
            生成一道变式
          </button>
          <button
            type="button"
            className="rounded-lg border border-slate-300 px-3 py-1.5 text-xs text-slate-700 disabled:opacity-50"
            disabled={busy}
            onClick={() => onAction("record", card)}
          >
            保存到错题本
          </button>
        </div>
      ) : null}

      <div className="mt-3 space-y-1.5 border-t border-slate-100 pt-2.5 text-xs text-slate-500">
        {(pageLabel(card.pages.statement) || pageLabel(card.pages.answer) || (!showSourceDetails && paperFallback)) ? (
          <div className="flex flex-wrap items-center gap-2">
            {pageLabel(card.pages.statement) ? (
              <span className="text-slate-400">
                题面{pageLabel(card.pages.statement)}
              </span>
            ) : null}
            {pageLabel(card.pages.answer) ? (
              <span className="text-slate-400">
                答案{pageLabel(card.pages.answer)}
              </span>
            ) : null}
            {!showSourceDetails && paperFallback}
          </div>
        ) : null}

        {showSourceDetails ? (
          <details className="pt-0.5">
            <summary className="cursor-pointer select-none text-xs text-slate-500 hover:text-slate-700">
              原卷与答案页（点击展开）
            </summary>
            <div className="mt-1.5 space-y-1.5">
              {hasPageLinks || paperFallback ? (
                <nav className="flex flex-wrap gap-3 text-river" aria-label="原始来源页">
                  {paperFallback}
                  {statementPage !== undefined ? (
                    <a href={`${card.source_url}&kind=statement&page=${statementPage}&download=true`}
                      className="underline underline-offset-2">下载原卷</a>
                  ) : null}
                  {card.source_url && (["statement", "answer"] as const).flatMap((kind) =>
                    card.pages[kind].map((page) => (
                      <a key={`${kind}-${page}`} target="_blank" rel="noreferrer"
                        className="underline underline-offset-2"
                        href={`${card.source_url}&kind=${kind}&page=${page}#page=${page}`}>
                        查看{kind === "statement" ? "题面" : "答案"}原页 · 第 {page} 页
                      </a>
                    )),
                  )}
                </nav>
              ) : null}
              {card.source.may_show_answer ? (
                <p className="text-amber-700">
                  原卷可能包含答案页。{hasPageLinks && "打开题目原页会记录本题已查看含答案原卷。"}建议先自己作答。
                </p>
              ) : null}
            </div>
          </details>
        ) : null}

        {card.source_views?.length ? (
          <p>
            已查看原卷来源：{card.source_views.map((view) =>
              `${view.kind === "statement" ? "题面" : "答案"}第 ${view.page} 页（${new Date(view.viewed_at).toLocaleString("zh-CN")}）`,
            ).join("；")}
          </p>
        ) : null}
      </div>

      {revealed ? (
        <details data-question-answer className="lesson-disclosure">
          <summary className="cursor-pointer text-xs font-medium text-emerald-800">参考答案（已查看，点击展开）</summary>
          <div className="flex flex-wrap items-center justify-between gap-2">
            {card.answer_revealed ? (
              <span className="text-xs text-emerald-700">本题答案已在本会话开放
              {card.answer_revealed_at
                ? ` · ${new Date(card.answer_revealed_at).toLocaleString("zh-CN")}`
                : ""}</span>
            ) : null}
          </div>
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
      ) : card.answer.state === "missing" ? (
        <p className="mt-3 rounded-lg bg-slate-50 px-3 py-2 text-xs text-slate-500">
          这份原卷没有提供参考答案，可以让我先讲解，再一起核对。
        </p>
      ) : null}
    </article>
  );
}

export function QuestionResultList({
  cards,
  status,
  message,
  busy,
  onAction,
}: {
  cards: QuestionCard[];
  status?: string | null;
  message?: string | null;
  busy?: boolean;
  onAction?: (action: QuestionAction, card: QuestionCard, answer?: string) => void;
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
            <QuestionCardView card={card} compact={!card.selected} busy={busy} onAction={onAction} />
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
