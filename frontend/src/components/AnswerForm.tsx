import type { ComponentPropsWithRef, FormEventHandler, ReactNode } from "react";

type AnswerField = Pick<ComponentPropsWithRef<"input">, "disabled" | "onChange" | "onPaste" | "ref"> & {
  id: string;
  value: string;
};

type AnswerFormProps = {
  answer?: AnswerField;
  onSubmit: FormEventHandler<HTMLFormElement>;
  submitLabel: string;
  submitDisabled?: boolean;
  notice?: ReactNode;
  answerActions?: ReactNode;
  actions?: ReactNode;
  children?: ReactNode;
};

export default function AnswerForm({
  answer, onSubmit, submitLabel, submitDisabled, notice, answerActions, actions, children,
}: AnswerFormProps) {
  return (
    <form data-question-response onSubmit={onSubmit} className="mt-4 space-y-3">
      {notice}
      {answer && (
        <div>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <label htmlFor={answer.id} className="block text-xs font-medium text-slate-600">最终答案</label>
            {answerActions}
          </div>
          <input {...answer} type="text" className="field-control"
            placeholder="请输入最终答案，例如：x = 2 或 1/2" />
        </div>
      )}
      {children}
      <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
        <button type="submit" disabled={submitDisabled} className="primary-button">{submitLabel}</button>
        {actions && <div className="flex flex-wrap items-center gap-3">{actions}</div>}
      </div>
    </form>
  );
}
