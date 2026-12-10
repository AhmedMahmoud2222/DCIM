import { QueryClientProvider } from "@tanstack/react-query";
import { lazy, Suspense } from "react";
import { BrowserRouter, Outlet, Route, Routes } from "react-router-dom";

import { AppShell } from "@/components/layout/AppShell";
import { ProtectedRoute } from "@/components/layout/ProtectedRoute";
import { LoginPage } from "@/features/auth/LoginPage";
import { AuthBootstrap } from "@/features/auth/AuthBootstrap";

import { queryClient } from "./queryClient";
import { RouteErrorBoundary } from "./RouteErrorBoundary";

const CatalogHomePage = lazy(() => import("@/features/catalog-designer/CatalogHomePage").then((m) => ({ default: m.CatalogHomePage })));
const ManufacturerDetailPage = lazy(() => import("@/features/catalog-designer/ManufacturerDetailPage").then((m) => ({ default: m.ManufacturerDetailPage })));
const ModelDetailPage = lazy(() => import("@/features/catalog-designer/ModelDetailPage").then((m) => ({ default: m.ModelDetailPage })));
const RevisionCompareView = lazy(() => import("@/features/catalog-designer/RevisionCompareView").then((m) => ({ default: m.RevisionCompareView })));
const RevisionEditorPage = lazy(() => import("@/features/catalog-designer/RevisionEditorPage").then((m) => ({ default: m.RevisionEditorPage })));
const DashboardPage = lazy(() => import("@/features/dashboard/DashboardPage").then((m) => ({ default: m.DashboardPage })));
const EquipmentDetailPage = lazy(() => import("@/features/equipment/EquipmentDetailPage").then((m) => ({ default: m.EquipmentDetailPage })));
const EquipmentPage = lazy(() => import("@/features/equipment/EquipmentPage").then((m) => ({ default: m.EquipmentPage })));
const InstantiatePage = lazy(() => import("@/features/equipment/InstantiatePage").then((m) => ({ default: m.InstantiatePage })));
const GroupsPage = lazy(() => import("@/features/access/GroupsPage").then((m) => ({ default: m.GroupsPage })));
const UsersPage = lazy(() => import("@/features/access/UsersPage").then((m) => ({ default: m.UsersPage })));
const RoomFloorPlanPage = lazy(() => import("@/features/floor-plans/RoomFloorPlanPage").then((m) => ({ default: m.RoomFloorPlanPage })));
const FloorPlansPage = lazy(() => import("@/features/floor-plans/FloorPlansPage").then((m) => ({ default: m.FloorPlansPage })));
const CollectorsPage = lazy(() => import("@/features/integrations/CollectorsPage").then((m) => ({ default: m.CollectorsPage })));
const DiscoveryPage = lazy(() => import("@/features/integrations/DiscoveryPage").then((m) => ({ default: m.DiscoveryPage })));
const IntegrationsPage = lazy(() => import("@/features/integrations/IntegrationsPage").then((m) => ({ default: m.IntegrationsPage })));
const LocationsPage = lazy(() => import("@/features/locations/LocationsPage").then((m) => ({ default: m.LocationsPage })));
const CablesPage = lazy(() => import("@/features/network/CablesPage").then((m) => ({ default: m.CablesPage })));
const PassThroughsPage = lazy(() => import("@/features/network/PassThroughsPage").then((m) => ({ default: m.PassThroughsPage })));
const NeighborReviewPage = lazy(() => import("@/features/network/NeighborReviewPage").then((m) => ({ default: m.NeighborReviewPage })));
const ProfilesPage = lazy(() => import("@/features/network/ProfilesPage").then((m) => ({ default: m.ProfilesPage })));
const TracePage = lazy(() => import("@/features/network/TracePage").then((m) => ({ default: m.TracePage })));
const InfrastructurePage = lazy(() => import("@/features/locations/InfrastructurePage").then((m) => ({ default: m.InfrastructurePage })));
const SiteDetailPage = lazy(() => import("@/features/locations/SiteDetailPage").then((m) => ({ default: m.SiteDetailPage })));
const ManagedAssetsPage = lazy(() => import("@/features/managed-assets/ManagedAssetsPage").then((m) => ({ default: m.ManagedAssetsPage })));
const PowerAnalyticsPage = lazy(() => import("@/features/power/PowerAnalyticsPage").then((m) => ({ default: m.PowerAnalyticsPage })));
const PowerTopologyPage = lazy(() => import("@/features/power/PowerTopologyPage").then((m) => ({ default: m.PowerTopologyPage })));
const RackDetailPage = lazy(() => import("@/features/racks/RackDetailPage").then((m) => ({ default: m.RackDetailPage })));
const RacksPage = lazy(() => import("@/features/racks/RacksPage").then((m) => ({ default: m.RacksPage })));
const LifecycleSettingsPage = lazy(() => import("@/features/settings/LifecycleSettingsPage").then((m) => ({ default: m.LifecycleSettingsPage })));
const Layout3DPage = lazy(() => import("@/features/spatial3d/Layout3DPage").then((m) => ({ default: m.Layout3DPage })));
const AlarmRulesPage = lazy(() => import("@/features/telemetry/AlarmRulesPage").then((m) => ({ default: m.AlarmRulesPage })));
const EventsPage = lazy(() => import("@/features/telemetry/EventsPage").then((m) => ({ default: m.EventsPage })));
const TelemetryPage = lazy(() => import("@/features/telemetry/TelemetryPage").then((m) => ({ default: m.TelemetryPage })));

