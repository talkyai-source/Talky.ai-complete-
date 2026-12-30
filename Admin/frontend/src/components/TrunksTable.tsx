import { useState, useEffect, useCallback, useRef } from 'react';
import {
    Filter,
    ChevronLeft,
    ChevronRight,
    Building2,
    RotateCcw,
} from 'lucide-react';
import { api } from '../lib/api';
import { useAuthGeneration } from '../lib/use-auth-generation';
import { TenantFilter } from './TenantFilter';
import { ConfirmationModal } from './ConfirmationModal';
import { AddLineForm } from './AddLineForm';
import { createAttemptKeys, serverMessage, switchCustomerLine } from '../lib/staff-api';
import { useOperationOwner } from '../lib/use-operation-owner';
import type { AdminSipTrunkItem, AdminSipTrunkListParams } from '../lib/api';

/** The registration states the line-status updater stores (scripts/trunk_live_status_updater.py), in plain words. */
const REGISTRATION_STATES: ReadonlyArray<readonly [string, string]> = [
    ['registered', 'Registered'],
    ['reachable', 'Reachable'],
    ['loaded', 'Loaded, not confirmed'],
    ['checking', 'Checking'],
    ['unregistered', 'Not registered'],
    ['rejected', 'Rejected'],
    ['unreachable', 'Unreachable'],
    ['missing_config', 'Not set up'],
    ['unknown', 'Not known'],
    ['inactive', 'Switched off'],
];

const NOT_AVAILABLE = 'Not available';

// Same status styling the Calls and Campaigns tables use: green healthy, amber unsure, red a problem.
const HEALTHY = ['registered', 'reachable'];
const PROBLEM = ['rejected', 'unregistered', 'unreachable', 'missing_config'];
const UNSURE = ['loaded', 'checking', 'unknown'];

function registrationClass(status: string | null): string {
    if (status && HEALTHY.includes(status)) return 'status-completed';
    if (status && PROBLEM.includes(status)) return 'status-failed';
    if (status && UNSURE.includes(status)) return 'status-pending';
    return 'status-default';
}

function registrationLabel(status: string | null): string {
    if (!status) return NOT_AVAILABLE;
    return REGISTRATION_STATES.find(([value]) => value === status)?.[1] ?? status;
}

/** "last checked 3 hours ago" for a status the updater has not refreshed. */
function ageWords(seconds: number | null | undefined): string {
    if (seconds == null) return 'never checked';
    const unit = (n: number, word: string) => `${n} ${word}${n === 1 ? '' : 's'} ago`;
    if (seconds < 3600) return `last checked ${unit(Math.max(1, Math.round(seconds / 60)), 'minute')}`;
    if (seconds < 86400) return `last checked ${unit(Math.round(seconds / 3600), 'hour')}`;
    return `last checked ${unit(Math.round(seconds / 86400), 'day')}`;
}

// Same date format as the Campaigns table; an unknown date is said, not left blank.
function formatDate(dateStr: string | null): string {
    if (!dateStr) return NOT_AVAILABLE;
    try {
        const date = new Date(dateStr);
        return date.toLocaleDateString() + ' ' + date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    } catch {
        return dateStr;
    }
}

export function TrunksTable() {
    const generation = useAuthGeneration();
    return <OwnedTrunksTable key={generation} generation={generation} />;
}

