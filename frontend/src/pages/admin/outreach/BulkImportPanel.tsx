/**
 * Bulk import: list every business of the chosen type in an area from Google
 * Maps (through Apify), save the new ones, and read their websites for a
 * contact. Then ask Apollo who to write to at the best of them.
 *
 * Both cost money, so each says what it will spend before it starts.
 */
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { AlertTriangle, CheckCircle, Download, Loader2, UserSearch } from 'lucide-react';
import {
    apolloLookupTop, getImportConfig, listImports, refreshImport, resumeImportEnrichment, startImport,
    type ApolloTopResult, type ImportConfig, type LeadImport,
} from '@/utils/outreachApi';
import { categoryLabel } from './constants';
import OpenDataUpload from './OpenDataUpload';

const PLACE_COUNTS = [50, 100, 200, 500, 1000];
const APOLLO_COUNTS = [5, 10, 25];
const POLL_MS = 15000;
// Keep checking a finished import while its websites are still being read;
// a free list of thousands takes a few hours at three sites at a time.
const ENRICH_WATCH_MS = 3 * 60 * 60 * 1000;
const FREE_LIST = 'overture';

const money = (value: number) => `$${value.toFixed(2)}`;

function needsWatching(job: LeadImport): boolean {
    if (job.status === 'starting' || job.status === 'running' || job.status === 'importing') return true;
    if (job.status !== 'done' || !job.enrichment || !job.finished_at) return false;
    const recent = Date.now() - new Date(`${job.finished_at}Z`).getTime() < ENRICH_WATCH_MS;
    return recent && job.enrichment.checked < job.enrichment.with_website;
}

function JobRow({ job, onResume }: { job: LeadImport; onResume: (id: string) => void }) {
    const { counts, enrichment } = job;
    const busy = job.status === 'starting' || job.status === 'running' || job.status === 'importing';
    return (
        <li className="py-3 flex flex-wrap items-start justify-between gap-2 text-sm">
            <div>
                <div className="font-medium text-gray-900">
                    {categoryLabel(job.category)} in {job.location}
                    {job.query ? <span className="text-gray-500"> · “{job.query}”</span> : null}
                </div>
                <div className="text-xs text-gray-500 mt-0.5">
                    {new Date(`${job.created_at}Z`).toLocaleString()} ·{' '}
                    {job.source === FREE_LIST
                        ? <>free list, Overture {job.release} · {job.max_places} places{(job.parts ?? 1) > 1 ? ` · part ${job.part} of ${job.parts}` : ''}</>
                        : <>up to {job.max_places} places · capped at {money(job.spend_cap_usd)}</>}
                </div>
                {job.status === 'done' && (
                    <div className="text-xs text-gray-700 mt-1">
                        {counts.created} new prospects saved · {counts.duplicates} already saved · {counts.skipped} closed or unusable
                        {enrichment && enrichment.with_website > 0 && (
                            <> · websites read {enrichment.checked}/{enrichment.with_website}, {enrichment.with_email} with an email</>
                        )}
                    </div>
                )}
                {job.partial && (
                    <div className="text-xs text-amber-700 mt-1">
                        Apify stopped at the spend cap or time limit, so these are the places found before it stopped.
                    </div>
                )}
                {job.error && <div className="text-xs text-red-700 mt-1">{job.error}</div>}
            </div>
            <div className="flex items-center gap-2">
                {busy && (
                    <span className="flex items-center gap-1.5 text-xs text-sky-700">
                        <Loader2 className="w-3.5 h-3.5 animate-spin" aria-hidden="true" />
                        {job.status === 'importing' ? 'Saving…' : 'Scraping Google Maps…'}
                    </span>
                )}
                {job.status === 'done' && <CheckCircle className="w-4 h-4 text-emerald-600" aria-label="Finished" />}
                {job.status === 'failed' && <AlertTriangle className="w-4 h-4 text-red-600" aria-label="Failed" />}
                {job.status === 'done' && enrichment && enrichment.checked < enrichment.with_website && !needsWatching(job) && (
                    <button type="button" onClick={() => onResume(job.id)}
                        className="text-xs text-sky-700 hover:text-sky-900 underline">
                        Finish reading websites
                    </button>
                )}
            </div>
        </li>
    );
}

