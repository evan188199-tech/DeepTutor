'use client'

import { useAppShell } from '@/context/AppShellContext'

/** Reserve the classic rail while loading the optional layout. */
export function ClassicSidebarFrame() {
  const { sidebarCollapsed } = useAppShell()
  return (
    <div
      aria-hidden
      className={`h-dvh shrink-0 bg-[var(--secondary)] max-md:w-[220px] ${
        sidebarCollapsed ? 'w-[60px]' : 'w-[220px]'
      }`}
    />
  )
}