/** Shown inside the app shell while a route's code chunk downloads; same style as the
 * session-restore status in ProtectedRoute. */
function RouteFallback() {
  return <div role="status" aria-live="polite" className="text-sm text-fg-secondary">Loading…</div>;
}

function LazyRoutes() {
  return (
    <RouteErrorBoundary>
      <Suspense fallback={<RouteFallback />}>
        <Outlet />
      </Suspense>
    </RouteErrorBoundary>
  );
}

export function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <AuthBootstrap />
        <Routes>
          <Route path="/login" element={<LoginPage />} />
          <Route element={<ProtectedRoute />}>
            <Route element={<AppShell />}>
              <Route element={<LazyRoutes />}>
                <Route path="/" element={<DashboardPage />} />
                <Route path="/locations" element={<LocationsPage />} />
                <Route path="/infrastructure" element={<InfrastructurePage />} />
                <Route path="/sites/:siteId" element={<SiteDetailPage />} />
                <Route path="/managed-assets" element={<ManagedAssetsPage />} />
                <Route path="/racks" element={<RacksPage />} />
                <Route path="/racks/:rackId" element={<RackDetailPage />} />
                <Route path="/equipment" element={<EquipmentPage />} />
                <Route path="/equipment/instantiate" element={<InstantiatePage />} />
                <Route path="/equipment/:equipmentId" element={<EquipmentDetailPage />} />
                <Route path="/floor-plans" element={<FloorPlansPage />} />
                <Route path="/floor-plans/room/:roomId" element={<RoomFloorPlanPage />} />
                <Route path="/floor-plans/3d-layout" element={<Layout3DPage />} />
                <Route path="/events" element={<EventsPage />} />
                <Route path="/telemetry" element={<TelemetryPage />} />
                <Route path="/alarm-rules" element={<AlarmRulesPage />} />
                <Route path="/power" element={<PowerTopologyPage />} />
                <Route path="/power/analytics" element={<PowerAnalyticsPage />} />
                <Route path="/collectors" element={<CollectorsPage />} />
                <Route path="/integrations" element={<IntegrationsPage />} />
                <Route path="/discovery" element={<DiscoveryPage />} />
                <Route path="/discovery/neighbors" element={<NeighborReviewPage />} />
                <Route path="/network/profiles" element={<ProfilesPage />} />
                <Route path="/cables" element={<CablesPage />} />
                <Route path="/topology/pass-throughs" element={<PassThroughsPage />} />
                <Route path="/topology/trace" element={<TracePage />} />
                <Route path="/admin/users" element={<UsersPage />} />
                <Route path="/admin/groups" element={<GroupsPage />} />
                <Route path="/admin/catalog" element={<CatalogHomePage />} />
                <Route path="/admin/catalog/manufacturers/:manufacturerId" element={<ManufacturerDetailPage />} />
                <Route path="/admin/catalog/models/:modelId" element={<ModelDetailPage />} />
                <Route path="/admin/catalog/revisions/compare" element={<RevisionCompareView />} />
                <Route path="/admin/catalog/revisions/:revisionId" element={<RevisionEditorPage />} />
                <Route path="/settings/asset-management/lifecycle" element={<LifecycleSettingsPage />} />
                <Route path="/admin/settings/lifecycle" element={<LifecycleSettingsPage />} />
              </Route>
            </Route>
          </Route>
        </Routes>
      </BrowserRouter>
    </QueryClientProvider>
  );
}
