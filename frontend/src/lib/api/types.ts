/** Shapes returned by the Noesis backend (mirrors backend/noesis). */

export type StepStatusName = "PENDING" | "QUEUED" | "RUNNING" | "SUCCESS" | "FAILED" | "SKIPPED" | "AWAITING_INPUT" | "CANCELLED";
export type RunStatus = "queued" | "planning" | "running" | "succeeded" | "needs_review" | "failed" | "cancelled" | "archived";
export type ConversationStatus = "active" | "completed" | "paused" | "failed";

export interface User {
  readonly id: string;
  readonly email: string;
  readonly full_name: string | null;
  readonly is_admin: boolean;
}

export interface TokenPair {
  readonly access_token: string;
  readonly refresh_token: string;
  readonly token_type: string;
  readonly expires_in_s: number;
  readonly user?: User | null;
}

export interface AuthStatus {
  readonly auth_mode: "required" | "disabled";
  readonly registration_open: boolean;
  readonly has_users: boolean;
}

export interface Me {
  readonly sub: string;
  readonly email: string;
  readonly full_name: string | null;
  readonly is_admin: boolean;
  readonly roles: string[];
}

export interface Conversation {
  readonly id: string;
  readonly title: string;
  readonly status: ConversationStatus;
  readonly agent: string;
  readonly preview: string;
  readonly tags: string[];
  readonly updated_at: string;
  readonly created_at: string;
  readonly message_count: number;
  readonly token_count: number;
  readonly cost_usd: number;
  readonly user_id: string | null;
  readonly messages?: Message[];
}

export interface Message {
  readonly id: string;
  readonly conversation_id: string;
  readonly role: "system" | "user" | "assistant" | "tool" | "observation" | "reflection";
  readonly content: string | null;
  readonly name: string | null;
  readonly prompt_tokens: number;
  readonly completion_tokens: number;
  readonly latency_ms: number | null;
  readonly created_at: string;
}

export interface PlanStep {
  readonly id: string;
  readonly index: number;
  readonly description: string;
  readonly assigned_agent: string;
  readonly dependencies: string[];
  readonly tool_hints?: string[];
  readonly status: number | string;
  readonly confidence: number;
}

export interface ExecutionPlan {
  readonly id: string;
  readonly goal: string;
  readonly steps: PlanStep[];
  readonly reasoning: string;
  readonly metadata?: Record<string, unknown>;
}

export interface StepResult {
  readonly step_id: string;
  readonly index: number;
  readonly agent_type: string;
  readonly description: string;
  readonly status: StepStatusName;
  readonly status_code?: number;
  readonly duration_ms: number;
  readonly tokens_in: number;
  readonly tokens_out: number;
  readonly cost_usd?: number;
  readonly result_preview: string | null;
  readonly report_type: string | null;
  readonly report: Record<string, unknown> | null;
  readonly error: string | null;
  readonly mode?: string;
  readonly llm_calls?: number;
  readonly tool_calls?: Record<string, unknown>[];
}

export interface Verdict {
  readonly decision?: "signoff" | "replan" | "reject";
  readonly summary?: string;
  readonly confidence?: number;
  readonly rejection_reason?: string;
  readonly replan_hints?: string[];
  readonly tristate?: { readonly violations?: string[]; readonly acceptance_confidence?: number } | null;
}

export interface Critic {
  readonly quality_scores?: Record<string, number>;
  readonly overall_quality?: number;
  readonly praise?: string[];
  readonly improvements?: string[];
  readonly mode?: string;
}

