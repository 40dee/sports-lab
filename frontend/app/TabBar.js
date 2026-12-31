'use client';

import Link from 'next/link';
import { usePathname, useRouter } from 'next/navigation';
import { useTransition } from 'react';

const TABS = [
  ['/plays', 'Plays', '◎'],
  ['/combos', 'Combos', '⧉'],
  ['/results', 'Results', '▥'],
  ['/edges', 'Winning Edges', '▲'],
  ['/settings', 'Settings', '⚙'],
];

export default function TabBar() {
  const path = usePathname();
  return (
    <nav className="tabbar" aria-label="Main navigation">
      {TABS.map(([href, label, icon]) => (
        <Link key={href} href={href} aria-current={path === href ? 'page' : undefined}>
          <span aria-hidden="true">{icon}</span>{label}
        </Link>
      ))}
    </nav>
  );
}

export function Refresh() {
  const router = useRouter();
  const [pending, start] = useTransition();
  return (
    <button type="button" className="refresh" disabled={pending} onClick={() => start(() => router.refresh())}>
      {pending ? 'Refreshing…' : 'Refresh'}
    </button>
  );
}
