export interface FilterCondition {
  dimension: string
  op: 'eq' | 'in' | 'neq' | 'not_in'
  value: string | string[]
}

export interface PeriodWindow {
  start: string
  end_exclusive: string
  date_policy?: string
}

export interface QuerySpec {
  id?: string
  snapshot_id: string
  metrics: string[]
  metric_versions?: Record<string, string>
  period: PeriodWindow
  comparison?: {
    kind: 'none' | 'previous_year_same_period' | 'previous_period' | 'target'
    alignment?: 'complete_common_period' | 'exact_calendar_shift' | 'target_common_grain'
  }
  group_by: string[]
  filters: FilterCondition[]
  currency_policy: {
    mode: 'single_currency' | 'fx_convert'
    currency_code?: string | null
  }
  sort?: { field: string; direction: 'asc' | 'desc' }
  limit?: number
  inventory_aggregation?: 'period_end' | 'period_average'
  include_other_bucket?: boolean
  top_n?: number
}

export interface AnalysisResult {
  result_id: string
  status: 'ok' | 'blocked' | 'missing_inputs' | 'partial' | 'failed'
  snapshot_id: string
  dataset_mode: string
  query_hash: string
  metric_versions: Record<string, string>
  compiled_sql?: string
  columns: string[]
  column_units: Record<string, string>
  row_count: number
  rows_preview: Record<string, unknown>[]
  totals: Record<string, string | null>
  exploratory: boolean
  cache_hit: boolean
  coverage_warnings: string[]
  missing_inputs: string[]
  blocked_reason?: string
  suggested_alternatives: string[]
  validation: {
    numeric: string
    reference_exists: string
    semantic_support: string
    data_integrity: string
    blocking_failures: string[]
    items: { check_name: string; category: string; status: string; message: string }[]
  }
  duration_ms: number
}

export interface ChartSpec {
  chart_id: string
  revision: number
  type: 'line' | 'bar' | 'stacked_bar' | 'waterfall' | 'scatter' | 'heatmap' | 'table'
  query: QuerySpec
  result_id?: string | null
  context_revision: number
  encoding: {
    x?: string
    y?: string
    y_secondary?: string
    series?: string
  }
  style: {
    title: string
    subtitle?: string
    number_format: 'currency_0dp' | 'currency_2dp' | 'percent_1dp' | 'integer' | 'decimal_2dp'
    legend: boolean
    colors: string[]
    show_data_labels: boolean
    hidden_series: string[]
  }
  status: string
}

export interface Claim {
  claim_id: string
  claim_type: 'observed_change' | 'descriptive_contribution' | 'candidate_explanation' | 'scenario_assumption'
  text: string
  numeric_value?: string | null
  unit?: string | null
  evidence_refs: {
    evidence_id: string
    snapshot_id: string
    result_id: string
    row_key: Record<string, unknown>
    column: string
    value?: string | null
    calculation_rule?: string
  }[]
  support_status: string
  stale?: boolean
}

async function reqJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    headers: { 'Content-Type': 'application/json', ...(init?.headers || {}) },
    ...init,
  })
  const data = await res.json()
  if (!res.ok) {
    const msg = data?.error || data?.detail?.error || data?.detail || `HTTP ${res.status}`
    throw new Error(typeof msg === 'string' ? msg : JSON.stringify(msg))
  }
  return data as T
}

export const api = {
  getSnapshots: () => reqJson<{ snapshots: any[] }>('/snapshots'),
  getCatalog: (snapshotId?: string) =>
    reqJson<any>(`/catalog${snapshotId ? `?snapshot_id=${encodeURIComponent(snapshotId)}` : ''}`),
  getMetrics: (snapshotId?: string) =>
    reqJson<any>(`/metrics${snapshotId ? `?snapshot_id=${encodeURIComponent(snapshotId)}` : ''}`),
  runQuery: (query: QuerySpec) =>
    reqJson<AnalysisResult>('/queries', { method: 'POST', body: JSON.stringify(query) }),
  runDiagnostic: (payload: Record<string, unknown>) =>
    reqJson<any>('/diagnostics', { method: 'POST', body: JSON.stringify(payload) }),
  runScenario: (payload: Record<string, unknown>) =>
    reqJson<any>('/scenarios', { method: 'POST', body: JSON.stringify(payload) }),
  proposeChartEdit: (chart: ChartSpec, patch: Record<string, unknown>) =>
    reqJson<{
      chart: ChartSpec
      edit_kind: 'style_only' | 'analytical'
      re_queried: boolean
      explanations_invalidated: boolean
      result?: AnalysisResult | null
    }>('/charts/propose', { method: 'POST', body: JSON.stringify({ chart, patch }) }),
  runAgent: (payload: {
    question: string
    thread_id?: string
    branch_id?: string
    context?: Record<string, unknown>
    context_mode?: 'inherit_thread' | 'reset_from_dashboard'
    async_mode?: boolean
  }) => reqJson<any>('/runs', { method: 'POST', body: JSON.stringify(payload) }),
  getDashboard: (dashboardId: string, snapshotId?: string) =>
    reqJson<any>(`/dashboards/${encodeURIComponent(dashboardId)}${snapshotId ? `?snapshot_id=${encodeURIComponent(snapshotId)}` : ''}`),
  patchDashboard: (dashboardId: string, expectedRevision: number, state: Record<string, unknown>) =>
    reqJson<any>(`/dashboards/${encodeURIComponent(dashboardId)}`, {
      method: 'PATCH',
      body: JSON.stringify({ expected_revision: expectedRevision, state }),
    }),
  getRun: (runId: string) => reqJson<any>(`/runs/${encodeURIComponent(runId)}`),
  cancelRun: (runId: string) => reqJson<any>(`/runs/${encodeURIComponent(runId)}/cancel`, { method: 'POST' }),
  listBranches: (threadId: string) => reqJson<{ branches: any[] }>(`/threads/${encodeURIComponent(threadId)}/branches`),
  createBranch: (threadId: string, sourceBranchId: string) =>
    reqJson<any>(`/threads/${encodeURIComponent(threadId)}/branches`, {
      method: 'POST',
      body: JSON.stringify({ source_branch_id: sourceBranchId }),
    }),
  exportBundle: (payload: Record<string, unknown>) =>
    reqJson<any>('/exports', { method: 'POST', body: JSON.stringify(payload) }),
  getArtifact: (artifactId: string, limit = 200) =>
    reqJson<any>(`/artifacts/${encodeURIComponent(artifactId)}?limit=${limit}`),
}

export function fmtMoney(val: unknown, dp = 0): string {
  if (val === null || val === undefined || val === '' || val === 'null') return '—'
  const num = Number(val)
  if (Number.isNaN(num)) return String(val)
  return '$' + num.toLocaleString('en-US', { minimumFractionDigits: dp, maximumFractionDigits: dp })
}

export function fmtPct(val: unknown, signed = false): string {
  if (val === null || val === undefined || val === '' || val === 'null') return '—'
  const num = Number(val)
  if (Number.isNaN(num)) return String(val)
  const pct = (num * 100).toFixed(1)
  return `${signed && num > 0 ? '+' : ''}${pct}%`
}

export function fmtInt(val: unknown): string {
  if (val === null || val === undefined || val === '' || val === 'null') return '—'
  const num = Number(val)
  if (Number.isNaN(num)) return String(val)
  return Math.round(num).toLocaleString('en-US')
}
