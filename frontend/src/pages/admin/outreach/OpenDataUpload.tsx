/**
 * Free business lists: upload the files that extract_overture_places.py
 * writes from Overture Maps open data. Free, so there is no cost to confirm.
 * Each file is checked here and again on the server before anything is saved.
 */
import React, { useRef, useState } from 'react';
import { FileUp, Loader2 } from 'lucide-react';
import { uploadOpenPlaces, type LeadImport, type OpenPlacesFile } from '@/utils/outreachApi';

const FILE_FORMAT = 'pac-open-places/1';
// The script writes parts of 5,000 places, about 2 MB each.
const MAX_FILE_BYTES = 10 * 1024 * 1024;

function readList(text: string): OpenPlacesFile {
    let data: any;
    try {
        data = JSON.parse(text);
    } catch {
        throw new Error('not a readable list file');
    }
    if (data?.format !== FILE_FORMAT || !Array.isArray(data?.places)) {
        throw new Error('not a list written by extract_overture_places.py');
    }
    return data as OpenPlacesFile;
}

export default function OpenDataUpload({ onImported }: { onImported: (job: LeadImport) => void }) {
    const inputRef = useRef<HTMLInputElement>(null);
    const [progress, setProgress] = useState<string | null>(null);
    const [problems, setProblems] = useState<string[]>([]);

    const handleFiles = async (files: FileList | null) => {
        const chosen = Array.from(files || []);
        if (!chosen.length) return;
        const failed: string[] = [];
        setProblems([]);
        for (const [index, file] of chosen.entries()) {
            setProgress(`Saving ${file.name} (${index + 1} of ${chosen.length})…`);
            try {
                if (file.size > MAX_FILE_BYTES) throw new Error('too big; upload the parts the script writes');
                onImported(await uploadOpenPlaces(readList(await file.text())));
            } catch (e) {
                failed.push(`${file.name}: ${(e as Error).message}`);
            }
        }
        setProgress(null);
        setProblems(failed);
        if (inputRef.current) inputRef.current.value = '';
    };

    return (
        <div className="border-t border-gray-100 pt-4 space-y-2">
            <h3 className="text-sm font-medium text-gray-900">Free business lists (Overture Maps)</h3>
            <p className="text-xs text-gray-500">
                Open data, free to use. Run <code>python backend/extract_overture_places.py</code> on a computer,
                then choose the files it writes (several at once is fine). Businesses already saved are skipped,
                listed emails are kept, and each website is read for a contact. Nothing is emailed.
            </p>
            <div className="flex flex-wrap items-center gap-3">
                <label className={`flex items-center gap-2 px-4 py-2.5 border border-gray-300 rounded-lg text-sm font-medium text-gray-800 ${progress ? 'opacity-50 pointer-events-none' : 'hover:bg-gray-50 cursor-pointer'}`}>
                    {progress ? <Loader2 className="w-4 h-4 animate-spin" aria-hidden="true" /> : <FileUp className="w-4 h-4" aria-hidden="true" />}
                    Choose list files
                    <input ref={inputRef} type="file" accept=".json,application/json" multiple className="sr-only"
                        disabled={Boolean(progress)} onChange={(e) => { void handleFiles(e.target.files); }} />
                </label>
                {progress && <span role="status" className="text-xs text-sky-700">{progress}</span>}
            </div>
            {problems.length > 0 && (
                <ul role="alert" className="bg-red-50 border border-red-200 rounded-lg p-3 text-red-700 text-xs space-y-0.5">
                    {problems.map((problem) => <li key={problem}>{problem}</li>)}
                </ul>
            )}
        </div>
    );
}
