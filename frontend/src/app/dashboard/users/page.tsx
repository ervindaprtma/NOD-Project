"use client";

import { useState, useEffect } from "react";
import useSWR from "swr";
import { swrFetcher, getAccessToken, apiFetch, hasMinRole, getErrorMessage } from "@/lib/api";
import { cn } from "@/lib/utils";
import { formatDateTime } from "@/lib/constants";

const ROLES = ["viewer", "operator", "admin", "superadmin"] as const;
type Role = (typeof ROLES)[number];

// Must stay in sync with backend/app/schemas/user.py::_validate_password_complexity
const SPECIAL_CHARS = "@$!%*?&^#()_+=-{}[]:;\"'<>,.?/~`|\\";
function validatePasswordComplexity(pw: string): string | null {
  if (pw.length < 8) return "Password must be at least 8 characters.";
  if (!/[a-z]/.test(pw)) return "Password must contain at least one lowercase letter.";
  if (!/[A-Z]/.test(pw)) return "Password must contain at least one uppercase letter.";
  if (!/\d/.test(pw)) return "Password must contain at least one digit.";
  if (!new RegExp(`[${SPECIAL_CHARS.replace(/[\\\]\-]/g, "\\$&")}]`).test(pw))
    return "Password must contain at least one special character.";
  return null;
}

interface UserRecord {
  id: string;
  username: string;
  email: string;
  full_name: string;
  role: Role;
  is_active: boolean;
  must_change_password: boolean;
  last_login: string | null;
  created_at: string;
  updated_at: string;
}

interface SessionInfo {
  jti: string;
  source_ip: string;
  created_at: string | null;
  expires_at: string | null;
  is_valid: boolean;
  is_revoked: boolean;
}

interface SessionUser {
  user_id: string;
  username: string;
  full_name: string;
  role: Role;
  is_active: boolean;
  last_login: string | null;
  sessions: SessionInfo[];
  active_session_count: number;
}

