"use client";

import { useTranslation } from "react-i18next";

const protocol = "Scale the dot products by dividing them by the square root of the key dimension. Apply softmax and take the weighted sum of the values.";

export function attentionProject(language: string) {
  const zh = /^zh(?:-|$)/i.test(language);
  return zh ? {
    title: "用 Python 复现缩放点积注意力",
    steps: [
      "读英文说明，写出伪代码，并说明为什么要先缩放。 " + protocol,
      "推导 p = exp(x)/(exp(x)+exp(y))，在 x = y = 0 处计算 p 及两个偏导数。",
      "实现 Python 函数。键维度为 4，点积为 [0, 2 ln(3)]，值为 [2, 6]。提交两个权重和加权输出。",
      "让缩放后的分数同时增加 1000 和减少 1000。对照原输出，解释并修复数值不稳定。",
    ],
    review: "每个里程碑先检查我的作品，再推进。最后用 [0, 8] 替换值向量，复盘预测、实测结果和代码修改。",
  } : {
    title: "Reproduce scaled dot-product attention in Python",
    steps: [
      "Translate this protocol into pseudocode and explain why scaling comes first. " + protocol,
      "For p = exp(x)/(exp(x)+exp(y)), derive p and both partial derivatives at x = y = 0.",
      "Implement a Python function with key dimension 4, dot products [0, 2 ln(3)] and values [2, 6]. Submit both weights and the weighted output.",
      "Shift both scaled scores by +1000, then by -1000. Compare with the original output and fix any numerical instability.",
    ],
    review: "Review my work at each milestone before advancing. Finally substitute values [0, 8] and compare my prediction, test results and code changes.",
  };
}

export function AttentionProject({ onUse }: { onUse: (goal: string) => void }) {
  const { t, i18n } = useTranslation();
  const { title, steps, review } = attentionProject(i18n?.language ?? "en");
  const goal = [title, ...steps.map((step, i) => String(i + 1) + ". " + step), review].join("\n");
  return (
    <details className="mt-2 text-xs text-[var(--muted-foreground)]">
      <summary className="cursor-pointer hover:text-[var(--foreground)]">{t("Project")} · {title}</summary>
      <ol className="mt-2 list-decimal space-y-1 pl-5 leading-5">{steps.map(step => <li key={step}>{step}</li>)}</ol>
      <p className="mt-2 leading-5">{review}</p>
      <button type="button" className="mt-2 rounded-lg border px-3 py-1.5 text-[var(--foreground)]" onClick={() => onUse(goal)}>{t("Use this")}</button>
    </details>
  );
}
