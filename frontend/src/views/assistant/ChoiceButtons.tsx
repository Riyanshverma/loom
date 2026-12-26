import { useEffect, useRef } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import type { Clarification } from "../../api/assistantChat";

/**
 * What an answer asks in place of answering: one button per choice, in order, in a group
 * named by the question (`labelledBy`, its element's id). Beside each button, and as its
 * description, is the whole question it sends: the model wrote it, so the person reads it
 * before a click asks it as theirs. The recommended choice says so in its text. Tab moves
 * between the buttons, as in any row of them. `disabled`: the turn is not the newest, or
 * nothing can be asked now; `focus`: the turn just ended in the open panel, so the
 * recommended button takes the focus and Enter picks it (`focused` says it moved).
 */
export function ChoiceButtons({
  clarification,
  labelledBy,
  disabled,
  focus,
  focused,
  onChoose,
}: {
  clarification: Clarification;
  labelledBy: string;
  disabled: boolean;
  focus: boolean;
  focused: () => void;
  onChoose: (value: string) => void;
}) {
  const recommended = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!focus || disabled) return;
    recommended.current?.focus();
    focused();
  }, [focus, disabled, focused]);
  return (
    // biome-ignore lint/a11y/useSemanticElements: a row of buttons that each ask a question, not form fields, so not a fieldset
    <div role="group" aria-labelledby={labelledBy} className="mt-2 space-y-1.5" data-testid="assistant-choices">
      {clarification.choices.map((c, i) => {
        const asks = `${labelledBy}-${i}`;
        return (
          // Two choices never share a label (the server refuses that), but keyed by place.
          <div key={i} className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <Button
              ref={i === clarification.recommended ? recommended : undefined}
              type="secondary"
              htmlType="button"
              disabled={disabled}
              aria-describedby={asks}
              onClick={() => onChoose(c.value)}
            >
              {i === clarification.recommended ? `${c.label} · Recommended` : c.label}
            </Button>
            <span id={asks} className="text-xs text-text-muted break-words">
              {c.value}
            </span>
          </div>
        );
      })}
    </div>
  );
}
