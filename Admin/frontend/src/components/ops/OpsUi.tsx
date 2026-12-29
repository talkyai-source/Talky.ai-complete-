import { useState, type ReactNode } from 'react';
import { RefreshCw } from 'lucide-react';
import { Sidebar } from '../Sidebar';
import { Header } from '../Header';
import { ConfirmationModal } from '../ConfirmationModal';
import { useAuthGeneration } from '../../lib/use-auth-generation';
import type { ConfirmedAction, OpsRead } from './ops-hooks';
import './ops.css';

/** The usual page frame. The content is remounted on every sign-in change, so nothing from an
 *  earlier account (a new key, a session token, a person's data) stays on screen. */
export function OpsPage({ icon, title, description, children }: { icon: ReactNode; title: string; description: string; children: ReactNode }) {
    const generation = useAuthGeneration();
    return (
        <div className="app-layout">
            <Sidebar />
            <main className="main-content">
                <Header />
                <div className="dashboard-content ops-page">
                    <div className="page-header">
                        <div className="page-header-icon">{icon}</div>
                        <div>
                            <h1 className="page-title">{title}</h1>
                            <p className="page-description">{description}</p>
                        </div>
                    </div>
                    <div className="ops-stack" key={generation}>{children}</div>
                </div>
            </main>
        </div>
    );
}

export function OpsCard({ title, note, actions, children }: { title: string; note?: ReactNode; actions?: ReactNode; children: ReactNode }) {
    return (
        <section className="card" aria-label={title}>
            <div className="card-header ops-card-header">
                <h3 className="card-title">{title}</h3>
                <div className="ops-actions">{note && <span className="card-count">{note}</span>}{actions}</div>
            </div>
            <div className="card-body">{children}</div>
        </section>
    );
}

/** Loading, no permission, failed and empty, then the data. */
export function ReadState<T>({ read, what, empty, emptyText, children }: {
    read: OpsRead<T>; what: string; empty?: (data: T) => boolean; emptyText?: string; children: (data: T) => ReactNode;
}) {
    if (read.data === null && read.loading) {
        return <div className="table-loading" role="status"><RefreshCw className="spinning" size={20} /><span>Loading {what}…</span></div>;
    }
    if (read.data === null) {
        const refused = read.error?.status === 403;
        return (
            <div className="error-banner" role="alert">
                <p>{refused ? `You do not have permission to see ${what}. The server said: ` : `${what[0].toUpperCase()}${what.slice(1)} could not be loaded: `}{read.error?.message}</p>
                <button onClick={read.reload}>Retry</button>
            </div>
        );
    }
    if (empty?.(read.data)) return <div className="empty-state"><p>{emptyText}</p></div>;
    return <>{children(read.data)}</>;
}

export function Table({ label, head, children }: { label: string; head: string[]; children: ReactNode }) {
    return (
        <div className="table-container">
            <table className="data-table" aria-label={label}>
                <thead><tr>{head.map((cell) => <th key={cell}>{cell}</th>)}</tr></thead>
                <tbody>{children}</tbody>
            </table>
        </div>
    );
}

export function Field({ label, help, children }: { label: string; help?: string; children: ReactNode }) {
    return <label className="ops-field"><span>{label}</span>{children}{help && <small>{help}</small>}</label>;
}

/** Name and value pairs for a details card; empty values are left out. */
export function Facts({ items }: { items: [string, ReactNode][] }) {
    return (
        <dl className="ops-facts">
            {items.filter(([, value]) => value !== null && value !== undefined && value !== '' && value !== '-').map(([name, value]) => (
                <div key={name}><dt>{name}</dt><dd>{value}</dd></div>
            ))}
        </dl>
    );
}

export function Saved({ action }: { action: ConfirmedAction }) {
    return action.saved ? <div className="success-banner" role="status">{action.saved}</div> : null;
}

export function ConfirmDialog({ action }: { action: ConfirmedAction }) {
    const { ask } = action;
    if (!ask) return null;
    return (
        <ConfirmationModal
            isOpen
            title={ask.title}
            message={ask.message}
            confirmLabel={ask.confirmLabel}
            variant={ask.variant ?? 'warning'}
            onConfirm={() => void action.confirm()}
            onCancel={action.cancel}
            loading={action.busy}
            confirmDisabled={action.spent}
            error={action.error}
            {...(ask.reasonLabel ? {
                reason: action.reason, onReasonChange: action.setReason, reasonLabel: ask.reasonLabel,
                reasonAnyNonBlank: true, reasonPlaceholder: 'Write a short reason', reasonHelp: 'This is saved with the action.',
            } : {})}
        />
    );
}

/** A value the server gives only once. It lives in this component's parent state until "Done". */
export function OneTimeValue({ label, value, warning, onDone }: { label: string; value: string; warning: string; onDone: () => void }) {
    const [copied, setCopied] = useState('');
    const copy = () => {
        void Promise.resolve().then(() => navigator.clipboard.writeText(value))
            .then(() => setCopied('Copied.'), () => setCopied('Could not copy. Select the text and copy it yourself.'));
    };
    return (
        <div className="info-banner ops-once" role="alert">
            <strong>{label}: shown only now</strong>
            <p>{warning}</p>
            <code className="ops-secret">{value}</code>
            <div className="ops-actions">
                <button type="button" className="btn btn-primary" onClick={copy}>Copy</button>
                <button type="button" className="btn btn-secondary" onClick={onDone}>Done, remove it from the screen</button>
                <span role="status">{copied}</span>
            </div>
        </div>
    );
}