export default function BulkImportPanel({ category, location, query }: {
    category: string; location: string; query: string;
}) {
    const [config, setConfig] = useState<ImportConfig | null>(null);
    const [jobs, setJobs] = useState<LeadImport[]>([]);
    const [places, setPlaces] = useState(200);
    const [starting, setStarting] = useState(false);
    const [apolloCount, setApolloCount] = useState(10);
    const [apolloBusy, setApolloBusy] = useState(false);
    const [apolloResult, setApolloResult] = useState<ApolloTopResult | null>(null);
    const [error, setError] = useState<string | null>(null);
    const jobsRef = useRef<LeadImport[]>([]);
    jobsRef.current = jobs;

    useEffect(() => {
        getImportConfig().then(setConfig).catch((e: Error) => setError(e.message));
        listImports().then(setJobs).catch(() => undefined);
    }, []);

    const poll = useCallback(async () => {
        const watched = jobsRef.current.filter(needsWatching);
        if (!watched.length) return;
        const updates = await Promise.allSettled(watched.map((job) => refreshImport(job.id)));
        const fresh = new Map<string, LeadImport>();
        updates.forEach((outcome) => { if (outcome.status === 'fulfilled') fresh.set(outcome.value.id, outcome.value); });
        const failure = updates.find((outcome) => outcome.status === 'rejected') as PromiseRejectedResult | undefined;
        if (failure) setError(failure.reason?.message || 'Checking on an import failed.');
        if (fresh.size) setJobs((current) => current.map((job) => fresh.get(job.id) || job));
    }, []);

    const watching = jobs.some(needsWatching);
    useEffect(() => {
        if (!watching) return undefined;
        const timer = window.setInterval(() => { void poll(); }, POLL_MS);
        return () => window.clearInterval(timer);
    }, [watching, poll]);

    const needsQuery = category === 'other' && !query.trim();
    const estimate = config ? places * config.price_per_place_usd : 0;
    const cap = config ? Math.min(Math.max(estimate * 1.25, 0.05), config.max_spend_usd) : 0;

    const handleImport = async () => {
        if (!config) return;
        const what = `${categoryLabel(category)}${query.trim() ? ` (“${query.trim()}”)` : ''} in ${location}`;
        if (!window.confirm(
            `Scrape up to ${places} ${what} from Google Maps?\n\n`
            + `Apify charges about ${money(estimate)}, and will stop at ${money(cap)} whatever happens. `
            + 'Businesses already saved are skipped, and no emails are sent.')) return;
        setStarting(true);
        setError(null);
        try {
            const job = await startImport({ category, location, query: query.trim() || undefined, max_places: places });
            setJobs((current) => [job, ...current]);
        } catch (e) {
            setError((e as Error).message);
        } finally {
            setStarting(false);
        }
    };

    const handleResume = async (importId: string) => {
        try {
            const job = await resumeImportEnrichment(importId);
            setJobs((current) => current.map((j) => (j.id === importId ? { ...job, finished_at: new Date().toISOString().replace('Z', '') } : j)));
        } catch (e) {
            setError((e as Error).message);
        }
    };

    const handleApollo = async () => {
        if (!window.confirm(
            `Look up the decision maker at your ${apolloCount} best ${categoryLabel(category)} prospects in Apollo?\n\n`
            + `This uses up to ${apolloCount} Apollo credits. Prospects that already have a named contact are skipped, `
            + 'and nothing you typed in is replaced.')) return;
        setApolloBusy(true);
        setApolloResult(null);
        setError(null);
        try {
            setApolloResult(await apolloLookupTop({ limit: apolloCount, category }));
        } catch (e) {
            setError((e as Error).message);
        } finally {
            setApolloBusy(false);
        }
    };

    return (
        <section aria-labelledby="bulk-import-heading" className="bg-white rounded-xl border border-gray-200 shadow-sm p-6 space-y-4">
            <div>
                <h2 id="bulk-import-heading" className="text-lg font-semibold text-gray-900">Import every one in the area</h2>
                <p className="text-sm text-gray-500 mt-1">
                    Uses the business type, city and custom search above. Google Maps is scraped through Apify for every listing,
                    new ones are saved to Prospects, and each website is read for a contact email. Nothing is emailed.
                </p>
            </div>

            {config && !config.ready && (
                <div className="bg-amber-50 border border-amber-200 rounded-lg p-3 text-sm text-amber-900">
                    Not set up yet: add <code>APIFY_API_TOKEN</code> on the server (Apify console, Settings, API &amp; Integrations).
                </div>
            )}

            <div className="flex flex-wrap items-end gap-3">
                <div>
                    <label htmlFor="import-size" className="block text-sm font-medium text-gray-700 mb-1">Up to</label>
                    <select id="import-size" value={places} onChange={(e) => setPlaces(parseInt(e.target.value, 10))}
                        className="px-3 py-2.5 border border-gray-300 rounded-lg text-sm bg-white focus:ring-2 focus:ring-sky-500 focus:border-sky-500">
                        {PLACE_COUNTS.filter((n) => !config || (n >= config.min_places && n <= config.max_places))
                            .map((n) => <option key={n} value={n}>{n} places</option>)}
                    </select>
                </div>
                <button type="button" onClick={handleImport}
                    disabled={!config?.ready || starting || needsQuery || location.trim().length < 2}
                    className="flex items-center gap-2 px-5 py-2.5 bg-sky-600 hover:bg-sky-700 text-white rounded-lg text-sm font-medium transition-colors disabled:opacity-50">
                    {starting ? <Loader2 className="w-4 h-4 animate-spin" /> : <Download className="w-4 h-4" />}
                    Import {categoryLabel(category)} in {location || '…'}
                </button>
                {config && (
                    <span className="text-xs text-gray-500">
                        About {money(estimate)} on Apify, never more than {money(cap)}.
                    </span>
                )}
            </div>
            {needsQuery && <p className="text-xs text-gray-500">Type a custom search above to import “Other” businesses.</p>}

            {error && <div role="alert" className="bg-red-50 border border-red-200 rounded-lg p-3 text-red-700 text-sm">{error}</div>}

            {jobs.length > 0 && (
                <div>
                    <h3 className="text-xs font-semibold text-gray-500 uppercase tracking-wide">Recent imports</h3>
                    <ul className="divide-y divide-gray-100">
                        {jobs.map((job) => <JobRow key={job.id} job={job} onResume={handleResume} />)}
                    </ul>
                </div>
            )}

            <OpenDataUpload onImported={(job) => setJobs((current) => [job, ...current])} />

            <div className="border-t border-gray-100 pt-4 flex flex-wrap items-end gap-3">
                <div>
                    <label htmlFor="apollo-count" className="block text-sm font-medium text-gray-700 mb-1">Apollo: name the decision maker at the best</label>
                    <select id="apollo-count" value={apolloCount} onChange={(e) => setApolloCount(parseInt(e.target.value, 10))}
                        className="px-3 py-2.5 border border-gray-300 rounded-lg text-sm bg-white focus:ring-2 focus:ring-sky-500 focus:border-sky-500">
                        {APOLLO_COUNTS.map((n) => <option key={n} value={n}>{n} prospects</option>)}
                    </select>
                </div>
                <button type="button" onClick={handleApollo} disabled={apolloBusy}
                    className="flex items-center gap-2 px-4 py-2.5 border border-gray-300 hover:bg-gray-50 text-gray-800 rounded-lg text-sm font-medium transition-colors disabled:opacity-50">
                    {apolloBusy ? <Loader2 className="w-4 h-4 animate-spin" /> : <UserSearch className="w-4 h-4" />}
                    Find decision makers
                </button>
                <span className="text-xs text-gray-500">About one Apollo credit each. Needs a paid Apollo plan and APOLLO_API_KEY.</span>
            </div>
            {apolloResult && (
                <div role="status" className="text-sm bg-gray-50 border border-gray-200 rounded-lg p-3 space-y-1">
                    <div>
                        Checked {apolloResult.checked}: {apolloResult.found_people} named contacts, {apolloResult.found_emails} verified emails.{' '}
                        <Link to="/admin/prospects" className="text-sky-700 underline">Open Prospects</Link>
                    </div>
                    {apolloResult.stopped && <div className="text-amber-800">Stopped: {apolloResult.stopped}</div>}
                    {apolloResult.results.filter((r) => r.name).map((r) => (
                        <div key={r.prospect_id} className="text-xs text-gray-600">
                            {r.business_name}: {r.name}{r.title ? `, ${r.title}` : ''}{r.email ? ` · ${r.email}` : ''}
                        </div>
                    ))}
                </div>
            )}
        </section>
    );
}
