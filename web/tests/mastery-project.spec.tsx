import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { attentionProject, AttentionProject } from "@/components/space/learning/AttentionProject";
import { GoalStep } from "@/components/space/learning/TopicWizardSteps";

vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key: string) => key, i18n: { language: "en" } }) }));

it("previews an editable project without submitting a goal", () => {
  const onUse = vi.fn();
  render(<AttentionProject onUse={onUse} />);
  fireEvent.click(screen.getByText(/Reproduce scaled/));
  expect(onUse).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", {name:"Use this"}));
  const goal = onUse.mock.calls[0][0];
  expect(goal).toContain("[0, 8]");
  expect(goal).toContain("1000");
  expect(goal.length).toBeLessThanOrEqual(2000);
  expect(attentionProject("zh-CN").steps).toHaveLength(4);
});

it("does not offer a template that would replace an existing learner draft", () => {
  render(<GoalStep goal="My existing goal" emoji="" onGoal={vi.fn()} onEmoji={vi.fn()} />);
  expect(screen.queryByText(/Reproduce scaled/)).toBeNull();
});
