import { act, fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { createBudgetDraft } from "@/features/chat/model/context-budget";
import { CHAT_CAPABILITIES } from "@/features/capabilities/presentation";
import ModeSuggestionBar, { suggestMode } from "@/components/chat/home/ModeSuggestionBar";

vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (s: string) => s }) }));
it("only recognizes a clear single intent", () => {
  expect(suggestMode("请帮我深入研究蛋白质")).toBe("deep_research");
  expect(suggestMode("Quiz me on fractions")).toBe("deep_question");
  expect(suggestMode("Please visualize a torus")).toBe("visualize");
  for (const input of ["Don't solve it", "Solve x and plot y", "请不要深度研究", "Explain why we solve equations", "Quiz me\nsolve x", "plot " + "x".repeat(1300)]) expect(suggestMode(input)).toBeNull();
});

it("waits for a preview and explicit acceptance and invalidates changed drafts", () => {
  const draft = createBudgetDraft();
  draft.update("Quiz me on fractions");
  const onAccept = vi.fn();
  const props = {draft,capabilities:CHAT_CAPABILITIES,label:(cap: {label:string})=>cap.label,onAccept};
  const view = render(<ModeSuggestionBar {...props} />);
  expect(screen.queryByText("Use this")).toBeNull();
  fireEvent.click(screen.getByText("Suggest a mode"));
  expect(screen.getByText("Use this")).toBeTruthy();
  expect(onAccept).not.toHaveBeenCalled();
  act(() => draft.update("Quiz me on geometry"));
  expect(screen.queryByText("Use this")).toBeNull();
  fireEvent.click(screen.getByText("Suggest a mode"));
  fireEvent.click(screen.getByText("Use this"));
  expect(onAccept).toHaveBeenCalledWith("deep_question");
  expect(draft.snapshot()).toBe("Quiz me on geometry");
  view.rerender(<ModeSuggestionBar {...props} capabilities={[]} />);
  fireEvent.click(screen.getByText("Suggest a mode"));
  expect(screen.queryByText("Use this")).toBeNull();
});
