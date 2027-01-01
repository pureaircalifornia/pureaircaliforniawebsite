/**
 * Automatic outreach: connect Instantly, check the test email, switch sending
 * on or off, set the daily cap, and see why it has stopped when it has.
 */
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { AlertTriangle, CheckCircle2, Circle, Loader2, Power } from 'lucide-react';
import {
    connectInstantly, getAutomation, resumeAutomation, sendAutomationTest, updateAutomation,
    type Automation,
} from '@/utils/outreachApi';

const MAX_DAILY_CAP = 50;

interface Props {
    /** Changes whenever the page reloads, so the panel follows along. */
    refreshKey: number;
    /** Called after a change that can alter the prospects or the numbers. */
    onChanged: () => void;
}

interface Step {
    done: boolean;
    title: string;
    detail: string;
    action?: { label: string; run: () => Promise<Automation>; disabled?: boolean };
}

function setupSteps(state: Automation): Step[] {
    const keysReady = state.key_ready && state.secret_ready;
    return [
        {
            done: keysReady,
            title: 'Add the Instantly keys on Render',
            detail: 'INSTANTLY_API_KEY from Instantly, and INSTANTLY_WEBHOOK_SECRET: any random text of 24 characters or more that you make up.',
        },
        {
            done: state.connected,
            title: 'Connect',
            detail: 'Creates the campaign and the reply alerts in your Instantly account. Nothing is sent.',
            action: { label: state.connected ? 'Connect again' : 'Connect', run: connectInstantly, disabled: !keysReady },
        },
        {
            done: !!state.test_sent_at,
            title: 'Send yourself a test',
            detail: 'The first email, sent through Instantly to your own alert address.',
            action: { label: state.test_sent_at ? 'Send another test' : 'Send test', run: sendAutomationTest, disabled: !state.connected },
        },
        {
            done: state.test_confirmed,
            title: 'Check that it looks right',
            detail: 'It should have a real subject, normal line breaks, your postal address and a working unsubscribe link, and no {{curly brackets}}.',
            action: state.test_confirmed ? undefined : {
                label: 'It looks right', run: () => updateAutomation({ test_confirmed: true }), disabled: !state.test_sent_at,
            },
        },
        {
            done: state.scheduler_ready,
            title: 'Start the scheduler',
            detail: 'Set CRON_SECRET on Render and the same value as a GitHub repository secret, then enable the "Run outreach" workflow on GitHub. This is ticked once it has called in.',
        },
    ];
}

