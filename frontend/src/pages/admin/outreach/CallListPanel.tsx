/**
 * Today's call list: the best businesses with a phone number and no email
 * that is safe to use. Each opens the same script used elsewhere.
 */
import React, { useCallback, useEffect, useState } from 'react';
import { ChevronDown, ChevronUp, Loader2, Phone } from 'lucide-react';
import {
    getCallList, markCalled, updateProspect, type CallListEntry, type OutreachStatus,
} from '@/utils/outreachApi';
import { categoryLabel } from './constants';
import CallScriptPanel from './CallScriptPanel';

interface Props {
    /** Changes whenever the page reloads, so the list follows along. */
    refreshKey: number;
    onChanged: () => void;
}

export default function CallListPanel({ refreshKey, onChanged }: Props) {
    const [rows, setRows] = useState<CallListEntry[]>([]);
    const [open, setOpen] = useState(false);
    const [script, setScript] = useState<string | null>(null);
    const [busy, setBusy] = useState<string | null>(null);
    const [error, setError] = useState<string | null>(null);

    const load = useCallback(async () => {
        try {
            setRows(await getCallList());
            setError(null);
        } catch (err) {
            setError(err instanceof Error ? err.message : 'Could not load the call list.');
        }
    }, []);

    useEffect(() => { load(); }, [load, refreshKey]);

    const change = async (id: string, action: () => Promise<unknown>) => {
        setBusy(id);
        setError(null);
        try {
            await action();
            setScript((current) => (current === id ? null : current));
            await load();
            onChanged();
        } catch (err) {
            setError(err instanceof Error ? err.message : 'Could not save that.');
        } finally {
            setBusy(null);
        }
    };

    if (rows.length === 0 && !error) return null;

    return (
        <section aria-label="Call list" className="bg-white rounded-xl border border-gray-200 shadow-sm">
            <button type="button" onClick={() => setOpen(!open)} aria-expanded={open} className="w-full px-4 sm:px-6 py-3 flex items-center gap-3 text-left">
                <Phone className="w-4 h-4 text-sky-600" aria-hidden="true" />
                <span className="flex-1">
                    <span className="font-semibold text-gray-900">Worth a phone call today</span>
                    {rows.length > 0 && <span className="block text-xs text-gray-500">{rows.length} good businesses with a phone number but no email that is safe to use</span>}
                </span>
                {open ? <ChevronUp className="w-4 h-4 text-gray-400" /> : <ChevronDown className="w-4 h-4 text-gray-400" />}
            </button>
            {error && <div role="alert" className="px-6 py-2 bg-red-50 text-red-700 text-sm border-t border-red-100">{error}</div>}
            {open && (
                <ul className="border-t border-gray-100 divide-y divide-gray-100">
                    {rows.map((row) => (
                        <li key={row.id}>
                            <div className="px-4 sm:px-6 py-3 flex flex-wrap items-center gap-3 text-sm">
                                <div className="flex-1 basis-64 min-w-0">
                                    <div className="font-medium text-gray-900 truncate">{row.business_name}</div>
                                    <div className="text-xs text-gray-500">{categoryLabel(row.business_category)} · {row.reason}</div>
                                </div>
                                <button type="button" onClick={() => setScript(script === row.id ? null : row.id)} aria-expanded={script === row.id}
                                    aria-label={`Show the call script for ${row.business_name}, ${row.phone}`}
                                    className="inline-flex items-center gap-1.5 px-3 py-1.5 bg-sky-600 text-white rounded-lg font-medium hover:bg-sky-700">
                                    <Phone className="w-4 h-4" aria-hidden="true" /> {row.phone}
                                </button>
                                <button type="button" disabled={busy !== null} onClick={() => change(row.id, () => markCalled(row.id))}
                                    title="Takes them off this list for a week"
                                    aria-label={`No answer from ${row.business_name}`}
                                    className="inline-flex items-center gap-1.5 px-3 py-1.5 border border-gray-300 rounded-lg text-gray-700 hover:bg-gray-50 disabled:opacity-50">
                                    {busy === row.id && <Loader2 className="w-4 h-4 animate-spin" />} No answer
                                </button>
                            </div>
                            {script === row.id && (
                                <CallScriptPanel prospect={row} onClose={() => setScript(null)}
                                    onOutcome={(status: OutreachStatus) => change(row.id, () => updateProspect(row.id, { outreach_status: status }))} />
                            )}
                        </li>
                    ))}
                </ul>
            )}
        </section>
    );
}
