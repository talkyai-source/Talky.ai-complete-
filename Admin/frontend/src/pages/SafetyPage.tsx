import { useState } from 'react';
import { ShieldAlert } from 'lucide-react';
import { OpsPage } from '../components/ops/OpsUi';
import { AbuseAlerts } from '../components/ops/AbuseAlerts';
import { SecurityEvents } from '../components/ops/SecurityEvents';

export function SafetyPage() {
    const [tab, setTab] = useState<'abuse' | 'security'>('abuse');
    return (
        <OpsPage icon={<ShieldAlert />} title="Safety" description="Suspicious calling and security warnings.">
            <div className="page-tabs" role="tablist" aria-label="Safety sections">
                {(['abuse', 'security'] as const).map((id) => (
                    <button key={id} role="tab" aria-selected={tab === id} className={`page-tab ${tab === id ? 'active' : ''}`} onClick={() => setTab(id)}>
                        {id === 'abuse' ? 'Abuse alerts' : 'Security events'}
                    </button>
                ))}
            </div>
            {tab === 'abuse' ? <AbuseAlerts /> : <SecurityEvents />}
        </OpsPage>
    );
}