export interface RunOutcome {
  readonly run_id: string;
  readonly status: RunStatus;
  readonly goal: string;
  readonly plan?: ExecutionPlan;
  readonly steps: StepResult[];
  readonly final_answer: string;
  readonly verdict: Verdict;
  readonly critic?: Critic;
  readonly tokens_in?: number;
  readonly tokens_out?: number;
  readonly cost_usd?: number;
  readonly duration_ms?: number;
  readonly workspace?: string;
  readonly files?: string[];
  readonly llm_model?: string | null;
  /** For a run on a git repository: the patch against HEAD and its summary. */
  readonly diff?: string;
  readonly diff_stat?: DiffStat;
  /** Which agent did what, in order (absent on runs made before orchestration was recorded). */
  readonly orchestration?: OrchestrationStage[];
  readonly judge?: { readonly winner_id?: string | null; readonly summary?: string; readonly mode?: string };
  readonly supervisor?: { readonly summary?: string; readonly healthy?: boolean; readonly findings?: string[]; readonly slowest?: string | null };
}

/** One piece of work done by one agent during a run. */
export interface OrchestrationStage {
  readonly id: string;
  readonly agent: string;
  readonly phase: "context" | "plan" | "work" | "review" | "close";
  readonly title: string;
  /** "stage" = orchestration work, "step" = a step of the plan. */
  readonly kind: "stage" | "step";
  readonly status: "running" | "done" | "skipped" | "failed";
  readonly summary: string;
  readonly duration_ms: number;
  readonly step_id?: string | null;
}

export interface RunSummary {
  readonly run_id: string;
  readonly goal: string;
  readonly conversation_id: string | null;
  readonly user_id: string | null;
  readonly status: RunStatus;
  readonly created_at: string;
  readonly updated_at: string;
  readonly steps_total: number;
  readonly steps_done: number;
  readonly current_step: string | null;
  readonly error: string | null;
  readonly tokens_in?: number;
  readonly tokens_out?: number;
  readonly duration_ms?: number | null;
  readonly decision?: string | null;
}

export interface RunEvent {
  readonly type: string;
  readonly run_id?: string;
  readonly ts?: string;
  readonly plan?: ExecutionPlan;
  readonly step?: StepResult;
  readonly step_id?: string;
  readonly index?: number;
  readonly agent_type?: string;
  readonly description?: string;
  readonly outcome?: RunOutcome;
  readonly status?: RunStatus;
  readonly error?: string;
  readonly goal?: string;
  /** Present on agent_started / agent_finished events. */
  readonly stage?: OrchestrationStage;
}

export interface RunDetail extends RunSummary {
  readonly plan: ExecutionPlan | null;
  readonly outcome: RunOutcome | null;
  readonly events: RunEvent[];
}

export interface WorkspaceFile {
  readonly path: string;
  readonly size: number;
}

export interface AgentInfo {
  readonly name: string;
  readonly agent_type: string;
  readonly description: string;
  readonly required_capabilities: string[];
  readonly report_type: string | null;
}

export interface DocumentInfo {
  readonly id: string;
  readonly user_id: string | null;
  readonly title: string;
  readonly source_uri: string;
  readonly mime_type: string;
  readonly byte_size: number;
  readonly chunk_count: number;
  readonly ingestion_status: "pending" | "processing" | "ready" | "failed";
  readonly metadata: Record<string, unknown>;
  readonly created_at: string;
  readonly chunks?: { id: string; index: number; text: string; start_char: number; end_char: number; embedded: boolean }[];
}

export interface SearchHit {
  readonly chunk_id: string;
  readonly document_id: string | null;
  readonly document_title: string;
  readonly chunk_index: number;
  readonly start_char: number;
  readonly end_char: number;
  readonly text: string;
  readonly score: number;
  readonly bm25_rank: number | null;
  readonly vector_rank: number | null;
}

export interface MemoryItem {
  readonly id: string;
  readonly user_id: string | null;
  readonly memory_type: string;
  readonly content: string;
  readonly summary: string | null;
  readonly importance: number;
  readonly access_count: number;
  readonly is_compressed: boolean;
  readonly metadata: Record<string, unknown>;
  readonly created_at: string;
  readonly last_accessed_at: string | null;
  readonly score?: number;
}

