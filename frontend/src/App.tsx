import { Navigate, Route, Routes } from "react-router-dom";
import Layout from "./components/Layout";
import { Spinner } from "./components/ui";
import { useAuth } from "./auth";
import Login from "./pages/Login";
import Overview from "./pages/Overview";
import Payments from "./pages/Payments";
import PaymentDetail from "./pages/PaymentDetail";
import Refunds from "./pages/Refunds";
import Approvals from "./pages/Approvals";
import Providers from "./pages/Providers";
import Reconciliation from "./pages/Reconciliation";
import Webhooks from "./pages/Webhooks";
import Events from "./pages/Events";
import Agents from "./pages/Agents";
import Assistant from "./pages/Assistant";
import Knowledge from "./pages/Knowledge";
import Simulator from "./pages/Simulator";
import Audit from "./pages/Audit";
import System from "./pages/System";

export default function App() {
  const { me, loading } = useAuth();
  if (loading) return <Spinner label="Checking your session…" />;
  if (!me) return <Login />;
  return (
    <Routes>
      <Route element={<Layout />}>
        <Route index element={<Overview />} />
        <Route path="payments" element={<Payments />} />
        <Route path="payments/:paymentId" element={<PaymentDetail />} />
        <Route path="refunds" element={<Refunds />} />
        <Route path="approvals" element={<Approvals />} />
        <Route path="providers" element={<Providers />} />
        <Route path="reconciliation" element={<Reconciliation />} />
        <Route path="webhooks" element={<Webhooks />} />
        <Route path="events" element={<Events />} />
        <Route path="agents" element={<Agents />} />
        <Route path="assistant" element={<Assistant />} />
        <Route path="knowledge" element={<Knowledge />} />
        <Route path="simulator" element={<Simulator />} />
        <Route path="audit" element={<Audit />} />
        <Route path="system" element={<System />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Route>
    </Routes>
  );
}
