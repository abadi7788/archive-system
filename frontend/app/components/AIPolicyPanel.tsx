'use client';
import { useCallback, useEffect, useState, type FormEvent } from 'react';
import type { LocaleCode } from './types';
import { GEMINI_TEXT } from '../lib/geminiI18n';
import { AI_TEXT } from '../lib/aiPolicyI18n';
import { getTranslations } from '../lib/i18n';
import { localizeApiError } from '../lib/errorLocalizer';

type Usage = { daily_limit: number; requests_today: number; remaining: number };
type UserPolicy = Usage & { id: string; username: string; full_name?: string; enabled: boolean; allow_system: boolean; has_personal_key: boolean };
type Policies = { system: Usage; users: UserPolicy[] };
const valid = (value: string) => value.trim() !== '' && Number.isInteger(Number(value)) && Number(value) >= 0 && Number(value) <= 1000000;

function UserAllowance({ row, locale, busy, save }: { row: UserPolicy; locale: LocaleCode; busy: boolean; save: (id: string, data: object) => void }) {
  const c = AI_TEXT[locale], t = getTranslations(locale);
  const [limit, setLimit] = useState(String(row.daily_limit));
  const [enabled, setEnabled] = useState(row.enabled), [allowSystem, setAllowSystem] = useState(row.allow_system);
  useEffect(() => { setLimit(String(row.daily_limit)); setEnabled(row.enabled); setAllowSystem(row.allow_system); }, [row.daily_limit, row.enabled, row.allow_system]);
  return <form className="rounded-xl border border-slate-200 dark:border-slate-700 p-4 space-y-3 min-w-0" aria-label={row.username}
    onSubmit={event => { event.preventDefault(); save(row.id, { daily_limit: Number(limit), enabled, allow_system: allowSystem }); }}>
    <h5 className="font-bold break-words">{row.full_name || row.username} <span className="text-xs text-slate-500">({row.username})</span></h5>
    <p className="text-xs">{GEMINI_TEXT[locale].usage}: {row.requests_today} / {row.daily_limit} · {GEMINI_TEXT[locale].remaining}: {row.remaining} · {row.has_personal_key ? c.personalKey : '—'}</p>
    <label className="block text-xs font-semibold">{c.userLimit}<input className="field mt-1" type="number" min={0} max={1000000} required dir="ltr" value={limit} onChange={event => setLimit(event.target.value)} /></label>
    <label className="flex gap-2 items-center text-sm"><input type="checkbox" checked={enabled} onChange={event => setEnabled(event.target.checked)} />{c.enabled}</label>
    <label className="flex gap-2 items-center text-sm"><input type="checkbox" checked={allowSystem} onChange={event => setAllowSystem(event.target.checked)} />{c.allowSystem}</label>
    <button type="submit" className="btn btn-muted text-xs" disabled={busy || !valid(limit)}>{t.saveChanges}</button>
  </form>;
}

export default function AIPolicyPanel({ token, locale }: { token: string; locale: LocaleCode }) {
  const c = AI_TEXT[locale], t = getTranslations(locale);
  const [data, setData] = useState<Policies | null>(null), [limit, setLimit] = useState('');
  const [busy, setBusy] = useState(false), [error, setError] = useState(''), [saved, setSaved] = useState(false);
  const request = useCallback(async (path = '', options: RequestInit = {}) => {
    const response = await fetch(`/api/v1/admin/ai-policy${path}`, { ...options, cache: 'no-store', headers: {
      Authorization: `Bearer ${token}`, 'Content-Type': 'application/json', 'Accept-Language': locale,
    } });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(localizeApiError(body.detail, response.status, locale, getTranslations(locale)));
    return body;
  }, [token, locale]);
  useEffect(() => {
    let active = true;
    setData(null); setError(''); setSaved(false);
    request().then(value => { if (active && Array.isArray(value.users) && value.system) { setData(value); setLimit(String(value.system.daily_limit)); } })
      .catch(e => { if (active) setError(e.message); });
    return () => { active = false; };
  }, [request]);
  async function save(path: string, payload: object) {
    setBusy(true); setError(''); setSaved(false);
    try {
      await request(path, { method: 'PATCH', body: JSON.stringify(payload) });
      const next = await request(); setData(next); setLimit(String(next.system.daily_limit)); setSaved(true);
    } catch (e: any) { setError(e.message || t.errorGeneric); }
    finally { setBusy(false); }
  }
  return <section className="card p-5 space-y-4" aria-label={c.title}>
    <h4 className="font-bold">{c.title}</h4>
    <p className="text-xs text-slate-600 dark:text-slate-300 leading-relaxed">{c.hint}</p>
    <p className="text-xs" dir="auto">{c.reset}</p>
    {error && <p role="alert" className="text-sm text-rose-700 dark:text-rose-300">{error}</p>}
    {saved && <p role="status" className="text-sm text-brand-700 dark:text-brand-300">{t.savedSuccess}</p>}
    {data && <>
      <form className="flex flex-wrap items-end gap-3" onSubmit={(event: FormEvent) => { event.preventDefault(); void save('', { daily_limit: Number(limit) }); }}>
        <label className="text-xs font-semibold">{c.installation}<input type="number" min={0} max={1000000} required className="field mt-1 !w-40" value={limit} dir="ltr" onChange={event => setLimit(event.target.value)} /></label>
        <button type="submit" className="btn btn-muted text-xs" disabled={busy || !valid(limit)}>{t.saveChanges}</button>
        <p className="text-xs">{GEMINI_TEXT[locale].usage}: {data.system.requests_today} / {data.system.daily_limit}</p>
      </form>
      <div className="grid gap-3 xl:grid-cols-2">{data.users.map(row => <UserAllowance key={row.id} row={row} locale={locale} busy={busy} save={(id, value) => void save(`/${id}`, value)} />)}</div>
    </>}
  </section>;
}
