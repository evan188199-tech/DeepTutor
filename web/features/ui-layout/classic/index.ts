import dynamic from "next/dynamic";
import type { SidebarShellProps, UiLayoutSlots } from "../types";
import { ClassicSidebarFrame } from "./ClassicSidebarFrame";

/**
 * The UI as it ships on dev, frozen. Every file in this folder is a snapshot;
 * fixes that must reach classic users go into the shared code it renders.
 */
export const classicSlots: UiLayoutSlots = {
  SidebarShell: dynamic<SidebarShellProps>(
    () => import("./ClassicSidebarShell").then((module) => module.ClassicSidebarShell),
    { loading: ClassicSidebarFrame },
  ),
  PageBar: null,
  ResourcesHome: dynamic<object>(() => import("@/components/space/SpaceDashboard")),
  TabBar: null,
  ChatResume: null,
  LearningHome: dynamic(() =>
    import("./ClassicLearningDashboard").then((module) => module.ClassicLearningDashboard),
  ),
};
