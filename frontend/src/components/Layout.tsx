import { NavLink, Outlet } from "react-router-dom";
import { Activity, BadgeCheck, Bot, BookOpen, Boxes, CreditCard, GitCompare, HeartPulse, LayoutDashboard, LogOut, Network, RotateCcw, ScrollText, Send, Webhook, Zap } from "lucide-react";
import { useAuth } from "../auth";

export const NAV = [
  { to: "/", label: "Overview", icon: LayoutDashboard, end: true },
  { to: "/payments", label: "Payments", icon: CreditCard },
  { to: "/refunds", label: "Refunds", icon: RotateCcw },
  { to: "/approvals", label: "Approvals", icon: BadgeCheck },
  { to: "/providers", label: "Providers & Routing", icon: Network },
  { to: "/reconciliation", label: "Reconciliation", icon: GitCompare },
  { to: "/webhooks", label: "Webhooks", icon: Webhook },
  { to: "/events", label: "Events & DLQ", icon: Boxes },
  { to: "/agents", label: "AI Agents", icon: Bot },
  { to: "/assistant", label: "Ops Assistant", icon: Send },
  { to: "/knowledge", label: "Knowledge Base", icon: BookOpen },
  { to: "/simulator", label: "Traffic Simulator", icon: Zap },
  { to: "/audit", label: "Audit & Risk", icon: ScrollText },
  { to: "/system", label: "System Health", icon: HeartPulse },
] as const; // the 15th page, Payment Detail, is reached from the Payments list

export default function Layout() {
  const { me, logout } = useAuth();
  return (
    <div className="flex min-h-screen">
      <aside className="hidden w-60 shrink-0 flex-col border-r border-slate-200 bg-white md:flex">
        <div className="flex items-center gap-2 px-4 py-4">
          <Activity className="h-5 w-5 text-indigo-600" />
          <span className="text-base font-semibold">PayShield 2.0</span>
        </div>
        <nav aria-label="Main" className="flex-1 space-y-0.5 px-2">
          {NAV.map(({ to, label, icon: Icon, ...rest }) => (
            <NavLink key={to} to={to} end={"end" in rest} className={({ isActive }) => `flex items-center gap-2 rounded-lg px-3 py-2 text-sm ${isActive ? "bg-indigo-50 font-medium text-indigo-700" : "text-slate-600 hover:bg-slate-50"}`}>
              <Icon className="h-4 w-4" />{label}
            </NavLink>
          ))}
        </nav>
        <div className="border-t border-slate-100 p-3 text-xs text-slate-500">
          <div className="truncate font-medium text-slate-700">{me?.email}</div>
          <div className="mb-2">{me?.role}</div>
          <button onClick={logout} className="inline-flex items-center gap-1 text-slate-600 hover:text-slate-900"><LogOut className="h-3.5 w-3.5" />Sign out</button>
        </div>
      </aside>
      <main className="min-w-0 flex-1 p-4 md:p-6">
        <div className="mb-4 rounded-lg border border-indigo-100 bg-indigo-50 px-3 py-2 text-xs text-indigo-900">
          Payment execution is deterministic. AI is intelligent. Financial authorization is controlled by humans.
        </div>
        <Outlet />
      </main>
    </div>
  );
}
