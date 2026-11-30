"use client";

import { useState, useEffect, useCallback, useRef } from "react";
import { usePathname, useRouter } from "next/navigation";
import Link from "next/link";
import { getAccessToken, setAccessToken, apiFetch, ensureValidToken, bootAuthFromCookie, hasMinRole, logClient } from "@/lib/api";
import { cn } from "@/lib/utils";
import { ThemeToggle } from "@/components/ThemeToggle";
import { ErrorBoundary } from "@/components/ErrorBoundary";
import {
  Network,
  Activity,
  Globe,
  ArrowDownToLine,
  ArrowLeftRight,
  Timer,
  Radar,
  Route,
  LayoutGrid,
  Lock,
  ScrollText,
  AlertTriangle,
  FileText,
  Users,
  ClipboardList,
  FileClock,
  Settings,
  Bell,
  Menu,
} from "lucide-react";
import { formatDateTime } from "@/lib/constants";
interface ActiveAlert {
  rule_id: string;
  rule_name: string;
  severity: string;
  site_name: string | null;
  since: string | null;
  value: number | null;
  degraded: boolean;
}

const NAV_ITEMS = [
  { href: "/dashboard/overview", label: "Overview", Icon: Activity },
  { href: "/dashboard/traffic", label: "Traffic Internet", Icon: Globe },
  { href: "/dashboard/traffic-inbound", label: "Traffic Inbound", Icon: ArrowDownToLine },
  { href: "/dashboard/traffic-internal", label: "Traffic Internal", Icon: ArrowLeftRight },
  { href: "/dashboard/sdwan", label: "SD-WAN SLA", Icon: Timer },
  { href: "/dashboard/ping", label: "Ping Monitor", Icon: Radar },
  { href: "/dashboard/mtr", label: "MTR Monitor", Icon: Route },
  { href: "/dashboard/resources", label: "Network Devices", Icon: LayoutGrid },
  { href: "/dashboard/vpn", label: "VPN Sessions", Icon: Lock },
  { href: "/dashboard/raw-data", label: "Raw Data", Icon: ScrollText },
  { href: "/dashboard/alerts", label: "Alerts", Icon: AlertTriangle },
  { href: "/dashboard/reports", label: "Reports", Icon: FileText, minRole: "operator" },
  { href: "/dashboard/users", label: "Users", Icon: Users, minRole: "superadmin" },
  { href: "/dashboard/activity-logs", label: "Activity Logs", Icon: ClipboardList, minRole: "superadmin" },
  { href: "/dashboard/system-logs", label: "System Logs", Icon: FileClock, minRole: "admin" },
  { href: "/dashboard/settings", label: "Settings", Icon: Settings },
];

