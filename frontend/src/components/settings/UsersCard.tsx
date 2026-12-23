"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { DatabaseBackup, ShieldCheck, UserPlus, Users } from "lucide-react";
import { type FormEvent, useState } from "react";
import { toast } from "sonner";

import { Card, ErrorBox, Spinner, TextInput } from "@/components/common";
import { api } from "@/lib/api/client";
import { errorMessage } from "@/lib/api/http";
import type { AdminUser } from "@/lib/api/types";

/** Accounts and backup, for administrators.  This is how people get an account when registration is closed. */
export function UsersCard(): JSX.Element {
  const qc = useQueryClient();
  const users = useQuery({ queryKey: ["admin-users"], queryFn: api.listUsers });
  const [email, setEmail] = useState("");
  const [name, setName] = useState("");
  const [password, setPassword] = useState("");
  const [admin, setAdmin] = useState(false);
  const refresh = (): void => void qc.invalidateQueries({ queryKey: ["admin-users"] });

  const create = useMutation({
    mutationFn: () => api.createUser({ email: email.trim(), password, full_name: name.trim() || null, is_admin: admin }),
    onSuccess: (user) => {
      toast.success("Account created", { description: `${user.email} can sign in now. Give them the password you set.` });
      setEmail("");
      setName("");
      setPassword("");
      setAdmin(false);
      refresh();
    },
    onError: (err) => toast.error("Could not create the account", { description: errorMessage(err) }),
  });
  const update = useMutation({
    mutationFn: ({ id, change }: { id: string; change: Partial<Pick<AdminUser, "is_active" | "is_admin">> }) => api.updateUser(id, change),
    onSuccess: (user) => {
      toast.success(`${user.email} updated`);
      refresh();
    },
    onError: (err) => toast.error("Could not update the account", { description: errorMessage(err) }),
  });
  const backup = useMutation({
    mutationFn: api.downloadBackup,
    onSuccess: ({ blob, filename }) => {
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      a.click();
      URL.revokeObjectURL(url);
      toast.success("Backup downloaded", { description: "Keep it somewhere safe: it contains every account, conversation and the audit log." });
    },
    onError: (err) => toast.error("Could not create a backup", { description: errorMessage(err) }),
  });

  const canCreate = /^[^@\s]+@[^@\s]+$/.test(email.trim()) && password.length >= 10 && !create.isPending;
  const you = users.data?.you;
  const onSubmit = (e: FormEvent): void => {
    e.preventDefault();
    if (canCreate) create.mutate();
  };

  return (
    <Card
      title={<span className="inline-flex items-center gap-2"><Users className="h-4 w-4" aria-hidden /> People</span>}
      actions={
        <button type="button" className="btn-ghost border border-ink-200 !py-1.5 text-xs dark:border-ink-800" onClick={() => backup.mutate()} disabled={backup.isPending}>
          <DatabaseBackup className="h-3.5 w-3.5" aria-hidden /> {backup.isPending ? "Preparing…" : "Download backup"}
        </button>
      }
    >
      {users.isLoading ? <Spinner /> : users.isError ? <ErrorBox error={users.error} /> : (
        <ul className="divide-y divide-ink-100 dark:divide-ink-900" aria-label="Accounts">
          {(users.data?.users ?? []).map((u) => {
            const self = u.id === you;
            return (
              <li key={u.id} className="flex flex-wrap items-center gap-x-3 gap-y-2 py-2.5">
                <div className="min-w-0 flex-1">
                  <p className="truncate text-sm font-medium">
                    {u.email} {self ? <span className="text-xs font-normal text-ink-500 dark:text-ink-400">(you)</span> : null}
                  </p>
                  <p className="text-xs text-ink-500 dark:text-ink-400">
                    {u.full_name ? `${u.full_name} · ` : ""}
                    {u.is_admin ? "Administrator" : "Member"}
                    {u.is_active ? "" : " · Disabled"}
                  </p>
                </div>
                {self ? null : (
                  <div className="flex shrink-0 gap-2">
                    <button type="button" className="btn-ghost border border-ink-200 !py-1 text-xs dark:border-ink-800" disabled={update.isPending} onClick={() => update.mutate({ id: u.id, change: { is_admin: !u.is_admin } })}>
                      <ShieldCheck className="h-3.5 w-3.5" aria-hidden /> {u.is_admin ? "Remove admin" : "Make admin"}
                    </button>
                    <button
                      type="button"
                      className="btn-ghost border border-ink-200 !py-1 text-xs dark:border-ink-800"
                      disabled={update.isPending}
                      onClick={() => {
                        if (u.is_active && !window.confirm(`Disable ${u.email}? Their sessions and API keys stop working at once.`)) return;
                        update.mutate({ id: u.id, change: { is_active: !u.is_active } });
                      }}
                    >
                      {u.is_active ? "Disable" : "Enable"}
                    </button>
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      )}

      <form className="mt-4 space-y-2 border-t border-ink-200 pt-4 dark:border-ink-800" onSubmit={onSubmit} aria-label="Create an account">
        <p className="text-xs font-semibold text-ink-600 dark:text-ink-300">Add a person</p>
        <div className="grid gap-2 sm:grid-cols-2">
          <TextInput aria-label="Email" type="email" placeholder="Email" autoComplete="off" value={email} onChange={(e) => setEmail(e.target.value)} />
          <TextInput aria-label="Name (optional)" placeholder="Name (optional)" maxLength={255} value={name} onChange={(e) => setName(e.target.value)} />
        </div>
        <TextInput aria-label="Initial password" type="password" placeholder="Initial password (10+ characters, mixed)" autoComplete="new-password" value={password} onChange={(e) => setPassword(e.target.value)} />
        <div className="flex flex-wrap items-center justify-between gap-3">
          <label className="inline-flex items-center gap-2 text-sm">
            <input type="checkbox" checked={admin} onChange={(e) => setAdmin(e.target.checked)} /> Administrator
          </label>
          <button type="submit" className="btn-primary" disabled={!canCreate}>
            <UserPlus className="h-4 w-4" aria-hidden /> {create.isPending ? "Creating…" : "Create account"}
          </button>
        </div>
      </form>
    </Card>
  );
}