export default function UsersPage() {
  const token = typeof window !== "undefined" ? getAccessToken() : null;
  const swrKey = token ? "/api/v1/users?limit=100" : null;

  const { data, error, isLoading, mutate } = useSWR<{ data: { users: UserRecord[]; total: number } }>(
    swrKey,
    swrFetcher
  );

  // Gate Delete on the session's own role. hasMinRole() reads a module-level token
  // that is null on first paint and never re-renders when it arrives, so the button
  // would flicker in for non-superadmins. /me is the authority the backend uses too.
  const { data: meData } = useSWR<{ data: UserRecord }>(
    token ? "/api/v1/users/me" : null,
    swrFetcher
  );
  const me = meData?.data;
  const isSuperadmin = me?.role === "superadmin";

  const [showCreate, setShowCreate] = useState(false);
  const [editingUser, setEditingUser] = useState<UserRecord | null>(null);
  const [toast, setToast] = useState<{ ok: boolean; msg: string } | null>(null);
  const [showSessions, setShowSessions] = useState(false);

  // Auto-dismiss toast after 5s (matches Settings/Distribute pattern)
  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 5000);
    return () => clearTimeout(t);
  }, [toast]);

  const users = data?.data?.users || [];

  // Sessions data (admin+ only)
  const sessionsSwrKey = token && hasMinRole("admin") ? "/api/v1/users/admin/sessions" : null;
  const { data: sessionsData, isLoading: sessionsLoading } = useSWR<{ data: SessionUser[] }>(
    sessionsSwrKey,
    swrFetcher
  );

  async function handleToggleActive(user: UserRecord) {
    if (user.role === "superadmin") {
      setToast({ ok: false, msg: `Cannot ${user.is_active ? "deactivate" : "activate"} superadmin account.` });
      return;
    }
    try {
      await apiFetch(`/api/v1/users/${user.id}`, {
        method: "PUT",
        body: JSON.stringify({ is_active: !user.is_active }),
      });
      mutate();
      setToast({
        ok: true,
        msg: `User ${user.username} ${user.is_active ? "deactivated" : "activated"} successfully.`,
      });
    } catch (err: unknown) {
      setToast({ ok: false, msg: getErrorMessage(err, "Failed to update user.") });
    }
  }

  async function handleDelete(user: UserRecord) {
    if (!confirm(`PERMANENTLY DELETE user "${user.username}"?\n\nThis action cannot be undone.`)) return;
    try {
      await apiFetch(`/api/v1/users/${user.id}`, { method: "DELETE" });
      mutate();
      setToast({ ok: true, msg: `User ${user.username} deleted permanently.` });
    } catch (err: unknown) {
      setToast({ ok: false, msg: getErrorMessage(err, "Failed to delete user.") });
    }
  }

  async function handleRevokeSession(userId: string, username: string, jti?: string) {
    const confirmed = window.confirm(
      jti ? "Revoke this session?" : "Revoke ALL active sessions for this user?"
    );
    if (!confirmed) return;

    try {
      if (jti) {
        await apiFetch(`/api/v1/users/${userId}/sessions/revoke`, {
          method: "POST",
          body: JSON.stringify({ jti }),
        });
      } else {
        await apiFetch(`/api/v1/users/${userId}/sessions/revoke`, {
          method: "POST",
          body: JSON.stringify({ revoke_all: true }),
        });
      }
      setToast({
        ok: true,
        msg: jti
          ? `Session for ${username} revoked.`
          : `All sessions for ${username} revoked.`,
      });
      mutate();
    } catch (err: unknown) {
      setToast({ ok: false, msg: getErrorMessage(err, "Failed to revoke session.") });
    }
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between flex-wrap gap-3">
        <h1 className="text-2xl font-bold tracking-tight">User Management</h1>
        <button
          onClick={() => setShowCreate(true)}
          className="px-4 py-2 text-sm bg-primary text-primary-foreground rounded-md hover:bg-primary/90"
        >
          + Create User
        </button>
      </div>

      {error && (
        <div className="p-4 rounded-lg bg-destructive/10 text-destructive text-sm">
          Failed to load users. You may not have admin privileges.
        </div>
      )}

      {/* Users table */}
      <div className="bg-card border rounded-lg overflow-hidden">
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b bg-muted/50 text-muted-foreground">
                <th className="text-left py-3 px-4">Username</th>
                <th className="text-left py-3 px-4">Full Name</th>
                <th className="text-left py-3 px-4">Email</th>
                <th className="text-left py-3 px-4">Role</th>
                <th className="text-left py-3 px-4">Account</th>
                <th className="text-left py-3 px-4">Last Login</th>
                <th className="text-right py-3 px-4">Actions</th>
              </tr>
            </thead>
            <tbody>
              {isLoading ? (
                Array.from({ length: 5 }).map((_, i) => (
                  <tr key={i} className="border-b last:border-0 animate-pulse">
                    {[1, 2, 3, 4, 5, 6, 7].map((j) => (
                      <td key={j} className="py-4 px-4"><div className="h-4 bg-muted rounded" /></td>
                    ))}
                  </tr>
                ))
              ) : users.length === 0 ? (
                <tr>
                  <td colSpan={7} className="py-10 text-center text-muted-foreground">
                    No users found
                  </td>
                </tr>
              ) : (
                users.map((u) => (
                  <tr key={u.id} className="border-b last:border-0 hover:bg-muted/30 transition-colors">
                    <td className="py-3 px-4">
                      <span className="font-medium">{u.username}</span>
                      {u.must_change_password && (
                        <span className="ml-2 px-1.5 py-0.5 text-[10px] bg-warning/10 text-warning rounded">PWD reset</span>
                      )}
                    </td>
                    <td className="py-3 px-4 text-muted-foreground">{u.full_name || "—"}</td>
                    <td className="py-3 px-4 text-muted-foreground text-xs">{u.email}</td>
                    <td className="py-3 px-4">
                      <RoleBadge role={u.role} />
                    </td>
                    <td className="py-3 px-4">
                      <button
                        onClick={() => handleToggleActive(u)}
                        className={cn(
                          "inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium cursor-pointer",
                          u.is_active
                            ? "bg-emerald-100 text-emerald-800 dark:bg-emerald-900/30 dark:text-emerald-400"
                            : "bg-red-100 text-red-800 dark:bg-red-900/30 dark:text-red-400"
                        )}
                      >
                        <span className={cn("w-1.5 h-1.5 rounded-full", u.is_active ? "bg-emerald-500" : "bg-red-500")} />
                        {u.is_active ? "Enabled" : "Disabled"}
                      </button>
                    </td>
                    <td className="py-3 px-4 text-xs text-muted-foreground">
                      {u.last_login ? formatDateTime(u.last_login, { seconds: true }) : "Never"}
                    </td>
                    <td className="py-3 px-4 text-right">
                      <div className="flex items-center justify-end gap-2">
                        <button
                          onClick={() => setEditingUser(u)}
                          className="px-2.5 py-1 text-xs border rounded-md hover:bg-muted"
                        >
                          Edit
                        </button>
                        {u.is_active && u.role !== "superadmin" && (
                          <button
                            onClick={() => handleToggleActive(u)}
                            className="px-2.5 py-1 text-xs border rounded-md hover:bg-muted"
                          >
                            Disable
                          </button>
                        )}
                        {!u.is_active && u.role !== "superadmin" && (
                          <button
                            onClick={() => handleToggleActive(u)}
                            className="px-2.5 py-1 text-xs border border-emerald-300 text-emerald-600 rounded-md hover:bg-emerald-50 dark:hover:bg-emerald-950/20"
                          >
                            Enable
                          </button>
                        )}
                        {isSuperadmin && u.id !== me?.id && (
                          <button
                            onClick={() => handleDelete(u)}
                            className="px-2.5 py-1 text-xs border border-red-300 text-red-600 rounded-md hover:bg-red-50 dark:hover:bg-red-950/20"
                          >
                            Delete
                          </button>
                        )}
                      </div>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>

      {/* ── Active Sessions Section (admin+ only) ────────────────── */}
      {hasMinRole("admin") && (
        <div className="bg-card border rounded-lg overflow-hidden">
          <button
            onClick={() => setShowSessions(!showSessions)}
            className="w-full flex items-center justify-between px-4 py-3 text-left text-sm font-medium hover:bg-muted/50 transition-colors"
          >
            <div className="flex items-center gap-2">
              <span>Active Sessions</span>
              {sessionsData?.data && (
                <span className="px-2 py-0.5 text-xs bg-primary/10 text-primary rounded-full">
                  {sessionsData.data.reduce((sum, u) => sum + u.active_session_count, 0)} active
                </span>
              )}
            </div>
            <span className="text-muted-foreground">{showSessions ? "▲" : "▼"}</span>
          </button>
          {showSessions && (
            <div className="border-t">
              {sessionsLoading ? (
                <div className="p-4 text-sm text-muted-foreground">Loading sessions...</div>
              ) : !sessionsData?.data || sessionsData.data.length === 0 ? (
                <div className="p-4 text-sm text-muted-foreground">No session data available.</div>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full text-sm">
                    <thead>
                      <tr className="border-b bg-muted/50 text-muted-foreground">
                        <th className="text-left py-2 px-4">Connection</th>
                        <th className="text-left py-2 px-4">User</th>
                        <th className="text-left py-2 px-4">Role</th>
                        <th className="text-left py-2 px-4">IP Address</th>
                        <th className="text-left py-2 px-4">Logged In</th>
                        <th className="text-left py-2 px-4">Expires</th>
                        <th className="text-right py-2 px-4">Action</th>
                      </tr>
                    </thead>
                    <tbody>
                      {sessionsData.data.map((su) =>
                        su.sessions.length > 0 ? (
                          su.sessions.map((sess, idx) => (
                            <tr
                              key={`${su.user_id}-${sess.jti}`}
                              className="border-b last:border-0 hover:bg-muted/30 transition-colors"
                            >
                              {idx === 0 && (
                                <>
                                  <td className="py-2 px-4" rowSpan={su.sessions.length}>
                                    <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium bg-emerald-100 text-emerald-800 dark:bg-emerald-900/30 dark:text-emerald-400">
                                      <span className="w-1.5 h-1.5 rounded-full bg-emerald-500" />
                                      Active
                                    </span>
                                  </td>
                                  <td className="py-2 px-4" rowSpan={su.sessions.length}>
                                    <div>
                                      <span className="font-medium">{su.username}</span>
                                      {su.full_name && (
                                        <span className="ml-1 text-muted-foreground text-xs">({su.full_name})</span>
                                      )}
                                    </div>
                                    <div className="text-xs text-muted-foreground">
                                      {su.active_session_count} active session{su.active_session_count !== 1 ? "s" : ""}
                                    </div>
                                  </td>
                                  <td className="py-2 px-4" rowSpan={su.sessions.length}>
                                    <RoleBadge role={su.role} />
                                  </td>
                                </>
                              )}
                              <td className="py-2 px-4 text-xs font-mono">{sess.source_ip}</td>
                              <td className="py-2 px-4 text-xs text-muted-foreground">
                                {sess.created_at ? formatDateTime(sess.created_at, { seconds: true }) : "—"}
                              </td>
                              <td className="py-2 px-4 text-xs text-muted-foreground">
                                {sess.expires_at ? formatDateTime(sess.expires_at, { seconds: true }) : "—"}
                              </td>
                              <td className="py-2 px-4 text-right">
                                {sess.is_valid && (
                                  <button
                                    onClick={() => handleRevokeSession(su.user_id, su.username, sess.jti)}
                                    className="px-2 py-1 text-xs border border-red-300 text-red-600 rounded-md hover:bg-red-50 dark:hover:bg-red-950/20"
                                  >
                                    Revoke
                                  </button>
                                )}
                              </td>
                            </tr>
                          ))
                        ) : (
                          <tr key={su.user_id} className="border-b last:border-0">
                            <td className="py-2 px-4">
                              <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-400">
                                <span className="w-1.5 h-1.5 rounded-full bg-slate-400" />
                                No Sessions
                              </span>
                            </td>
                            <td className="py-2 px-4">
                              <span className="font-medium">{su.username}</span>
                              {su.full_name && (
                                <span className="ml-1 text-muted-foreground text-xs">({su.full_name})</span>
                              )}
                            </td>
                            <td className="py-2 px-4"><RoleBadge role={su.role} /></td>
                            <td className="py-2 px-4 text-xs text-muted-foreground">—</td>
                            <td className="py-2 px-4 text-xs text-muted-foreground">
                              {su.last_login ? formatDateTime(su.last_login, { seconds: true }) : "Never"}
                            </td>
                            <td className="py-2 px-4 text-xs text-muted-foreground">—</td>
                            <td className="py-2 px-4 text-xs text-muted-foreground">—</td>
                            <td className="py-2 px-4"></td>
                          </tr>
                        )
                      )}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {/* Create User Modal */}
      {showCreate && (
        <UserFormModal
          mode="create"
          onClose={() => setShowCreate(false)}
          onSuccess={() => {
            setShowCreate(false);
            mutate();
            setToast({ ok: true, msg: "User created successfully." });
          }}
          onToast={setToast}
        />
      )}

      {/* Edit User Modal */}
      {editingUser && (
        <UserFormModal
          mode="edit"
          user={editingUser}
          onClose={() => setEditingUser(null)}
          onSuccess={() => {
            setEditingUser(null);
            mutate();
            setToast({ ok: true, msg: `User ${editingUser.username} updated successfully.` });
          }}
          onToast={setToast}
        />
      )}

      {/* ── Status Toast (Settings/Distribute pattern) ───────── */}
      {toast && (
        <div
          className={cn(
            "fixed bottom-4 right-4 z-50 max-w-sm px-4 py-3 rounded-lg shadow-lg text-sm flex items-center gap-3",
            toast.ok
              ? "bg-green-50 border border-green-200 text-green-800 dark:bg-green-950 dark:border-green-800 dark:text-green-200"
              : "bg-red-50 border border-red-200 text-red-800 dark:bg-red-950 dark:border-red-800 dark:text-red-200"
          )}
        >
          <span>{toast.ok ? "✅" : "❌"}</span>
          <span className="flex-1">{toast.msg}</span>
          <button onClick={() => setToast(null)} className="font-bold hover:opacity-70">
            ×
          </button>
        </div>
      )}
    </div>
  );
}

// ── Role Badge ─────────────────────────────────────────────────

function RoleBadge({ role }: { role: Role }) {
  const colors: Record<Role, string> = {
    superadmin: "bg-purple-100 text-purple-800 dark:bg-purple-900/30 dark:text-purple-400",
    admin: "bg-blue-100 text-blue-800 dark:bg-blue-900/30 dark:text-blue-400",
    operator: "bg-amber-100 text-amber-800 dark:bg-amber-900/30 dark:text-amber-400",
    viewer: "bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-400",
  };
  return (
    <span className={cn("px-2 py-0.5 rounded text-[11px] font-medium capitalize", colors[role])}>
      {role}
    </span>
  );
}

// ── User Form Modal (Create / Edit) ────────────────────────────

function UserFormModal({
  mode,
  user,
  onClose,
  onSuccess,
  onToast,
}: {
  mode: "create" | "edit";
  user?: UserRecord;
  onClose: () => void;
  onSuccess: () => void;
  onToast: (t: { ok: boolean; msg: string }) => void;
}) {
  const [username, setUsername] = useState(user?.username || "");
  const [email, setEmail] = useState(user?.email || "");
  const [fullName, setFullName] = useState(user?.full_name || "");
  const [role, setRole] = useState<Role>(user?.role || "viewer");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    setError("");

    // Match the backend's _validate_password_complexity rules so users see the
    // exact error before the request is sent (faster + clearer than waiting for a
    // 422 round-trip). On edit an empty password means "leave it alone".
    if (mode === "create" || password) {
      const pwError = validatePasswordComplexity(password);
      if (pwError) {
        setError(pwError);
        onToast({ ok: false, msg: pwError });
        return;
      }
    }

    setLoading(true);
    try {
      if (mode === "create") {
        await apiFetch("/api/v1/users", {
          method: "POST",
          body: JSON.stringify({ username, email, full_name: fullName, role, password }),
        });
      } else {
        const body: Record<string, any> = { username, email, full_name: fullName, role };
        if (password) body.password = password;
        await apiFetch(`/api/v1/users/${user!.id}`, {
          method: "PUT",
          body: JSON.stringify(body),
        });
      }
      onSuccess();
    } catch (err: unknown) {
      const msg = getErrorMessage(err, "Operation failed.");
      setError(msg);
      onToast({ ok: false, msg });
    } finally {
      setLoading(false);
    }
  }

  return (
    <>
      <div className="fixed inset-0 z-40 bg-black/30" onClick={onClose} />
      <div className="fixed top-1/2 left-1/2 -translate-x-1/2 -translate-y-1/2 z-50 w-96 bg-card border rounded-lg shadow-xl p-6 space-y-4">
        <h3 className="text-lg font-semibold">
          {mode === "create" ? "Create User" : "Edit User"}
        </h3>

        {error && (
          <p className="text-xs text-destructive bg-destructive/10 px-3 py-2 rounded-md">{error}</p>
        )}

        <form onSubmit={handleSubmit} className="space-y-3">
          <div>
            <label className="text-xs font-medium block mb-0.5">Username</label>
            <input
              type="text"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              required
              className="w-full px-3 py-1.5 text-sm border rounded-md bg-background focus:outline-none focus:ring-1 focus:ring-primary"
            />
          </div>
          <div>
            <label className="text-xs font-medium block mb-0.5">Email</label>
            <input
              type="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              required
              className="w-full px-3 py-1.5 text-sm border rounded-md bg-background focus:outline-none focus:ring-1 focus:ring-primary"
            />
          </div>
          <div>
            <label className="text-xs font-medium block mb-0.5">Full Name</label>
            <input
              type="text"
              value={fullName}
              onChange={(e) => setFullName(e.target.value)}
              className="w-full px-3 py-1.5 text-sm border rounded-md bg-background focus:outline-none focus:ring-1 focus:ring-primary"
            />
          </div>
          <div>
            <label className="text-xs font-medium block mb-0.5">Role</label>
            <select
              value={role}
              onChange={(e) => setRole(e.target.value as Role)}
              disabled={mode === "edit" && user?.role === "superadmin"}
              className="w-full px-3 py-1.5 text-sm border rounded-md bg-background focus:outline-none focus:ring-1 focus:ring-primary disabled:opacity-50"
            >
              {ROLES.map((r) => (
                <option key={r} value={r}>{r}</option>
              ))}
            </select>
          </div>
          <div>
            <label className="text-xs font-medium block mb-0.5">
              {mode === "create" ? "Password" : "Reset Password"}
            </label>
            <input
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required={mode === "create"}
              minLength={8}
              autoComplete="new-password"
              aria-describedby="password-hint"
              className="w-full px-3 py-1.5 text-sm border rounded-md bg-background focus:outline-none focus:ring-1 focus:ring-primary"
            />
            <p id="password-hint" className="text-[11px] text-muted-foreground mt-1">
              {mode === "edit" && "Leave blank to keep the current password. "}
              Min 8 characters with uppercase, lowercase, digit, and special character.
              {mode === "edit" && " The user must change it at next login."}
            </p>
          </div>
          <div className="flex gap-2 justify-end pt-2">
            <button
              type="button"
              onClick={onClose}
              className="px-3 py-1.5 text-xs border rounded-md hover:bg-muted"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={loading}
              className="px-3 py-1.5 text-xs bg-primary text-primary-foreground rounded-md hover:bg-primary/90 disabled:opacity-50"
            >
              {loading ? "Saving..." : mode === "create" ? "Create" : "Save"}
            </button>
          </div>
        </form>
      </div>
    </>
  );
}