export default function DashboardLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  const pathname = usePathname();
  const router = useRouter();
  const [sidebarOpen, setSidebarOpen] = useState(true);
  const [activeAlerts, setActiveAlerts] = useState<ActiveAlert[]>([]);
  const [notifOpen, setNotifOpen] = useState(false);
  const [user, setUser] = useState<{ username: string; role: string; full_name: string } | null>(null);
  const [authChecked, setAuthChecked] = useState(false);
  const [tokenPresent, setTokenPresent] = useState(false);
  const [profileOpen, setProfileOpen] = useState(false);
  const [isMobile, setIsMobile] = useState(false);
  const profileRef = useRef<HTMLDivElement>(null);

  const isSuperAdmin = user?.role === "superadmin";

  // Close profile dropdown on outside click
  useEffect(() => {
    function handleClick(e: MouseEvent) {
      if (profileRef.current && !profileRef.current.contains(e.target as Node)) {
        setProfileOpen(false);
      }
    }
    document.addEventListener("mousedown", handleClick);
    return () => document.removeEventListener("mousedown", handleClick);
  }, []);

  // Mobile breakpoint detection
  useEffect(() => {
    const mq = window.matchMedia("(max-width: 768px)");
    const handler = (e: MediaQueryListEvent) => {
      setIsMobile(e.matches);
      if (e.matches) setSidebarOpen(false);
    };
    setIsMobile(mq.matches);
    if (mq.matches) setSidebarOpen(false);
    mq.addEventListener("change", handler);
    return () => mq.removeEventListener("change", handler);
  }, []);

  const fetchUser = useCallback(async () => {
    try {
      const resp = await apiFetch<{ data: any }>("/api/v1/users/me");
      if (resp?.data) {
        setUser({
          username: resp.data.username,
          role: resp.data.role,
          full_name: resp.data.full_name,
        });
      }
    } catch { /* ignore */ }
  }, []);

  // Header bell follows the live alert-engine state: currently-FIRING rules, which
  // auto-clear as they resolve (no stored/unread notification rows).
  const fetchActiveAlerts = useCallback(async () => {
    try {
      const resp = await apiFetch<{ data: ActiveAlert[] }>("/api/v1/alerts/active?limit=20");
      setActiveAlerts(resp.data || []);
    } catch { /* ignore */ }
  }, []);

  useEffect(() => {
    async function initAuth() {
      // bootAuthFromCookie: tries refresh cookie, signals authBootDone
      const token = await bootAuthFromCookie();
      if (!token) {
        setTokenPresent(false);
        setAuthChecked(true);
        router.push("/login");
        return;
      }
      setTokenPresent(true);
      setAuthChecked(true);
    }
    initAuth();
  }, [router]);

  // Global catch-all: unhandled promise rejections ship to the System Logs
  // sink (ErrorBoundary only covers render errors; apiFetch only covers 5xx).
  // Backend clamps level and redacts payloads — never include tokens here.
  useEffect(() => {
    const onReject = (e: PromiseRejectionEvent) => {
      const reason = e.reason instanceof Error ? e.reason.message : String(e.reason ?? "unknown");
      logClient("ERROR", "frontend.unhandled_rejection", reason);
    };
    window.addEventListener("unhandledrejection", onReject);
    return () => window.removeEventListener("unhandledrejection", onReject);
  }, []);

  // ponytail: removed WS push — backend /ws/alerts deleted, SSE handles real-time alerts.
  // 30s polling for notifications is sufficient (dashboard already polls).
  const [wsConnected, setWsConnected] = useState(false);

  useEffect(() => {
    if (!tokenPresent) return;
    fetchUser();
    fetchActiveAlerts();

    const interval = setInterval(fetchActiveAlerts, 30000);
    return () => {
      clearInterval(interval);
    };
  }, [fetchUser, fetchActiveAlerts, tokenPresent]);

  const unreadCount = activeAlerts.length;

  async function handleLogout() {
    await fetch("/auth/logout", { method: "POST", credentials: "include" });
    setAccessToken(null);
    router.push("/login");
  }

  return (
    <div className="flex h-screen overflow-hidden">
      {!authChecked ? (
        <div className="flex-1 flex items-center justify-center bg-background">
          <div className="text-center space-y-3">
            <div className="w-8 h-8 border-2 border-primary border-t-transparent rounded-full animate-spin mx-auto" />
            <p className="text-sm text-muted-foreground">Verifying session...</p>
          </div>
        </div>
      ) : !tokenPresent ? (
        <div className="flex-1 flex items-center justify-center bg-background">
          <p className="text-sm text-muted-foreground">Redirecting to login...</p>
        </div>
      ) : (
      <>
      {isMobile && sidebarOpen && (
        <div
          className="fixed inset-0 z-40 bg-black/50"
          onClick={() => setSidebarOpen(false)}
        />
      )}
      <aside
        className={cn(
          "flex flex-col bg-card border-r transition-all duration-200",
          isMobile ? "fixed inset-y-0 left-0 z-50" : "relative",
          sidebarOpen ? "w-60" : "w-16"
        )}
      >
        <div className="flex items-center h-14 px-4 border-b">
          <button
            onClick={() => setSidebarOpen(!sidebarOpen)}
            className="text-sm font-bold tracking-tight flex items-center gap-2"
          >
            <Network className="h-5 w-5 text-primary shrink-0" />
            {sidebarOpen ? "NOD" : ""}
          </button>
        </div>
        <nav className="flex-1 overflow-y-auto py-2">
          {NAV_ITEMS.filter((item) => {
            // If no minRole, always show (e.g. Overview, Settings)
            if (!item.minRole) return true;
            // Otherwise check role hierarchy
            return hasMinRole(item.minRole as "viewer" | "operator" | "admin" | "superadmin");
          }).map((item) => {
            return (
            <Link
              key={item.href}
              href={item.href}
              onClick={() => { if (isMobile) setSidebarOpen(false); }}
              className={cn(
                "flex items-center gap-3 px-4 py-2.5 text-sm transition-colors",
                pathname === item.href
                  ? "bg-primary/10 text-primary font-medium"
                  : "text-muted-foreground hover:bg-muted"
              )}
            >
              <item.Icon className="h-4 w-4 shrink-0" />
              {sidebarOpen && <span>{item.label}</span>}
            </Link>
          );
          })}
        </nav>
      </aside>

      <div className="flex-1 flex flex-col overflow-hidden">
        <header className="flex items-center justify-between h-14 px-6 border-b bg-card shrink-0">
          <div className="flex items-center gap-4">
            <button
              onClick={() => setSidebarOpen(!sidebarOpen)}
              className="text-muted-foreground hover:text-foreground"
              aria-label="Toggle sidebar"
            >
              <Menu className="h-5 w-5" />
            </button>
          </div>

          <div className="flex items-center gap-3">
            {/* Theme toggle */}
            <ThemeToggle />

            {/* Notification bell */}
            <div className="relative">
              <button
                onClick={() => { setNotifOpen(!notifOpen); setProfileOpen(false); }}
                className="relative p-1 text-muted-foreground hover:text-foreground"
                aria-label="Notifications"
              >
                <Bell className="h-5 w-5" />
                {unreadCount > 0 && (
                  <span className="absolute -top-1 -right-1 flex items-center justify-center w-5 h-5 text-xs font-bold text-white bg-destructive rounded-full">
                    {unreadCount}
                  </span>
                )}
              </button>

              {notifOpen && (
                <div className="absolute right-0 top-8 w-80 bg-card border rounded-lg shadow-lg z-50">
                  <div className="flex items-center justify-between p-3 border-b">
                    <h3 className="text-sm font-semibold">Active Alerts</h3>
                    <button
                      onClick={() => { setNotifOpen(false); router.push("/dashboard/alerts?tab=history"); }}
                      className="text-xs text-primary hover:underline"
                    >
                      View history
                    </button>
                  </div>
                  <div className="max-h-80 overflow-y-auto">
                    {activeAlerts.length === 0 ? (
                      <p className="p-4 text-sm text-muted-foreground text-center">No active alerts</p>
                    ) : (
                      activeAlerts.map((a) => (
                        <button
                          key={a.rule_id}
                          onClick={() => { setNotifOpen(false); router.push(`/dashboard/alerts?tab=history&rule_id=${a.rule_id}`); }}
                          className="w-full text-left p-3 border-b text-sm hover:bg-muted/50 transition-colors"
                        >
                          <div className="flex items-center gap-2">
                            <span className={cn("w-2 h-2 rounded-full shrink-0",
                              a.severity === "CRITICAL" && "bg-destructive",
                              a.severity === "WARNING" && "bg-warning",
                              a.severity === "INFO" && "bg-primary"
                            )} />
                            <span className="font-medium truncate">{a.rule_name}</span>
                            {a.degraded && <span className="text-[10px] text-amber-600 ml-auto shrink-0">data delayed</span>}
                          </div>
                          <p className="text-xs text-muted-foreground mt-1">
                            {a.site_name || "—"}
                            {a.since && <> · firing since {formatDateTime(a.since, { seconds: true, timeZone: "Asia/Jakarta" })}</>}
                          </p>
                        </button>
                      ))
                    )}
                  </div>
                </div>
              )}
            </div>

            {/* User profile dropdown */}
            <div className="relative" ref={profileRef}>
              <button
                onClick={() => { setProfileOpen(!profileOpen); setNotifOpen(false); }}
                className="flex items-center gap-2 p-1 text-sm rounded-lg hover:bg-muted transition-colors"
                aria-label="User menu"
              >
                <span className="w-8 h-8 rounded-full bg-primary/10 flex items-center justify-center text-sm font-medium text-primary">
                  {user?.username?.charAt(0).toUpperCase() || "?"}
                </span>
                <span className="hidden md:inline text-sm font-medium text-foreground">
                  {user?.username || "User"}
                </span>
                <span className="hidden md:inline text-xs text-muted-foreground">▾</span>
              </button>

              {profileOpen && (
                <div className="absolute right-0 top-10 w-56 bg-card border rounded-lg shadow-lg z-50 py-1">
                  <div className="px-3 py-2 border-b">
                    <p className="text-sm font-medium">{user?.full_name || user?.username}</p>
                    <p className="text-xs text-muted-foreground capitalize">{user?.role}</p>
                  </div>
                  <button
                    onClick={() => { setProfileOpen(false); router.push("/dashboard/settings"); }}
                    className="w-full text-left px-3 py-2 text-sm hover:bg-muted transition-colors"
                  >
                    <Settings className="inline h-4 w-4 mr-2" />
                    Profile Settings
                  </button>
                  <button
                    onClick={handleLogout}
                    className="w-full text-left px-3 py-2 text-sm text-destructive hover:bg-muted transition-colors"
                  >
                    Logout
                  </button>
                </div>
              )}
            </div>
          </div>
        </header>

        <main className="flex-1 overflow-y-auto p-6 bg-muted/20">
          <ErrorBoundary>
            {children}
          </ErrorBoundary>
        </main>
      </div>
    </>
      )}
    </div>
  );
}