export default function AutomationPanel({ refreshKey, onChanged }: Props) {
    const [state, setState] = useState<Automation | null>(null);
    const [cap, setCap] = useState('');
    const [busy, setBusy] = useState<string | null>(null);
    const [error, setError] = useState<string | null>(null);
    const [notice, setNotice] = useState<string | null>(null);
    const [showSetup, setShowSetup] = useState(false);

    const savedCap = useRef('');

    const accept = useCallback((next: Automation) => {
        setState(next);
        // Keep a number the owner is still typing.
        const before = savedCap.current;
        setCap((current) => (current === before ? String(next.daily_cap) : current));
        savedCap.current = String(next.daily_cap);
    }, []);

    useEffect(() => {
        let cancelled = false;
        getAutomation()
            .then((next) => { if (!cancelled) { accept(next); setError(null); } })
            .catch((err) => { if (!cancelled) setError(err instanceof Error ? err.message : 'Could not load automatic outreach.'); });
        return () => { cancelled = true; };
    }, [accept, refreshKey]);

    const run = async (label: string, action: () => Promise<Automation>, done?: (next: Automation) => string) => {
        setBusy(label);
        setError(null);
        setNotice(null);
        try {
            const next = await action();
            accept(next);
            if (done) setNotice(done(next));
            onChanged();
        } catch (err) {
            setError(err instanceof Error ? err.message : 'That did not work. Try again.');
        } finally {
            setBusy(null);
        }
    };

    if (!state) {
        return error
            ? <div role="alert" className="bg-red-50 border border-red-200 rounded-lg p-4 text-red-700 text-sm">{error}</div>
            : null;
    }

    const steps = setupSteps(state);
    const ready = steps.every((step) => step.done);
    const capValue = Number(cap);
    const capValid = cap.trim() !== '' && Number.isInteger(capValue) && capValue >= 0 && capValue <= MAX_DAILY_CAP;
    const sending = state.enabled && !state.blocked_reason;

    return (
        <section aria-labelledby="automation-heading" className="bg-white rounded-xl border border-gray-200 shadow-sm">
            <div className="px-4 sm:px-6 py-4 flex flex-wrap items-center gap-4">
                <div className="min-w-0 flex-1 basis-64">
                    <h2 id="automation-heading" className="font-semibold text-gray-900">Automatic outreach</h2>
                    <p className="text-sm text-gray-600 mt-0.5">
                        {sending
                            ? `On. ${state.today.started} of ${state.today.allowed} new businesses started today.`
                            : `${state.paused_reason ? 'Paused.' : 'Off.'} ${state.still_sending ? 'Instantly has not confirmed it yet.' : 'Nothing is being sent, follow-ups included.'}`}
                    </p>
                    {sending && <p className="text-xs text-gray-500 mt-0.5">{state.today.note || `Today's number is set by ${state.today.set_by}.`}</p>}
                </div>
                <button type="button" aria-label={`${state.enabled ? 'Turn off' : 'Turn on'} automatic outreach`}
                    disabled={busy !== null || (!state.enabled && !(state.connected && state.test_confirmed))}
                    onClick={() => run('switch', () => updateAutomation({ enabled: !state.enabled }))}
                    className={`inline-flex items-center gap-2 px-4 py-2 rounded-lg text-sm font-medium disabled:opacity-40 ${state.enabled ? 'bg-gray-900 text-white hover:bg-gray-700' : 'bg-emerald-600 text-white hover:bg-emerald-700'}`}>
                    {busy === 'switch' ? <Loader2 className="w-4 h-4 animate-spin" /> : <Power className="w-4 h-4" aria-hidden="true" />}
                    {state.enabled ? 'Turn off' : 'Turn on'}
                </button>
            </div>

            {state.still_sending && (
                <div role="alert" className="mx-4 sm:mx-6 mb-4 p-4 bg-red-50 border border-red-200 rounded-lg text-sm text-red-800">
                    Instantly could not be reached to stop the campaign, so emails may still be going out. It is tried again on every scheduler run. To stop it right now, pause the campaign in Instantly.
                </div>
            )}
            {state.paused_reason && (
                <div role="alert" className="mx-4 sm:mx-6 mb-4 p-4 bg-red-50 border border-red-200 rounded-lg text-sm text-red-800 flex flex-wrap items-center gap-3">
                    <AlertTriangle className="w-4 h-4 flex-shrink-0" aria-hidden="true" />
                    <span className="flex-1 basis-64">{state.paused_reason} Find out why before you resume. Resuming starts slowly again.</span>
                    <button type="button" disabled={busy !== null} onClick={() => run('resume', resumeAutomation)}
                        className="inline-flex items-center gap-2 px-3 py-1.5 bg-white border border-red-300 rounded-lg font-medium text-red-800 hover:bg-red-100 disabled:opacity-50">
                        {busy === 'resume' && <Loader2 className="w-4 h-4 animate-spin" />} Resume
                    </button>
                </div>
            )}
            {state.scheduler_silent && (
                <div role="alert" className="mx-4 sm:mx-6 mb-4 p-3 bg-amber-50 border border-amber-200 rounded-lg text-sm text-amber-900">
                    {state.scheduler_ready ? 'The scheduler has not called in for over 6 hours' : 'The scheduler has not called in yet'}, so no new businesses are being started. Check the "Run outreach" workflow on GitHub.
                </div>
            )}
            {state.last_error && <div role="alert" className="mx-4 sm:mx-6 mb-4 p-3 bg-amber-50 border border-amber-200 rounded-lg text-sm text-amber-900">{state.last_error}</div>}
            {error && <div role="alert" className="mx-4 sm:mx-6 mb-4 p-3 bg-red-50 border border-red-200 rounded-lg text-sm text-red-700">{error}</div>}
            {notice && <div role="status" className="mx-4 sm:mx-6 mb-4 p-3 bg-emerald-50 border border-emerald-200 rounded-lg text-sm text-emerald-800">{notice}</div>}

            {ready && (
                <div className="px-4 sm:px-6 py-3 border-t border-gray-100 flex flex-wrap items-end gap-x-8 gap-y-3 text-sm text-gray-700">
                    <form className="flex items-end gap-2" onSubmit={(event) => {
                        event.preventDefault();
                        if (capValid) run('cap', () => updateAutomation({ daily_cap: capValue }), () => 'Daily limit saved.');
                    }}>
                        <div>
                            <label htmlFor="daily-cap" className="text-xs font-medium text-gray-600 block mb-1">Most new businesses a day</label>
                            <input id="daily-cap" type="number" min={0} max={MAX_DAILY_CAP} value={cap} onChange={(e) => setCap(e.target.value)}
                                aria-describedby="daily-cap-help" className="w-24 px-3 py-1.5 border border-gray-300 rounded-lg bg-white" />
                        </div>
                        <button type="submit" disabled={busy !== null || !capValid || capValue === state.daily_cap}
                            className="px-3 py-1.5 border border-gray-300 rounded-lg hover:bg-gray-50 disabled:opacity-40">Save</button>
                    </form>
                    <p id="daily-cap-help" className="text-xs text-gray-500 flex-1 basis-64">
                        It starts at about 10 a day and grows by 5 every five sending days, up to this number. At 0, only businesses you start by hand are emailed.
                    </p>
                    <p className="text-xs text-gray-500">
                        Last 14 days: {state.health.contacted} written to, {state.health.bounce_rate}% bounced, {state.health.opt_out_rate}% opted out.
                        {' '}{state.mailboxes.length} mailbox{state.mailboxes.length === 1 ? '' : 'es'} sending.
                    </p>
                </div>
            )}

            {ready && (
                <div className="px-4 sm:px-6 py-2 border-t border-gray-100">
                    <button type="button" aria-expanded={showSetup} onClick={() => setShowSetup(!showSetup)} className="text-xs font-medium text-gray-500 hover:text-gray-700">
                        {showSetup ? 'Hide setup' : 'Show setup'}
                    </button>
                </div>
            )}
            {(!ready || showSetup) && (
                <ol className="border-t border-gray-100 divide-y divide-gray-100">
                    {steps.map((step) => (
                        <li key={step.title} className="px-4 sm:px-6 py-3 flex flex-wrap items-center gap-3 text-sm">
                            {step.done
                                ? <CheckCircle2 className="w-5 h-5 text-emerald-600 flex-shrink-0" role="img" aria-label="Done" />
                                : <Circle className="w-5 h-5 text-gray-300 flex-shrink-0" role="img" aria-label="Not done yet" />}
                            <div className="flex-1 basis-64 min-w-0">
                                <div className="font-medium text-gray-900">{step.title}</div>
                                <div className="text-xs text-gray-500">{step.detail}</div>
                            </div>
                            {step.action && (
                                <button type="button" disabled={busy !== null || step.action.disabled}
                                    onClick={() => run(step.title, step.action!.run, (next) => (next.test_sent_to ? `Test on its way to ${next.test_sent_to}. Allow a few minutes.` : 'Done.'))}
                                    className="inline-flex items-center gap-2 px-3 py-1.5 border border-gray-300 rounded-lg text-gray-700 hover:bg-gray-50 disabled:opacity-40">
                                    {busy === step.title && <Loader2 className="w-4 h-4 animate-spin" />} {step.action.label}
                                </button>
                            )}
                        </li>
                    ))}
                </ol>
            )}
        </section>
    );
}