export interface LlmStatus {
  readonly mode: "auto" | "on" | "off";
  readonly provider: string;
  readonly model: string;
  readonly enabled: boolean;
  readonly reason: string;
  readonly available_models: string[];
  readonly checked_at: string;
  readonly embeddings?: { provider: string; model: string; enabled: boolean; reason: string };
}

export interface KernelState {
  readonly state: string;
  readonly uptime_seconds: number | null;
  readonly agents_registered: number;
  readonly [key: string]: unknown;
}

export interface Span {
  readonly trace_id?: string;
  readonly span_id?: string;
  readonly syscall?: string;
  readonly agent_id?: string | null;
  readonly target?: string | null;
  readonly success?: boolean;
  readonly denied?: boolean;
  readonly latency_ms?: number;
  readonly error?: string | null;
  readonly ts: string;
  readonly topic?: string;
}

export interface HealthReport {
  readonly status?: string;
  readonly subsystems?: { name: string; ok: boolean; detail?: string; latency_ms?: number }[];
  readonly [key: string]: unknown;
}

/** A personal API key; `key` (the secret) is present only in the response that creates it. */
export interface ApiKey {
  readonly id: string;
  readonly name: string;
  readonly prefix: string;
  readonly created_at: string;
  readonly last_used_at: string | null;
  /** What the key may do; ["api"] is full access. */
  readonly scopes: readonly string[];
  readonly expires_at: string | null;
  readonly key?: string;
}

export interface ScopeInfo {
  readonly name: string;
  readonly description: string;
}

/** One line of the permanent, hash-chained audit log. */
export interface AuditEntry {
  readonly seq: number;
  readonly ts: string;
  readonly user_id: string | null;
  /** "session", "api_key:<prefix>" or "system". */
  readonly actor: string;
  readonly kind: string;
  readonly agent_id: string | null;
  readonly action: string;
  readonly target: string | null;
  readonly outcome: "ok" | "denied" | "error";
  readonly latency_ms: number | null;
  readonly detail: string | null;
  readonly trace_id: string | null;
  readonly prev_hash: string;
  readonly hash: string;
}

export interface AuditSummary {
  readonly total: number;
  readonly ok: number;
  readonly denied: number;
  readonly error: number;
}

export interface AuditVerification {
  readonly ok: boolean;
  readonly entries_checked: number;
  readonly first_seq: number | null;
  readonly last_seq: number | null;
  readonly head_hash: string | null;
  readonly broken_at: number | null;
  readonly reason: string | null;
  readonly verified_at: string;
}

/** An agent action waiting for a person's decision (approval gates). */
export interface ApprovalRequest {
  readonly id: string;
  readonly user_id: string;
  /** "session" or "api_key:<prefix>": how the run that asks was started. */
  readonly actor: string;
  readonly run_id: string | null;
  readonly agent_id: string;
  readonly agent_type: string;
  readonly syscall: string;
  readonly target: string;
  readonly operation: string | null;
  readonly summary: string;
  /** What the agent wants to do, as JSON text (may be cut short). */
  readonly arguments: string;
  readonly status: "pending" | "approved" | "denied" | "expired";
  readonly created_at: string;
  readonly expires_in_s: number;
}

export interface DiffStat {
  readonly files_changed?: number;
  readonly insertions?: number;
  readonly deletions?: number;
  readonly files?: readonly { readonly path: string; readonly added: number; readonly removed: number }[];
}

/** The git repository attached to a conversation's workspace, if any. */
export interface RepositoryInfo extends DiffStat {
  readonly attached: boolean;
  readonly url?: string;
  readonly branch?: string;
  readonly head?: string;
}

/** An account as administrators see it (never includes the password). */
export interface AdminUser {
  readonly id: string;
  readonly email: string;
  readonly full_name: string | null;
  readonly is_admin: boolean;
  readonly is_active: boolean;
  readonly created_at: string | null;
}
