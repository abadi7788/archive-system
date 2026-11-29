'use client';
import { useEffect, useState } from 'react';
import type { LocaleCode } from './types';
import { AI_TEXT } from '../lib/aiPolicyI18n';
import { GEMINI_TEXT } from '../lib/geminiI18n';

type Usage = { requests_today: number; daily_limit: number; enabled: boolean; system: { remaining: number } };
export default function AIUsageNotice({ token, locale, revision }: { token: string; locale: LocaleCode; revision: number }) {
  const [usage, setUsage] = useState<Usage | null>(null);
  useEffect(() => {
    let active = true;
    fetch('/api/v1/ai/usage', { headers: { Authorization: `Bearer ${token}` }, cache: 'no-store' })
      .then(async response => response.ok ? response.json() : null)
      .then(data => { if (active && Number.isInteger(data?.daily_limit)) setUsage(data); })
      .catch(() => { /* The action endpoint remains authoritative if the counter is unavailable. */ });
    return () => { active = false; };
  }, [token, revision]);
  const c = AI_TEXT[locale];
  if (!usage) return null;
  const message = !usage.enabled ? c.ai_disabled : usage.requests_today >= usage.daily_limit ? c.ai_user_limit : usage.system?.remaining === 0 ? c.ai_system_limit : '';
  return <div className="text-xs px-4 py-2 border-b border-slate-200 dark:border-slate-800 space-y-1" aria-label={c.title}>
    <p>{GEMINI_TEXT[locale].usage}: {usage.requests_today} / {usage.daily_limit} · {c.reset}</p>
    {message && <p role="status" className="text-amber-700 dark:text-amber-300">{message}</p>}
  </div>;
}
