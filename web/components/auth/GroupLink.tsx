"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useState } from "react";
import { Users } from "lucide-react";
import { useTranslation } from "react-i18next";
import { apiFetch, apiUrl } from "@/shared/api/client";
import Tooltip from "@/shared/ui/Tooltip";

import { useAuthStatus } from "@/hooks/useAuthStatus";

/**
 * Sidebar entry for people who lead a group.
 *
 * Leads are ordinary users, so this is deliberately not gated on `isAdmin`.
 * A user who leads nothing sees nothing: the endpoint returns only the groups
 * the caller leads.
 */
export function GroupLink({ collapsed = false }: { collapsed?: boolean }) {
  const pathname = usePathname();
  const { t } = useTranslation();
  const { enabled } = useAuthStatus();
  const [leadsGroup, setLeadsGroup] = useState(false);

  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    // Only "is the list non-empty" matters here, so this goes through the
    // shared client rather than the group module: importing the group client
    // would pull it into the app shell, which every route pays for.
    void apiFetch(apiUrl("/api/multi-user/groups"))
      .then((response) => (response.ok ? response.json() : null))
      .then((body: { groups?: unknown } | null) => {
        if (!cancelled) setLeadsGroup(Array.isArray(body?.groups) && body.groups.length > 0);
      })
      .catch(() => {
        // Unresolvable: no link. The page still enforces everything server-side.
      });
    return () => {
      cancelled = true;
    };
  }, [enabled, pathname]);

  if (!enabled || !leadsGroup) return null;

  const active = pathname.startsWith("/groups");
  const tone = active
    ? "bg-[var(--primary)]/10 text-[var(--primary)]"
    : "text-[var(--muted-foreground)] hover:bg-[var(--background)]/50 hover:text-[var(--foreground)]";

  const link = (
    <Link
      href="/groups"
      aria-label={t("Teams")}
      className={`rounded-lg ${tone} ${
        collapsed
          ? "p-2 transition-colors"
          : "flex w-full items-center gap-2.5 px-3 py-2 text-[13.5px] transition-colors"
      }`}
    >
      <Users size={16} strokeWidth={1.5} />
      {!collapsed && <span>{t("Teams")}</span>}
    </Link>
  );

  if (!collapsed) return link;
  return (
    <Tooltip label={t("Teams")} side="right">
      {link}
    </Tooltip>
  );
}
