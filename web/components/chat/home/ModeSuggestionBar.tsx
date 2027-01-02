"use client";

import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import type { CapabilityDef } from "@/features/capabilities/presentation";
import type { createBudgetDraft } from "@/features/chat/model/context-budget";

// Only explicit requests. No remote prediction, chat history, or auto-send.
const actions = [
  ["deep_question", /^(?:quiz me\b|(?:make|create|generate) (?:a |an )?(?:quiz|test)\b|给我出题|出几道题|生成测验|考考我)/i],
  ["deep_research", /^(?:do (?:a )?deep research\b|research in depth\b|深入调研|深度研究|深入研究)/i],
  ["deep_solve", /^(?:solve\s+|解这道题|求解|解方程)/i],
  ["visualize", /^(?:visuali[sz]e\s+|plot\s+|可视化|绘制图表|画出函数)/i],
] as const;

export function suggestMode(text: string): string | null {
  if (text.length > 1200 || /[\r\n`]|(?:do not|don't|不要|别用|instead of)/i.test(text)) return null;
  const prompt = text.trim().replace(/^(?:please\s+|请(?:帮我)?|帮我)/i, "");
  const parts = prompt.split(/(?:\s+(?:and|then|or)\s+|[；;，,]|然后|或者|并且)/i);
  const matches = actions.filter(([, rule]) => parts.some(part => rule.test(part.trim())));
  return matches.length === 1 && matches[0][1].test(prompt) ? matches[0][0] : null;
}

type Props = {
  draft: ReturnType<typeof createBudgetDraft>;
  capabilities: CapabilityDef[];
  label: (mode: CapabilityDef) => string;
  onAccept: (value: string) => void;
};

export default function ModeSuggestionBar({ draft, capabilities, label, onAccept }: Props) {
  const { t } = useTranslation();
  const [choice, setChoice] = useState<string | null>();
  useEffect(() => draft.subscribe(() => setChoice(undefined)), [draft]);
  const mode = capabilities.find(cap => !cap.legacy && cap.value === choice);
  const clear = () => setChoice(undefined);
  return (
    <div className="mb-1 flex items-center justify-end gap-2 px-2 text-xs text-[var(--muted-foreground)]">
      {choice === undefined ? (
        <button type="button" className="hover:text-[var(--foreground)]" onClick={() => setChoice(suggestMode(draft.snapshot()))}>
          {t("Suggest a mode")}
        </button>
      ) : (
        <>
          <span role="status">{mode ? label(mode) : t("No matches")}</span>
          {mode && <button type="button" className="font-medium text-[var(--primary)]" onClick={() => {
            if (mode.value === suggestMode(draft.snapshot())) onAccept(mode.value);
            clear();
          }}>{t("Use this")}</button>}
          <button type="button" onClick={clear}>{t("Dismiss")}</button>
        </>
      )}
    </div>
  );
}
