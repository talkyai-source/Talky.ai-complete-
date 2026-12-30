import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom';
import { AuthProvider, useAuth } from './lib/auth';
import { adminLanding } from './lib/admin-routes';
import { AdminRouteGuard } from './components/AdminRouteGuard';
import { LoginPage } from './pages/LoginPage';
import { CommandCenterPage } from './pages/CommandCenterPage';
import { TenantsPage } from './pages/TenantsPage';
import { PartnersPage } from './pages/PartnersPage';
import { CallsPage } from './pages/CallsPage';
import { CampaignsPage } from './pages/CampaignsPage';
import { TrunksPage } from './pages/TrunksPage';
import { PaymentsPage } from './pages/PaymentsPage';
import { ActionsPage } from './pages/ActionsPage';
import { ConnectorsPage } from './pages/ConnectorsPage';
import { UsersPage } from './pages/UsersPage';
import { UsageCostPage } from './pages/UsageCostPage';
import { PlansPage } from './pages/PlansPage';
import { IncidentsPage } from './pages/IncidentsPage';
import { SystemHealthPage } from './pages/SystemHealthPage';
import { InboundControlPage } from './pages/InboundControlPage';
import { ContactEnquiriesPage } from './pages/ContactEnquiriesPage';
import { SupportTicketsPage } from './pages/SupportTicketsPage';
import { SupportTicketPage } from './pages/SupportTicketPage';
import { SupportArticlesPage } from './pages/SupportArticlesPage';
import { NumberRequestsPage } from './pages/NumberRequestsPage';
import { NumberRequestPage } from './pages/NumberRequestPage';
import { DoNotCallPage } from './pages/DoNotCallPage';
import { SafetyPage } from './pages/SafetyPage';
import { EmergencyAccessPage } from './pages/EmergencyAccessPage';
import { StoredKeysPage } from './pages/StoredKeysPage';
import { DataRequestsPage } from './pages/DataRequestsPage';
import { AuditLogPage } from './pages/AuditLogPage';
import './index.css';

const PLATFORM_ROLES = ['platform_admin', 'super_admin'];

function HomeRoute() {
  const { user, isAuthenticated } = useAuth();
  if (isAuthenticated && adminLanding(user?.role) !== '/') return <Navigate to={adminLanding(user?.role)} replace />;
  return <AdminRouteGuard><CommandCenterPage /></AdminRouteGuard>;
}

function App() {
  return (
    <AuthProvider>
      <BrowserRouter>
        <Routes>
          {/* Public Route */}
          <Route path="/login" element={<LoginPage />} />

          {/* Protected Admin Routes */}
          <Route path="/enquiries" element={
            <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
              <ContactEnquiriesPage />
            </AdminRouteGuard>
          } />
          <Route
            path="/"
            element={
              <HomeRoute />
            }
          />
          <Route
            path="/command-center"
            element={
              <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
                <CommandCenterPage />
              </AdminRouteGuard>
            }
          />
          <Route
            path="/tenants"
            element={
              <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
                <TenantsPage />
              </AdminRouteGuard>
            }
          />
          <Route path="/partners" element={
            <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
              <PartnersPage />
            </AdminRouteGuard>
          } />
          <Route
            path="/calls"
            element={
              <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
                <CallsPage />
              </AdminRouteGuard>
            }
          />
          <Route
            path="/campaigns"
            element={
              <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
                <CampaignsPage />
              </AdminRouteGuard>
            }
          />
          <Route
            path="/trunks"
            element={
              <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
                <TrunksPage />
              </AdminRouteGuard>
            }
          />
          <Route
            path="/payments"
            element={
              <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
                <PaymentsPage />
              </AdminRouteGuard>
            }
          />
          <Route
            path="/inbound"
            element={
              <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
                <InboundControlPage />
              </AdminRouteGuard>
            }
          />
          <Route
            path="/actions"
            element={
              <AdminRouteGuard>
                <ActionsPage />
              </AdminRouteGuard>
            }
          />
          <Route
            path="/connectors"
            element={
              <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
                <ConnectorsPage />
              </AdminRouteGuard>
            }
          />
          <Route
            path="/users"
            element={
              <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
                <UsersPage />
              </AdminRouteGuard>
            }
          />
          <Route
            path="/usage-cost"
            element={
              <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
                <UsageCostPage />
              </AdminRouteGuard>
            }
          />
          <Route
            path="/plans"
            element={
              <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
                <PlansPage />
              </AdminRouteGuard>
            }
          />
          <Route
            path="/incidents"
            element={
              <AdminRouteGuard>
                <IncidentsPage />
              </AdminRouteGuard>
            }
          />
          <Route
            path="/system-health"
            element={
              <AdminRouteGuard>
                <SystemHealthPage />
              </AdminRouteGuard>
            }
          />
          <Route path="/support" element={
            <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
              <SupportTicketsPage />
            </AdminRouteGuard>
          } />
          <Route path="/support/articles" element={
            <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
              <SupportArticlesPage />
            </AdminRouteGuard>
          } />
          <Route path="/support/:id" element={
            <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
              <SupportTicketPage />
            </AdminRouteGuard>
          } />
          <Route path="/number-requests" element={
            <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
              <NumberRequestsPage />
            </AdminRouteGuard>
          } />
          <Route path="/number-requests/:tenantId/:requestId" element={
            <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
              <NumberRequestPage />
            </AdminRouteGuard>
          } />

          <Route path="/do-not-call" element={
            <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
              <DoNotCallPage />
            </AdminRouteGuard>
          } />
          <Route path="/safety" element={
            <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
              <SafetyPage />
            </AdminRouteGuard>
          } />
          <Route path="/emergency-access" element={
            <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
              <EmergencyAccessPage />
            </AdminRouteGuard>
          } />
          <Route path="/stored-keys" element={
            <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
              <StoredKeysPage />
            </AdminRouteGuard>
          } />
          <Route path="/data-requests" element={
            <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
              <DataRequestsPage />
            </AdminRouteGuard>
          } />
          <Route path="/audit-log" element={
            <AdminRouteGuard allowedRoles={PLATFORM_ROLES}>
              <AuditLogPage />
            </AdminRouteGuard>
          } />

          {/* Catch all - redirect to dashboard */}
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </BrowserRouter>
    </AuthProvider>
  );
}

export default App;
