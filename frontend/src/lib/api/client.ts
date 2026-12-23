/** Typed client for every backend route the dashboard uses. */
import { apiUrl, getAccessToken, HttpError, requestEnvelope, requestJson } from "@/lib/api/http";
import type {
  AdminUser,
  AgentInfo,
  ApiKey,
  ApprovalRequest,
  AuditEntry,
  AuditSummary,
  AuditVerification,
  AuthStatus,
  Conversation,
  DocumentInfo,
  ExecutionPlan,
  HealthReport,
  LlmStatus,
  Me,
  MemoryItem,
  Message,
  RepositoryInfo,
  RunDetail,
  RunOutcome,
  RunSummary,
  ScopeInfo,
  SearchHit,
  Span,
  TokenPair,
  WorkspaceFile,
} from "@/lib/api/types";

const json = (body: unknown): RequestInit => ({ method: "POST", body: JSON.stringify(body) });

export const api = {
  // -- auth -----------------------------------------------------------------
  authStatus: () => requestJson<AuthStatus>("/v1/auth/status", { noAuth: true, silent: true }),
  login: (email: string, password: string) => requestJson<TokenPair>("/v1/auth/login", { ...json({ email, password }), noAuth: true, silent: true }),
  register: (email: string, password: string, full_name?: string) =>
    requestJson<TokenPair>("/v1/auth/register", { ...json({ email, password, full_name: full_name?.trim() ? full_name : null }), noAuth: true, silent: true }),
  me: () => requestJson<Me>("/v1/auth/me", { silent: true }),

  // -- API keys (for the OpenAI-compatible endpoint and the MCP server) ------
  listApiKeys: async (): Promise<{ keys: ApiKey[]; scopes: ScopeInfo[] }> => {
    const env = await requestEnvelope<ApiKey[]>("/v1/auth/api-keys");
    return { keys: env.data ?? [], scopes: (env.meta?.scopes as ScopeInfo[] | undefined) ?? [] };
  },
  /** `scopes` null = full access; `expiresInDays` null = never expires. */
  createApiKey: (name: string, scopes: string[] | null = null, expiresInDays: number | null = null) =>
    requestJson<ApiKey>("/v1/auth/api-keys", json({ name, scopes, expires_in_days: expiresInDays })),
  revokeApiKey: (id: string) => requestJson<{ revoked: boolean }>(`/v1/auth/api-keys/${id}`, { method: "DELETE" }),

  // -- administration ----------------------------------------------------------
  listUsers: async (): Promise<{ users: AdminUser[]; you: string | null }> => {
    const env = await requestEnvelope<AdminUser[]>("/v1/admin/users", { silent: true });
    return { users: env.data ?? [], you: (env.meta?.you as string | undefined) ?? null };
  },
  createUser: (body: { email: string; password: string; full_name: string | null; is_admin: boolean }) =>
    requestJson<AdminUser>("/v1/admin/users", { ...json(body), silent: true }),
  updateUser: (id: string, change: { is_active?: boolean; is_admin?: boolean; full_name?: string | null; password?: string }) =>
    requestJson<AdminUser>(`/v1/admin/users/${id}`, { ...json(change), method: "PATCH", silent: true }),
  downloadBackup: async (): Promise<{ blob: Blob; filename: string }> => {
    const token = getAccessToken();
    const res = await fetch(apiUrl("/v1/admin/backup"), { headers: token ? { Authorization: `Bearer ${token}` } : {} });
    if (!res.ok) {
      const body = (await res.json().catch(() => null)) as { error?: string } | null;
      throw new HttpError(res.status, null, body?.error ?? `Could not create a backup (HTTP ${res.status})`);
    }
    const named = /filename="([^"]+)"/.exec(res.headers.get("content-disposition") ?? "");
    return { blob: await res.blob(), filename: named?.[1] ?? "noesis-backup.db" };
  },

  // -- repository work ---------------------------------------------------------
  getRepository: async (conversationId: string): Promise<{ info: RepositoryInfo; allowedHosts: string[]; localRoots: string[] }> => {
    const env = await requestEnvelope<RepositoryInfo>(`/v1/conversations/${conversationId}/repository`, { silent: true });
    return {
      info: env.data ?? { attached: false },
      allowedHosts: (env.meta?.allowed_hosts as string[] | undefined) ?? [],
      localRoots: (env.meta?.local_roots as string[] | undefined) ?? [],
    };
  },
  /** Work on a project without the internet: send it as a zip. */
  uploadRepository: (conversationId: string, file: File, replace = false) => {
    const fd = new FormData();
    fd.append("file", file);
    return requestJson<RepositoryInfo>(`/v1/conversations/${conversationId}/repository/upload${replace ? "?replace=true" : ""}`, { method: "POST", body: fd, silent: true });
  },
  attachRepository: (conversationId: string, url: string, ref: string | null, replace = false) =>
    requestJson<RepositoryInfo>(`/v1/conversations/${conversationId}/repository`, { ...json({ url, ref, replace }), silent: true }),
  detachRepository: (conversationId: string) => requestJson<RepositoryInfo>(`/v1/conversations/${conversationId}/repository`, { method: "DELETE" }),
  /** The changes as a patch (needs the bearer token, so it cannot be a plain link). */
  repositoryPatch: async (conversationId: string): Promise<Blob> => {
    const token = getAccessToken();
    const res = await fetch(apiUrl(`/v1/conversations/${conversationId}/repository/diff`), { headers: token ? { Authorization: `Bearer ${token}` } : {} });
    if (!res.ok) throw new HttpError(res.status, null, `Could not get the patch (HTTP ${res.status})`);
    return res.blob();
  },

  // -- approval gates ---------------------------------------------------------
  listApprovals: async (): Promise<{ enabled: boolean; rules: string[]; pending: ApprovalRequest[] }> => {
    const env = await requestEnvelope<ApprovalRequest[]>("/v1/approvals", { silent: true });
    const meta = env.meta as { enabled?: boolean; rules?: string[] } | undefined;
    return { enabled: Boolean(meta?.enabled), rules: meta?.rules ?? [], pending: env.data ?? [] };
  },
  decideApproval: (id: string, approve: boolean) => requestJson<ApprovalRequest>(`/v1/approvals/${id}`, json({ approve })),

  // -- audit log --------------------------------------------------------------
  listAudit: async (opts: { everyone?: boolean; outcome?: string | undefined; beforeSeq?: number; limit?: number } = {}) => {
    const q = new URLSearchParams({ limit: String(opts.limit ?? 100) });
    if (opts.everyone) q.set("all", "true");
    if (opts.outcome) q.set("outcome", opts.outcome);
    if (opts.beforeSeq) q.set("before_seq", String(opts.beforeSeq));
    const env = await requestEnvelope<AuditEntry[]>(`/v1/audit?${q.toString()}`);
    const meta = env.meta as { summary?: AuditSummary; next_before_seq?: number | null } | undefined;
    return { entries: env.data ?? [], summary: meta?.summary ?? { total: 0, ok: 0, denied: 0, error: 0 }, nextBeforeSeq: meta?.next_before_seq ?? null };
  },
  verifyAudit: () => requestJson<AuditVerification>("/v1/audit/verify"),
  /** The log as JSON Lines (a file download needs the bearer token, so it cannot be a plain link). */
  exportAudit: async (everyone = false): Promise<Blob> => {
    const token = getAccessToken();
    const res = await fetch(apiUrl(`/v1/audit/export${everyone ? "?all=true" : ""}`), { headers: token ? { Authorization: `Bearer ${token}` } : {} });
    if (!res.ok) throw new HttpError(res.status, null, `Export failed (HTTP ${res.status})`);
    return res.blob();
  },

  // -- conversations / chat -------------------------------------------------
  listConversations: (search?: string) =>
    requestJson<Conversation[]>(`/v1/conversations?limit=100${search ? `&search=${encodeURIComponent(search)}` : ""}`),
  createConversation: (title: string) => requestJson<Conversation>("/v1/conversations", json({ title })),
  getConversation: (id: string) => requestJson<Conversation>(`/v1/conversations/${id}?limit_messages=200`),
  renameConversation: (id: string, title: string) => requestJson<Conversation>(`/v1/conversations/${id}`, { method: "PATCH", body: JSON.stringify({ title }) }),
  deleteConversation: (id: string) => requestJson<{ deleted: boolean }>(`/v1/conversations/${id}`, { method: "DELETE" }),
  chat: (id: string, content: string) => requestJson<{ message: Message; run: RunSummary }>(`/v1/conversations/${id}/chat`, json({ content })),

  // -- runs -----------------------------------------------------------------
  startRun: (goal: string, conversation_id?: string) => requestJson<RunSummary>("/v1/runs", json({ goal, conversation_id: conversation_id ?? null })),
  listRuns: (conversationId?: string) => requestJson<RunSummary[]>(`/v1/runs?limit=100${conversationId ? `&conversation_id=${conversationId}` : ""}`),
  getRun: (id: string) => requestJson<RunDetail>(`/v1/runs/${id}`),
  cancelRun: (id: string) => requestJson<{ cancelled: boolean }>(`/v1/runs/${id}/cancel`, { method: "POST" }),
  runFiles: (id: string) => requestJson<WorkspaceFile[]>(`/v1/runs/${id}/files`),
  runFile: (id: string, path: string) => requestJson<{ path: string; content: string }>(`/v1/runs/${id}/files/content?path=${encodeURIComponent(path)}`),
  plan: (goal: string) => requestJson<{ plan: ExecutionPlan }>("/v1/runs/plan", json({ goal })),
  execute: (plan: ExecutionPlan) => requestJson<RunOutcome>("/v1/runs/execute", json({ plan })),

  // -- agents ---------------------------------------------------------------
  listAgents: () => requestJson<AgentInfo[]>("/v1/agents"),
  invokeAgent: (agent: string, state: Record<string, unknown>) =>
    requestEnvelope<Record<string, unknown>>("/v1/agents/invoke", json({ agent, state })),

  // -- documents ------------------------------------------------------------
  listDocuments: () => requestJson<DocumentInfo[]>("/v1/documents?limit=200"),
  getDocument: (id: string) => requestJson<DocumentInfo>(`/v1/documents/${id}`),
  deleteDocument: (id: string) => requestJson<{ deleted: boolean }>(`/v1/documents/${id}`, { method: "DELETE" }),
  createDocument: (title: string, content: string) => requestJson<DocumentInfo>("/v1/documents", json({ title, content })),
  uploadDocument: (file: File) => {
    const fd = new FormData();
    fd.append("file", file);
    return requestJson<DocumentInfo>("/v1/documents/upload", { method: "POST", body: fd });
  },
  searchDocuments: (query: string, k = 8) => requestEnvelope<SearchHit[]>("/v1/documents/search", json({ query, k })),

  // -- memory ---------------------------------------------------------------
  listMemory: (memoryType?: string) => requestJson<MemoryItem[]>(`/v1/memory?limit=500${memoryType ? `&memory_type=${memoryType}` : ""}`),
  addMemory: (content: string, memory_type: string, importance: number) => requestJson<MemoryItem>("/v1/memory", json({ content, memory_type, importance })),
  deleteMemory: (id: string) => requestJson<{ deleted: boolean }>(`/v1/memory/${id}`, { method: "DELETE" }),
  queryMemory: (content: string, top_k = 10) => requestJson<MemoryItem[]>("/v1/memory/query", json({ content, top_k })),
  compressMemory: (older_than_days: number) => requestJson<{ compressed_count: number }>("/v1/memory/compress", json({ older_than_days })),

  // -- system ---------------------------------------------------------------
  llmStatus: () => requestJson<LlmStatus>("/v1/llm/status"),
  llmProbe: () => requestJson<LlmStatus>("/v1/llm/probe", { method: "POST" }),
  health: () => requestEnvelope<HealthReport>("/v1/health/readyz", { silent: true, noAuth: true }),
  kernelState: () => requestJson<Record<string, unknown>>("/v1/kernel/state"),
  kernelStats: () => requestJson<Record<string, Record<string, unknown>>>("/v1/kernel/stats"),
  kernelTraces: (limit = 200) => requestJson<{ spans: Span[]; returned: number }>(`/v1/kernel/traces?limit=${limit}`),
  metricsJson: () => requestJson<Record<string, unknown>>("/v1/metrics_json"),
  observability: (windowS = 3600) => requestJson<Record<string, unknown>>(`/v1/observability/summary?window_s=${windowS}`, { silent: true }),
};

export type Api = typeof api;
