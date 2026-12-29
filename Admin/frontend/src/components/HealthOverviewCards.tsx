import { Clock, Cpu, HardDrive, Server, Loader2, RefreshCw } from 'lucide-react';
import { api } from '../lib/api';
import { useAdminRead } from '../lib/use-admin-read';
import { validDetailedHealth } from '../lib/health-contracts';
import { observedAt } from '../lib/health-display';

const loadHealthOverviewCards = () => api.getDetailedHealth();

export function HealthOverviewCards() {
    const { data: health, loading, error, refresh: fetchHealth } = useAdminRead(loadHealthOverviewCards, 30000, validDetailedHealth);

    if (loading) {
        return (
            <div className="health-overview-cards">
                <div className="loading-state">
                    <Loader2 className="animate-spin" size={24} />
                    <span>Loading system metrics...</span>
                </div>
            </div>
        );
    }

    if (error || !health) {
        return (
            <div className="health-overview-cards">
                <div className="error-state">
                    <span role="alert">System metrics unavailable: {error ?? 'No data returned'}</span>
                    <button className="btn btn-sm btn-secondary" onClick={fetchHealth}>
                        <RefreshCw size={14} /> Retry
                    </button>
                </div>
            </div>
        );
    }

    const cards = [
        {
            icon: <Clock size={24} />,
            label: 'API Process Uptime',
            value: health.uptime_display,
            subtext: `${Math.floor(health.uptime_seconds / 3600)} hours`,
            color: 'var(--accent-green)'
        },
        {
            icon: <HardDrive size={24} />,
            label: 'Memory Usage',
            value: `${(health.memory_usage_mb / 1024).toFixed(1)} GB`,
            subtext: `${health.memory_percent.toFixed(1)}% of ${(health.memory_total_mb / 1024).toFixed(1)} GB`,
            color: health.memory_percent > 80 ? 'var(--accent-red)' : 'var(--accent-blue)'
        },
        {
            icon: <HardDrive size={24} />,
            label: 'Disk Usage',
            value: `${health.disk_usage_percent.toFixed(1)}%`,
            subtext: `${health.disk_free_gb.toFixed(1)} GB free`,
            color: health.disk_usage_percent > 85 ? 'var(--accent-red)' : 'var(--accent-blue)'
        },
        {
            icon: <Cpu size={24} />,
            label: 'CPU Usage',
            value: `${health.cpu_usage_percent.toFixed(1)}%`,
            subtext: health.os_info,
            color: health.cpu_usage_percent > 70 ? 'var(--accent-orange)' : 'var(--accent-green)'
        },
        {
            icon: <Server size={24} />,
            label: 'Version',
            value: health.version,
            subtext: `Python ${health.python_version}`,
            color: 'var(--accent-purple)'
        }
    ];

    const watch = health.health_watch;
    // The watch runs every `interval_seconds`; older than twice that, or no run on record, it is not reporting.
    // A server from before 23 November 2026 does not send the field at all (undefined): then nothing is
    // claimed either way, as before. This panel goes live on merge, the server on its next release.
    const silent = watch !== undefined && (!watch || watch.overall === 'unknown' || watch.age_seconds == null
        || watch.age_seconds > 2 * watch.interval_seconds);
    const silentFor = watch?.age_seconds == null ? 'more than 10 minutes' : `${Math.max(1, Math.floor(watch.age_seconds / 60))} minutes`;
    const watchAlerts = watch?.overall === 'alert' ? watch.alerting : [];

    return (
        <>
        {watchAlerts.length > 0 && (
            <div role="alert" className="health-watch-banner" style={{ border: '1px solid var(--accent-red)', color: 'var(--text-red)', borderRadius: 8, padding: '12px 16px', marginBottom: 12 }}>
                <strong>The health watch reports {watchAlerts.length === 1 ? 'a problem' : `${watchAlerts.length} problems`}.</strong>
                <ul>{watchAlerts.map((check) => <li key={check.name}>{check.sentence}</li>)}</ul>
            </div>
        )}
        {silent && (
            <div role="status" className="health-watch-banner" style={{ border: '1px solid var(--accent-orange)', borderRadius: 8, padding: '12px 16px', marginBottom: 12 }}>
                The health watch has not reported for {silentFor}. This page cannot say the server is healthy.
            </div>
        )}
        <p className="text-muted">{health.metrics_scope.replace(/\.$/, '')}. Observed {observedAt(health.checked_at)}.</p>
        <div className="health-overview-cards">
            {cards.map((card, index) => (
                <div className="health-card" key={index}>
                    <div className="health-card-icon" style={{ color: card.color }}>
                        {card.icon}
                    </div>
                    <div className="health-card-content">
                        <span className="health-card-label">{card.label}</span>
                        <span className="health-card-value">{card.value}</span>
                        <span className="health-card-subtext">{card.subtext}</span>
                    </div>
                </div>
            ))}
        </div>
        </>
    );
}