/** Every account's phone lines: GET /admin/sip-trunks, newest first (the server's order), with add and switch. */
function OwnedTrunksTable({ generation }: { generation: number }) {
    const [trunks, setTrunks] = useState<AdminSipTrunkItem[]>([]);
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState<string | null>(null);
    const [page, setPage] = useState(1);
    const [pageSize] = useState(20);
    const [total, setTotal] = useState(0);
    const [activeFilter, setActiveFilter] = useState('');
    const [registrationFilter, setRegistrationFilter] = useState('');
    const [tenantFilter, setTenantFilter] = useState('');

    const query = JSON.stringify([page, activeFilter, registrationFilter, tenantFilter]);
    const capture = useOperationOwner(generation, query);
    const request = useRef(0);
    const [loadedQuery, setLoadedQuery] = useState('');

    const [keys] = useState(createAttemptKeys);
    const [adding, setAdding] = useState(false);
    const [change, setChange] = useState<{ trunk: AdminSipTrunkItem; on: boolean } | null>(null);
    const [reason, setReason] = useState('');
    const [sending, setSending] = useState(false);
    const [changeError, setChangeError] = useState<string | null>(null);
    const [notice, setNotice] = useState<{ text: string; problem: boolean } | null>(null);
    const pending = useRef(false), mounted = useRef(false);
    const addButton = useRef<HTMLButtonElement>(null);
    useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);

    const ask = (trunk: AdminSipTrunkItem, on: boolean) => {
        setReason('');
        setChangeError(null);
        setChange({ trunk, on });
    };

    const fetchTrunks = useCallback(async () => {
        const owns = capture();
        if (!owns()) return;
        const sequence = ++request.current;
        const current = () => owns() && sequence === request.current;
        setLoading(true);
        try {
            const params: AdminSipTrunkListParams = {
                page,
                page_size: pageSize,
            };
            if (activeFilter === 'true' || activeFilter === 'false') params.is_active = activeFilter === 'true';
            if (REGISTRATION_STATES.some(([value]) => value === registrationFilter)) params.registration = registrationFilter;
            if (tenantFilter) params.tenant_id = tenantFilter;

            const response = await api.getAdminSipTrunks(params);
            if (!current()) return;
            setLoadedQuery(query);
            if (!response.error && (!response.data || !Array.isArray(response.data.items) || !Number.isSafeInteger(response.data.total))) throw new Error('The list response is incomplete.');
            if (response.error) throw new Error(response.error.message);
            if (response.data) {
                setTrunks(response.data.items);
                setTotal(response.data.total);
            }
            setError(null);
        } catch (err) {
            if (!current()) return;
            setLoadedQuery(query);
            setError(err instanceof Error ? err.message : 'Failed to load phone lines');
        } finally {
            if (current()) setLoading(false);
        }
    }, [page, pageSize, activeFilter, registrationFilter, tenantFilter, capture, query]);

    useEffect(() => {
        fetchTrunks();
    }, [fetchTrunks]);

    // The newest list read, so a write reloads what is on screen now and not what was there when it was sent.
    const reload = useRef(fetchTrunks);
    useEffect(() => { reload.current = fetchTrunks; }, [fetchTrunks]);

    const send = async () => {
        if (!change || pending.current) return;
        const { trunk, on } = change;
        const attempt = `${trunk.id}:${on}`;
        pending.current = true;
        setSending(true);
        setChangeError(null);
        const res = await switchCustomerLine(trunk.id, on, reason.trim(), keys.keyFor(attempt));
        keys.answered(attempt, res.error);
        if (!mounted.current || generation !== api.getAuthGeneration()) return;
        pending.current = false;
        setSending(false);
        if (res.error || res.data?.is_active !== on) {
            setChangeError(res.error ? serverMessage(res.error) : 'The server did not confirm this. Reload the list to check.');
            return;
        }
        // An older unanswered key for the opposite switch would now replay a stale answer.
        keys.forget(`${trunk.id}:${!on}`);
        setNotice({ text: `The line "${trunk.trunk_name}" is switched ${on ? 'on' : 'off'}.`, problem: false });
        setChange(null);
        await reload.current();
    };

    const totalPages = Math.ceil(total / pageSize);

    return (
        <div className="call-history-container">
            {notice && <div className={notice.problem ? 'error-banner' : 'success-banner'} role={notice.problem ? 'alert' : 'status'}>
                <p>{notice.text}</p>
                <button type="button" onClick={() => setNotice(null)}>Dismiss</button>
            </div>}
            {/* Toolbar */}
            <div className="table-toolbar">
                <div className="filter-group">
                    <Filter size={16} />
                    <select
                        value={activeFilter}
                        onChange={(e) => {
                            setActiveFilter(e.target.value);
                            setPage(1);
                        }}
                        className="filter-select"
                        aria-label="Switched on"
                    >
                        <option value="">All</option>
                        <option value="true">Yes</option>
                        <option value="false">No</option>
                    </select>
                </div>
                <select
                    value={registrationFilter}
                    onChange={(event) => {
                        setRegistrationFilter(event.target.value);
                        setPage(1);
                    }}
                    className="filter-select"
                    aria-label="Registration"
                >
                    <option value="">All registrations</option>
                    {REGISTRATION_STATES.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
                </select>
                <TenantFilter includeArchived value={tenantFilter} onChange={value => { setTenantFilter(value); setPage(1); }} />
                {(activeFilter || registrationFilter || tenantFilter) && (
                    <button
                        className="btn btn-secondary btn-sm"
                        onClick={() => {
                            setActiveFilter('');
                            setRegistrationFilter('');
                            setTenantFilter('');
                            setPage(1);
                        }}
                    >
                        <RotateCcw size={14} />
                        Reset
                    </button>
                )}
                <button ref={addButton} type="button" className="btn btn-primary btn-sm" onClick={() => setAdding(true)}>Add a line</button>
            </div>

            {/* Table */}
            <div className="table-container">
                {loading || loadedQuery !== query ? (
                    <div className="table-loading">
                        <div className="loading-spinner"></div>
                        <p>Loading phone lines…</p>
                    </div>
                ) : error ? (
                    <div className="error-banner">
                        <p>{error}</p>
                        <button onClick={fetchTrunks}>Retry</button>
                    </div>
                ) : trunks.length === 0 ? (
                    <div className="empty-state">
                        <p>No phone lines found. Try adjusting the filters.</p>
                    </div>
                ) : (
                    <table className="data-table campaigns-table">
                        <thead>
                            <tr>
                                <th>Line</th>
                                <th>Account</th>
                                <th>Address</th>
                                <th>Direction</th>
                                <th>Role</th>
                                <th>Switched on</th>
                                <th>Sign-in details saved</th>
                                <th>Registration</th>
                                <th>Detail</th>
                                <th>Last checked</th>
                                <th>Last tested</th>
                                <th>Created</th>
                                <th>Actions</th>
                            </tr>
                        </thead>
                        <tbody>
                            {trunks.map((trunk) => (
                                <tr key={trunk.id}>
                                    <td className="campaigns-table-wrap">{trunk.trunk_name}</td>
                                    <td className="campaigns-table-wrap">
                                        <div className="tenant-name-cell">
                                            <Building2 size={14} />
                                            <span>{trunk.tenant_name ?? NOT_AVAILABLE}</span>
                                        </div>
                                    </td>
                                    <td className="campaigns-table-wrap">{`${trunk.sip_domain}:${trunk.port} (${trunk.transport})`}</td>
                                    <td>
                                        <span className={`direction-badge direction-${trunk.direction || 'unknown'}`}>{trunk.direction || 'unknown'}</span>
                                    </td>
                                    <td>{trunk.role || NOT_AVAILABLE}</td>
                                    <td>{trunk.is_active ? 'Yes' : 'No'}</td>
                                    <td>{trunk.auth_configured ? 'Yes' : 'No'}</td>
                                    <td>
                                        {trunk.stale === true ? (
                                            <>
                                                <span className="call-status-badge status-default">Not current</span>
                                                <small> {ageWords(trunk.live_status_age_seconds)}</small>
                                            </>
                                        ) : (
                                            <span className={`call-status-badge ${registrationClass(trunk.live_registration_status)}`}>{registrationLabel(trunk.live_registration_status)}</span>
                                        )}
                                    </td>
                                    <td className="campaigns-table-wrap">{trunk.live_status_detail || NOT_AVAILABLE}</td>
                                    <td>{formatDate(trunk.live_status_checked_at)}</td>
                                    <td>{formatDate(trunk.last_tested_at)}</td>
                                    <td>{formatDate(trunk.created_at)}</td>
                                    <td>
                                        <button type="button" className="btn btn-secondary btn-sm" aria-label={`Switch ${trunk.is_active ? 'off' : 'on'} ${trunk.trunk_name}`}
                                            onClick={() => ask(trunk, !trunk.is_active)}>{trunk.is_active ? 'Switch off' : 'Switch on'}</button>
                                    </td>
                                </tr>
                            ))}
                        </tbody>
                    </table>
                )}
            </div>

            {/* Pagination */}
            {!loading && loadedQuery === query && !error && trunks.length > 0 && (
                <div className="pagination">
                    <span className="pagination-info">
                        Showing {((page - 1) * pageSize) + 1} - {Math.min(page * pageSize, total)} of {total}
                    </span>
                    <div className="pagination-controls">
                        <button
                            aria-label="Previous phone lines page"
                            className="btn btn-secondary btn-sm"
                            onClick={() => setPage(p => Math.max(1, p - 1))}
                            disabled={page === 1}
                        >
                            <ChevronLeft size={16} />
                        </button>
                        <span className="page-indicator">Page {page} of {totalPages}</span>
                        <button
                            aria-label="Next phone lines page"
                            className="btn btn-secondary btn-sm"
                            onClick={() => setPage(p => Math.min(totalPages, p + 1))}
                            disabled={page >= totalPages}
                        >
                            <ChevronRight size={16} />
                        </button>
                    </div>
                </div>
            )}

            <ConfirmationModal
                isOpen={change !== null}
                title={change?.on ? 'Switch line on?' : 'Switch line off?'}
                message={change ? `Switch ${change.on ? 'on' : 'off'} the line "${change.trunk.trunk_name}" of the workspace "${change.trunk.tenant_name ?? change.trunk.tenant_id}"? ${change.on
                    ? 'Calls can use this line once it is on.' : 'Calls that need this line can no longer go out.'}` : ''}
                confirmLabel={change?.on ? 'Switch on line' : 'Switch off line'}
                variant={change?.on ? 'info' : 'danger'}
                reason={reason}
                onReasonChange={setReason}
                reasonLabel="Reason"
                reasonPlaceholder="Why are you doing this?"
                reasonMinLength={3}
                reasonHelp="Write 3 to 500 characters. We keep this reason in the staff records."
                confirmDisabled={reason.trim().length > 500}
                onConfirm={() => void send()}
                onCancel={() => { if (!pending.current) setChange(null); }}
                loading={sending}
                error={changeError}
                returnFocusFallback={addButton}
            />
            {adding && <AddLineForm generation={generation} keys={keys} returnFocusFallback={addButton}
                onClose={() => setAdding(false)}
                onAdded={(result) => { setAdding(false); setNotice(result); void reload.current(); }} />}
        </div>
    );
}
