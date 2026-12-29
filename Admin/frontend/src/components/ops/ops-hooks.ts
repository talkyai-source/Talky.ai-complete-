// Reading and confirmed writing, shared by the staff pages.
import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../../lib/api';
import { serverMessage } from '../../lib/staff-api';

export type OpsError = { message: string; status?: number; code?: string; details?: unknown };
type Result<T> = { data?: T; error?: OpsError };
export type OpsRead<T> = { data: T | null; error: OpsError | null; loading: boolean; reload: () => void };

/** One read per `load` identity (wrap it in useCallback). A late answer to an older question,
 *  or to an older sign-in, is dropped. A null load reads nothing. */
export function useOpsRead<T>(load: (() => Promise<Result<T>>) | null): OpsRead<T> {
    const [revision, setRevision] = useState(0);
    const [state, setState] = useState<{ load: unknown; data: T | null; error: OpsError | null; done: number }>(
        { load: null, data: null, error: null, done: -1 });
    useEffect(() => {
        if (!load) return;
        let live = true;
        const generation = api.getAuthGeneration();
        void load().catch((error: unknown): Result<T> => ({ error: { message: error instanceof Error ? error.message : 'This information is unavailable.' } }))
            .then((result) => {
                if (!live || generation !== api.getAuthGeneration()) return;
                const ok = !result.error && result.data !== undefined && result.data !== null;
                setState({ load, done: revision, data: ok ? result.data! : null,
                    error: ok ? null : result.error ?? { message: 'The server returned an incomplete answer.' } });
            });
        return () => { live = false; };
    }, [load, revision]);
    const reload = useCallback(() => setRevision((value) => value + 1), []);
    const current = Boolean(load) && state.load === load;
    return { data: current ? state.data : null, error: current ? state.error : null,
        loading: Boolean(load) && (!current || state.done !== revision), reload };
}

export interface Ask {
    title: string;
    message: string;
    confirmLabel: string;
    variant?: 'danger' | 'warning' | 'info';
    /** Present when the server takes a reason or note. */
    reasonLabel?: string;
    /** Do not offer to send again after a failure (a key or code has been cleared). */
    once?: boolean;
    run: (reason: string) => Promise<{ error?: OpsError }>;
    /** After the server accepted. */
    done?: () => void;
    /** After the server refused, e.g. to reload on "already replaced". */
    failed?: (error: OpsError) => void;
}

/** Every change asks first, is sent once, and shows the server's own refusal. */
export function useConfirmedAction() {
    const [ask, setAsk] = useState<Ask | null>(null);
    const [reason, setReason] = useState('');
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [spent, setSpent] = useState(false);
    const [saved, setSaved] = useState<string | null>(null);
    const sending = useRef(false);
    const mounted = useRef(true);
    useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);

    const open = (next: Ask) => { setAsk(next); setReason(''); setError(null); setSpent(false); setSaved(null); };
    const cancel = () => { if (!sending.current) { setAsk(null); setError(null); } };
    const confirm = async () => {
        if (!ask || sending.current || spent) return;
        sending.current = true;
        setBusy(true);
        setError(null);
        const generation = api.getAuthGeneration();
        let result: { error?: OpsError };
        try { result = await ask.run(reason.trim()); }
        catch (thrown) { result = { error: { message: thrown instanceof Error ? thrown.message : 'The action could not be completed.' } }; }
        sending.current = false;
        if (!mounted.current || generation !== api.getAuthGeneration()) return;
        setBusy(false);
        if (result.error) {
            setError(serverMessage({ code: '', ...result.error }));
            if (ask.once) setSpent(true);
            ask.failed?.(result.error);
            return;
        }
        setAsk(null);
        setSaved(`Done: ${ask.title.replace(/\?$/, '')}.`);
        ask.done?.();
    };
    return { open, cancel, confirm, ask, reason, setReason, busy, error, spent, saved };
}
export type ConfirmedAction = ReturnType<typeof useConfirmedAction>;
