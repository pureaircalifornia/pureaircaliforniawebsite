/**
 * Review the four emails, edit the first and start the sequence. The copy is
 * written for this prospect's industry and role; the compliance footer is
 * shown but is added by the server so it cannot be removed.
 */
import React, { useEffect, useRef, useState } from 'react';
import { Loader2, Send, X } from 'lucide-react';
import {
    previewEmail, sendOutreachEmail,
    type EmailPreview, type Prospect,
} from '@/utils/outreachApi';
import { SEQUENCE_STEPS } from './constants';

interface Props {
    prospect: Prospect;
    onClose: () => void;
    onSent: () => void;
}

export default function EmailComposer({ prospect, onClose, onSent }: Props) {
    const [step, setStep] = useState(0);
    const [preview, setPreview] = useState<EmailPreview | null>(null);
    const [subject, setSubject] = useState('');
    const [body, setBody] = useState('');
    // The first email, edits included, while a follow-up is being looked at.
    const draft = useRef<EmailPreview | null>(null);
    const [loading, setLoading] = useState(true);
    const [sending, setSending] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [result, setResult] = useState<{ ok: boolean; message: string } | null>(null);

    useEffect(() => {
        let cancelled = false;
        if (step === 0 && draft.current) {
            setPreview(draft.current);
            setSubject(draft.current.subject);
            setBody(draft.current.body);
            setError(null);
            setLoading(false);
            return undefined;
        }
        setLoading(true);
        // Nothing of the email shown before may be left to send by mistake.
        setPreview(null);
        setError(null);
        setResult(null);
        previewEmail(prospect.id, step)
            .then((data) => {
                if (cancelled) return;
                setPreview(data);
                setSubject(data.subject);
                setBody(data.body);
            })
            .catch((err) => { if (!cancelled) setError(err instanceof Error ? err.message : 'Could not load the email.'); })
            .finally(() => { if (!cancelled) setLoading(false); });
        return () => { cancelled = true; };
    }, [prospect.id, step]);

    const show = (next: number) => {
        if (step === 0 && preview) draft.current = { ...preview, subject, body };
        setStep(next);
    };

    const send = async () => {
        if (!prospect.contact_email || !preview || preview.step !== 0) return;
        setSending(true);
        setResult(null);
        try {
            const response = await sendOutreachEmail({
                prospect_id: prospect.id,
                to_email: prospect.contact_email,
                to_name: prospect.contact_name || undefined,
                subject,
                body,
            });
            setResult({ ok: response.success, message: response.message });
            if (response.success) onSent();
        } catch (err) {
            setResult({ ok: false, message: err instanceof Error ? err.message : 'Could not start the emails.' });
        } finally {
            setSending(false);
        }
    };

    const words = body.trim() ? body.trim().split(/\s+/).length : 0;
    const blocked = preview?.blocked_reason;
    // Once it has started, the button stays off.
    const done = result?.ok === true;
    const isFirst = step === 0;

    return (
        <div className="px-6 py-4 bg-emerald-50/60 border-t border-emerald-100">
            <div className="flex justify-between items-center mb-3">
                <h3 className="font-semibold text-gray-900 text-sm">Email to {prospect.contact_name || prospect.business_name}</h3>
                <button onClick={onClose} aria-label="Close email composer" className="text-gray-400 hover:text-gray-600"><X className="w-4 h-4" /></button>
            </div>

            <div role="tablist" aria-label="Sequence step" className="flex flex-wrap gap-2 mb-3">
                {SEQUENCE_STEPS.map((name, index) => (
                    <button key={name} role="tab" aria-selected={step === index} onClick={() => show(index)}
                        className={`px-3 py-1.5 rounded-full text-xs font-medium border transition-colors ${step === index ? 'bg-emerald-600 text-white border-emerald-600' : 'bg-white text-gray-600 border-gray-200 hover:border-emerald-300'}`}>
                        {index + 1}. {name}
                        {index < (prospect.sequence_step ?? 0) && ' ✓'}
                    </button>
                ))}
            </div>

            {loading ? (
                <div className="flex items-center gap-2 py-4 text-gray-500 text-sm"><Loader2 className="w-4 h-4 animate-spin" /> Writing the email…</div>
            ) : (
                <div className="space-y-3">
                    {blocked && <div role="alert" className="p-3 rounded-lg text-sm bg-red-50 border border-red-200 text-red-700">{blocked}</div>}
                    <div className="text-sm text-gray-700">
                        <span className="text-xs font-medium text-gray-500">To </span>
                        {prospect.contact_email || <span className="text-red-600">No email yet. Add one under Edit.</span>}
                    </div>
                    <div>
                        <label htmlFor={`subject-${prospect.id}`} className="text-xs font-medium text-gray-600 block mb-1">Subject</label>
                        <input id={`subject-${prospect.id}`} type="text" value={subject} readOnly={!isFirst} maxLength={200} onChange={(e) => setSubject(e.target.value)}
                            className="w-full px-3 py-2 border rounded-lg text-sm bg-white" />
                    </div>
                    <div>
                        <div className="flex justify-between items-baseline mb-1">
                            <label htmlFor={`body-${prospect.id}`} className="text-xs font-medium text-gray-600">Message</label>
                            <span className={`text-xs ${words > 150 ? 'text-amber-600' : 'text-gray-400'}`}>
                                {words} words{words > 150 ? ' · shorter emails get more replies' : ''}
                            </span>
                        </div>
                        <textarea id={`body-${prospect.id}`} value={body} readOnly={!isFirst} onChange={(e) => setBody(e.target.value)} rows={14}
                            className="w-full px-3 py-2 border rounded-lg text-sm leading-relaxed bg-white" />
                        <pre className="mt-1 px-3 py-2 text-xs text-gray-500 bg-white/70 border border-dashed border-gray-200 rounded-lg whitespace-pre-wrap font-sans">
                            {preview?.footer}
                        </pre>
                        <p className="text-[11px] text-gray-400 mt-1">The address and unsubscribe line above are added to every email automatically and are required by law.</p>
                    </div>
                    {error && <p role="alert" className="text-sm text-red-600">{error}</p>}
                    {result && (
                        <div role="status" className={`p-3 rounded-lg text-sm ${result.ok ? 'bg-green-100 text-green-800' : 'bg-red-100 text-red-700'}`}>{result.message}</div>
                    )}

                    {isFirst ? (
                        <div className="flex flex-wrap items-center gap-2">
                            <button onClick={send} disabled={sending || done || preview?.step !== 0 || !!blocked || !prospect.contact_email || !subject.trim() || !body.trim()}
                                className="flex items-center gap-2 px-5 py-2.5 bg-emerald-600 text-white rounded-lg text-sm font-medium hover:bg-emerald-700 disabled:opacity-50 transition-colors">
                                {sending ? <Loader2 className="w-4 h-4 animate-spin" /> : <Send className="w-4 h-4" />}
                                Start with this email
                            </button>
                            <span className="text-xs text-gray-500 flex-1 basis-64">It goes out in the next weekday sending window, with follow-ups on about day 3, 7 and 14. They stop by themselves when the prospect replies, books or opts out.</span>
                        </div>
                    ) : (
                        <p className="text-xs text-gray-500">This follow-up is sent automatically. Only the first email can be edited.</p>
                    )}
                </div>
            )}
        </div>
    );
}
