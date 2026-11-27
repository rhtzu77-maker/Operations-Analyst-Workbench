import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import {
  api,
  fmtInt,
  fmtMoney,
  fmtPct,
  type AnalysisResult,
  type ChartSpec,
  type Claim,
  type FilterCondition,
} from './lib/api'
import { EChartCard } from './components/EChartCard'
import { EvidenceDrawer } from './components/EvidenceDrawer'
import { AssistantPanel } from './components/AssistantPanel'

type TabId = 'overview' | 'target' | 'product' | 'inventory' | 'customer' | 'scenario' | 'catalog'

const TABS: { id: TabId; label: string }[] = [
  { id: 'overview', label: '经营总览' },
  { id: 'target', label: '目标差异' },
  { id: 'product', label: '商品与门店' },
  { id: 'inventory', label: '库存经营' },
  { id: 'customer', label: '在线客户' },
  { id: 'scenario', label: '情景测算' },
  { id: 'catalog', label: '指标与数据' },
]

export default function App() {
  const [tab, setTab] = useState<TabId>('overview')
  const [snapshotId, setSnapshotId] = useState<string>('contoso_annotated_demo_v1')
  const [periodKey, setPeriodKey] = useState<string>('latest_quarter')
  const [customPeriod, setCustomPeriod] = useState<{ start: string; end_exclusive: string } | null>(null)
  const [comparisonKind, setComparisonKind] = useState<'previous_year_same_period' | 'previous_period'>('previous_year_same_period')
  const [filters, setFilters] = useState<FilterCondition[]>([])
  const [drillDim, setDrillDim] = useState<string>('product.category')
  const [primaryMetric, setPrimaryMetric] = useState<string>('gross_profit')
  const [contextRevision, setContextRevision] = useState<number>(1)
  const latestRevRef = useRef<number>(1)

  const [assistantOpen, setAssistantOpen] = useState(true)
  const [evidenceOpen, setEvidenceOpen] = useState(false)
  const [evidenceResult, setEvidenceResult] = useState<AnalysisResult | null>(null)
  const [evidenceChart, setEvidenceChart] = useState<ChartSpec | null>(null)
  const [toastMsg, setToastMsg] = useState<string | null>(null)

  // Chart specs & paired undo history (persisted via /dashboards with optimistic locking)
  const [dashboardRevision, setDashboardRevision] = useState<number>(1)
  const dashboardRevRef = useRef<number>(1)
  const [trendSpec, setTrendSpec] = useState<ChartSpec | null>(null)
  const [trendResultOverride, setTrendResultOverride] = useState<AnalysisResult | null>(null)
  const [trendHistory, setTrendHistory] = useState<{ spec: ChartSpec; result: AnalysisResult | null }[]>([])
  const [contribSpec, setContribSpec] = useState<ChartSpec | null>(null)
  const [contribResultOverride, setContribResultOverride] = useState<AnalysisResult | null>(null)
  const [contribHistory, setContribHistory] = useState<{ spec: ChartSpec; result: AnalysisResult | null }[]>([])
  const [pinnedCharts, setPinnedCharts] = useState<{ spec: ChartSpec; result: AnalysisResult }[]>([])
  const hydratedCustomTrendRef = useRef<boolean>(false)
  const hydratedCustomContribRef = useRef<boolean>(false)

  // Chart editor modal
  const [editingTarget, setEditingTarget] = useState<{ slot: 'trend' | 'contrib'; spec: ChartSpec } | null>(null)
  const [editTitle, setEditTitle] = useState('')
  const [editType, setEditType] = useState<ChartSpec['type']>('line')
  const [editMetric, setEditMetric] = useState('recognized_revenue')
  const [editColor, setEditColor] = useState('#087e8b')

  // Diagnostic Agent state (tracks multi-turn context sync vs manual dashboard changes)
  const [threadId] = useState<string>(() => `thr_${Math.random().toString(36).slice(2, 10)}`)
  const [branchId, setBranchId] = useState<string>('main')
  const [branches, setBranches] = useState<any[]>([])
  const [agentRunning, setAgentRunning] = useState(false)
  const [activeRunId, setActiveRunId] = useState<string | null>(null)
  const [activeRun, setActiveRun] = useState<any>(null)
  const [runSteps, setRunSteps] = useState<{ step: string; status: string; message: string }[]>([])
  const [claimsStale, setClaimsStale] = useState(false)
  const [hasSentAgentTurn, setHasSentAgentTurn] = useState(false)
  const [dashboardDirtySinceLastRun, setDashboardDirtySinceLastRun] = useState(true)

  // Export modal state
  const [exportModal, setExportModal] = useState<any>(null)
  const [exporting, setExporting] = useState(false)

  // Scenario sliders state
  const [costPct, setCostPct] = useState<number>(0)
  const [pricePct, setPricePct] = useState<number>(0)
  const [volMode, setVolMode] = useState<'constant_volume' | 'explicit_volume_change' | 'constant_elasticity'>('constant_volume')
  const [volPct, setVolPct] = useState<number>(0)
  const [elasticity, setElasticity] = useState<string>('-1.2')
  const [fixedCost, setFixedCost] = useState<string>('')
  const [scenarioResult, setScenarioResult] = useState<any>(null)

  const notify = (msg: string) => {
    setToastMsg(msg)
    window.setTimeout(() => setToastMsg((prev) => (prev === msg ? null : prev)), 4200)
  }

  const bumpRevision = () => {
    hydratedCustomTrendRef.current = false
    hydratedCustomContribRef.current = false
    setContextRevision((r) => {
      const next = r + 1
      latestRevRef.current = next
      return next
    })
    setClaimsStale(true)
    setDashboardDirtySinceLastRun(true)
  }

  // Hydrate persisted dashboard revision AND saved custom charts on mount / snapshot switch
  useEffect(() => {
    let cancelled = false
    hydratedCustomTrendRef.current = false
    hydratedCustomContribRef.current = false
    setPinnedCharts([])
    api
      .getDashboard('default_workbench', snapshotId)
      .then(async (d) => {
        if (cancelled || !d) return
        if (typeof d.revision === 'number') {
          setDashboardRevision(d.revision)
          dashboardRevRef.current = d.revision
        }
        const cards: any[] = Array.isArray(d.cards) ? d.cards : []
        const hydrateCardResult = async (ch: ChartSpec): Promise<AnalysisResult | null> => {
          if (ch.result_id) {
            const art = await api.getArtifact(ch.result_id).catch(() => null)
            if (art?.result) return art.result as AnalysisResult
          }
          return api.runQuery(ch.query).catch(() => null)
        }
        const pins: { spec: ChartSpec; result: AnalysisResult }[] = []
        for (const card of cards) {
          const ch: ChartSpec | undefined = card?.chart
          if (!ch || ch.query?.snapshot_id !== snapshotId) continue
          if (card.card_id === 'card_trend' && (ch.revision > 1 || ch.style?.title !== '收入与毛利月度趋势')) {
            const res = await hydrateCardResult(ch)
            if (!cancelled) {
              hydratedCustomTrendRef.current = true
              setTrendSpec(res ? { ...ch, result_id: res.result_id } : ch)
              setTrendResultOverride(res)
            }
          } else if (card.card_id === 'card_contrib' && ch.revision > 1) {
            const res = await hydrateCardResult(ch)
            if (!cancelled) {
              hydratedCustomContribRef.current = true
              setContribSpec(res ? { ...ch, result_id: res.result_id } : ch)
              setContribResultOverride(res)
            }
          } else if (String(card.card_id || '').startsWith('card_pin_')) {
            const res = await hydrateCardResult(ch)
            if (res) pins.push({ spec: { ...ch, result_id: res.result_id }, result: res })
          }
        }
        if (!cancelled && pins.length) setPinnedCharts(pins)
      })
      .catch(() => {})
    return () => {
      cancelled = true
    }
  }, [snapshotId])

  const persistDashboardCards = async (
    nextTrend: ChartSpec | null,
    nextContrib: ChartSpec | null,
    nextPinned = pinnedCharts,
  ): Promise<number> => {
    const cards = [
      ...(nextTrend ? [{ card_id: 'card_trend', tab: 'overview', col_span: 1, chart: nextTrend }] : []),
      ...(nextContrib ? [{ card_id: 'card_contrib', tab: 'overview', col_span: 1, chart: nextContrib }] : []),
      ...nextPinned.map((p, i) => ({ card_id: `card_pin_${i}`, tab: 'overview', col_span: 1, chart: p.spec })),
    ]
    const buildPayload = (rev: number) => ({
      dashboard_id: 'default_workbench',
      project_id: 'contoso_ops',
      revision: rev,
      snapshot_id: snapshotId,
      context_revision: latestRevRef.current,
      cards,
    })
    try {
      const saved = await api.patchDashboard('default_workbench', dashboardRevRef.current, buildPayload(dashboardRevRef.current))
      const nextRev = typeof saved?.revision === 'number' ? saved.revision : dashboardRevRef.current + 1
      setDashboardRevision(nextRev)
      dashboardRevRef.current = nextRev
      return nextRev
    } catch (firstErr: any) {
      // Single optimistic-lock retry after refreshing revision; never swallow persistent failures!
      const fresh = await api.getDashboard('default_workbench', snapshotId).catch(() => null)
      if (fresh && typeof fresh.revision === 'number' && fresh.revision !== dashboardRevRef.current) {
        dashboardRevRef.current = fresh.revision
        setDashboardRevision(fresh.revision)
        const savedRetry = await api.patchDashboard('default_workbench', fresh.revision, buildPayload(fresh.revision))
        const nextRev = typeof savedRetry?.revision === 'number' ? savedRetry.revision : fresh.revision + 1
        setDashboardRevision(nextRev)
        dashboardRevRef.current = nextRev
        return nextRev
      }
      throw new Error(firstErr?.message || '看板持久化保存失败')
    }
  }

  const snapshotsQ = useQuery({ queryKey: ['snapshots'], queryFn: api.getSnapshots })
  const catalogQ = useQuery({
    queryKey: ['catalog', snapshotId],
    queryFn: () => api.getCatalog(snapshotId),
  })
  const metricsQ = useQuery({
    queryKey: ['metrics', snapshotId],
    queryFn: () => api.getMetrics(snapshotId),
  })

  const snapshot = catalogQ.data?.snapshot
  const pack = catalogQ.data?.pack
  const capabilities = catalogQ.data?.capabilities || {}
  const defaultCurrency = pack?.default_currency || 'USD'

  const metricsMap = useMemo(() => {
    const out: Record<string, any> = {}
    for (const c of metricsQ.data?.candidates || []) out[c.id] = c
    return out
  }, [metricsQ.data])

  const activePeriod = useMemo(() => {
    if (periodKey === 'custom' && customPeriod) {
      return {
        start: customPeriod.start,
        end_exclusive: customPeriod.end_exclusive,
        label: `对话同步期间 (${customPeriod.start} ~ ${customPeriod.end_exclusive})`,
      }
    }
    const cov = snapshot?.coverage
    if (!cov) return { start: '2009-10-01', end_exclusive: '2010-01-01', label: '2009-Q4' }
    if (periodKey === 'latest_month') {
      return {
        start: cov.latest_complete_month_start,
        end_exclusive: cov.latest_complete_month_end_exclusive,
        label: `最近完整月 (${cov.latest_complete_month_start.slice(0, 7)})`,
      }
    }
    if (periodKey === 'full_year') {
      const yr = cov.latest_complete_quarter_start.slice(0, 4)
      return { start: `${yr}-01-01`, end_exclusive: `${Number(yr) + 1}-01-01`, label: `${yr} 全年` }
    }
    return {
      start: cov.latest_complete_quarter_start,
      end_exclusive: cov.latest_complete_quarter_end_exclusive,
      label: `最近完整季 (${cov.latest_complete_quarter_start} ~ ${cov.latest_complete_quarter_end_exclusive})`,
    }
  }, [snapshot, periodKey, customPeriod])

  // Keep drillDim valid when switching snapshots (e.g. Contoso -> WWI)
  useEffect(() => {
    const dims: any[] = catalogQ.data?.dimensions || []
    if (dims.length && !dims.some((d) => d.id === drillDim)) {
      const firstNonDate = dims.find((d) => !d.id.startsWith('date.'))
      if (firstNonDate) setDrillDim(firstNonDate.id)
    }
  }, [catalogQ.data, drillDim])

  // Core KPI query (Overview)
  const kpiQ = useQuery({
    queryKey: ['kpi', snapshotId, activePeriod.start, activePeriod.end_exclusive, comparisonKind, filters, defaultCurrency],
    enabled: Boolean(snapshot),
    queryFn: () =>
      api.runQuery({
        snapshot_id: snapshotId,
        metrics: ['recognized_revenue', 'recognized_cogs', 'gross_profit', 'gross_margin', 'sales_units'],
        period: { start: activePeriod.start, end_exclusive: activePeriod.end_exclusive },
        comparison: { kind: comparisonKind },
        group_by: [],
        filters,
        currency_policy: { mode: 'single_currency', currency_code: defaultCurrency },
      }),
  })

  // Target KPI query (when supported by snapshot)
  const targetKpiQ = useQuery({
    queryKey: ['target_kpi', snapshotId, activePeriod.start, activePeriod.end_exclusive, filters, defaultCurrency],
    enabled: Boolean(snapshot && capabilities.target_gap),
    queryFn: () =>
      api.runQuery({
        snapshot_id: snapshotId,
        metrics: ['gross_profit', 'gross_profit_target', 'gross_profit_target_gap', 'gross_profit_target_attainment'],
        period: { start: activePeriod.start, end_exclusive: activePeriod.end_exclusive },
        group_by: [],
        filters: filters.filter((f) => f.dimension !== 'promotion'),
        currency_policy: { mode: 'single_currency', currency_code: defaultCurrency },
      }),
  })

  // Trend chart query
  const defaultTrendQuery = useMemo(
    () => ({
      snapshot_id: snapshotId,
      metrics: ['recognized_revenue', 'gross_profit'],
      period: {
        start: `${activePeriod.start.slice(0, 4)}-01-01`,
        end_exclusive: activePeriod.end_exclusive,
      },
      group_by: ['date.month'],
      filters,
      currency_policy: { mode: 'single_currency' as const, currency_code: defaultCurrency },
    }),
    [snapshotId, activePeriod, filters, defaultCurrency],
  )

  const trendQ = useQuery({
    queryKey: ['trend', defaultTrendQuery],
    enabled: Boolean(snapshot),
    queryFn: () => api.runQuery(defaultTrendQuery),
  })

  // Contribution chart query
  const defaultContribQuery = useMemo(
    () => ({
      snapshot_id: snapshotId,
      metrics: [primaryMetric],
      period: { start: activePeriod.start, end_exclusive: activePeriod.end_exclusive },
      comparison: { kind: comparisonKind },
      group_by: [drillDim],
      filters,
      currency_policy: { mode: 'single_currency' as const, currency_code: defaultCurrency },
      top_n: 8,
      include_other_bucket: true,
    }),
    [snapshotId, primaryMetric, activePeriod, comparisonKind, drillDim, filters, defaultCurrency],
  )

  const contribQ = useQuery({
    queryKey: ['contrib', defaultContribQuery],
    enabled: Boolean(snapshot),
    queryFn: () => api.runQuery(defaultContribQuery),
  })

  // Reset default chart specs when global filters/snapshot change (without clobbering hydrated saved edits on initial load)
  useEffect(() => {
    if (hydratedCustomTrendRef.current) return
    setTrendResultOverride(null)
    setTrendSpec({
      chart_id: 'chart_overview_trend',
      revision: 1,
      type: 'line',
      query: defaultTrendQuery,
      result_id: trendQ.data?.result_id ?? null,
      context_revision: contextRevision,
      encoding: { x: 'date_month', y: 'recognized_revenue', y_secondary: 'gross_profit' },
      style: {
        title: '收入与毛利月度趋势',
        number_format: 'currency_0dp',
        legend: true,
        colors: ['#087e8b', '#162c40'],
        show_data_labels: false,
        hidden_series: [],
      },
      status: 'ready',
    })
  }, [defaultTrendQuery, trendQ.data?.result_id])

  useEffect(() => {
    if (hydratedCustomContribRef.current) return
    setContribResultOverride(null)
    setContribSpec({
      chart_id: 'chart_overview_contrib',
      revision: 1,
      type: 'bar',
      query: defaultContribQuery,
      result_id: contribQ.data?.result_id ?? null,
      context_revision: contextRevision,
      encoding: { x: drillDim.replace('.', '_'), y: `delta_${primaryMetric}` },
      style: {
        title: `${metricsMap[primaryMetric]?.display_name || primaryMetric}变动贡献（按 ${drillDim}）`,
        subtitle: `分母范围：${filters.length ? '当前父级筛选' : '全局'} · 保留“其他”与“未归属”`,
        number_format: primaryMetric === 'sales_units' ? 'integer' : 'currency_0dp',
        legend: false,
        colors: ['#087e8b'],
        show_data_labels: false,
        hidden_series: [],
      },
      status: 'ready',
    })
  }, [defaultContribQuery, contribQ.data?.result_id, drillDim, filters.length, primaryMetric, metricsMap])

  // Target Waterfall tab query
  const targetWaterfallQ = useQuery({
    queryKey: ['target_wf', snapshotId, activePeriod.start, activePeriod.end_exclusive, filters],
    enabled: Boolean(tab === 'target' && capabilities.target_gap),
    queryFn: () =>
      api.runDiagnostic({
        method: 'target_gap_waterfall',
        snapshot_id: snapshotId,
        dimension: 'geography.continent',
        start: activePeriod.start,
        end_exclusive: activePeriod.end_exclusive,
        filters: filters.filter((f) => f.dimension !== 'promotion'),
      }),
  })

  const targetStoreQ = useQuery({
    queryKey: ['target_store', snapshotId, activePeriod.start, activePeriod.end_exclusive, filters, defaultCurrency],
    enabled: Boolean(tab === 'target' && capabilities.target_gap),
    queryFn: () =>
      api.runQuery({
        snapshot_id: snapshotId,
        metrics: ['gross_profit', 'gross_profit_target', 'gross_profit_target_gap', 'gross_profit_target_attainment'],
        period: { start: activePeriod.start, end_exclusive: activePeriod.end_exclusive },
        group_by: ['store'],
        filters: filters.filter((f) => f.dimension !== 'promotion'),
        currency_policy: { mode: 'single_currency', currency_code: defaultCurrency },
      }),
  })

  // Product & Store tab: PVC + Shapley Mix diagnostics
  const pvcQ = useQuery({
    queryKey: ['pvc', snapshotId, activePeriod.start, activePeriod.end_exclusive, filters],
    enabled: Boolean(tab === 'product' && snapshot),
    queryFn: () =>
      api.runDiagnostic({
        method: 'symmetric_price_volume_cost',
        snapshot_id: snapshotId,
        key_fields: [pack?.id === 'wwi_demo' ? 'stock_item' : 'product'],
        start: activePeriod.start,
        end_exclusive: activePeriod.end_exclusive,
        filters,
      }),
  })

  const mixQ = useQuery({
    queryKey: ['mix', snapshotId, activePeriod.start, activePeriod.end_exclusive, filters],
    enabled: Boolean(tab === 'product' && snapshot),
    queryFn: () =>
      api.runDiagnostic({
        method: 'shapley_volume_price_mix',
        snapshot_id: snapshotId,
        key_fields: [pack?.id === 'wwi_demo' ? 'stock_item' : 'product'],
        start: activePeriod.start,
        end_exclusive: activePeriod.end_exclusive,
        filters,
      }),
  })

  // Inventory tab
  const invQ = useQuery({
    queryKey: ['inv', snapshotId, activePeriod.start, activePeriod.end_exclusive, filters],
    enabled: Boolean(tab === 'inventory' && capabilities.inventory_analysis),
    queryFn: () =>
      api.runDiagnostic({
        method: 'inventory_risk_clues',
        snapshot_id: snapshotId,
        dimension: 'product.category',
        start: activePeriod.start,
        end_exclusive: activePeriod.end_exclusive,
        filters: filters.filter((f) => ['geography.continent', 'store', 'product.category'].includes(f.dimension)),
      }),
  })

  // Online Customer tab
  const custQ = useQuery({
    queryKey: ['cust', snapshotId, activePeriod.start, activePeriod.end_exclusive, defaultCurrency],
    enabled: Boolean(tab === 'customer' && capabilities.online_customer_analysis),
    queryFn: () =>
      api.runQuery({
        snapshot_id: snapshotId,
        metrics: ['online_revenue', 'online_orders', 'online_aov', 'online_buyers', 'repeat_buyer_rate'],
        period: { start: activePeriod.start, end_exclusive: activePeriod.end_exclusive },
        group_by: ['customer.segment'],
        filters: [],
        currency_policy: { mode: 'single_currency', currency_code: defaultCurrency },
      }),
  })

  // Live Scenario computation hydrated from frozen baseline kpiQ
  useEffect(() => {
    if (tab !== 'scenario' || !kpiQ.data || kpiQ.data.status !== 'ok' || !kpiQ.data.rows_preview?.length) return
    const r0 = kpiQ.data.rows_preview[0]
    const payload: Record<string, unknown> = {
      name: '交互情景对比',
      snapshot_id: snapshotId,
      baseline_result_id: kpiQ.data.result_id,
      baseline_units: String(r0.sales_units ?? ''),
      baseline_revenue: String(r0.recognized_revenue ?? ''),
      baseline_cogs: String(r0.recognized_cogs ?? ''),
      unit_cost_change_pct: costPct / 100,
      price_change_pct: pricePct / 100,
      volume_response_mode: volMode,
    }
    if (volMode === 'explicit_volume_change') payload.volume_change_pct = volPct / 100
    if (volMode === 'constant_elasticity') {
      const eps = Number(elasticity)
      if (!Number.isNaN(eps)) payload.price_elasticity = eps
      payload.elasticity_source = '用户显式输入参数'
    }
    if (fixedCost.trim()) payload.fixed_cost = fixedCost.trim()

    let cancelled = false
    api
      .runScenario(payload)
      .then((res) => {
        if (!cancelled) setScenarioResult(res)
      })
      .catch((err) => {
        if (!cancelled) setScenarioResult({ status: 'missing_inputs', error: err.message })
      })
    return () => {
      cancelled = true
    }
  }, [tab, kpiQ.data, snapshotId, costPct, pricePct, volMode, volPct, elasticity, fixedCost])

  // Filter & Drill helpers
  const applyFilter = (dimension: string, value: string) => {
    setFilters((prev) => [...prev.filter((f) => f.dimension !== dimension), { dimension, op: 'eq', value }])
    bumpRevision()
    notify(`已筛选 ${dimension} = ${value}（旧诊断解释已标记过期）`)
  }

  const drillDown = (dimension: string, value: string) => {
    const hierarchies: any[] = catalogQ.data?.hierarchies || []
    let nextDim: string | null = null
    for (const h of hierarchies) {
      const idx = (h.levels as string[]).indexOf(dimension)
      if (idx >= 0 && idx < h.levels.length - 1) {
        nextDim = h.levels[idx + 1]
        break
      }
    }
    applyFilter(dimension, value)
    if (nextDim) {
      setDrillDim(nextDim)
      notify(`已下钻至下一层：${nextDim}（父节点范围：${dimension}=${value}）`)
    }
  }

  const resetFilters = () => {
    setFilters([])
    bumpRevision()
    notify('筛选范围已重置为全部有效业务')
  }

  // Open Chart Editor modal
  const openEditor = (slot: 'trend' | 'contrib', spec: ChartSpec) => {
    setEditingTarget({ slot, spec })
    setEditTitle(spec.style.title)
    setEditType(spec.type)
    setEditMetric(spec.query.metrics[0] || 'recognized_revenue')
    setEditColor(spec.style.colors[0] || '#087e8b')
  }

  const saveChartEdit = async () => {
    if (!editingTarget) return
    const { slot, spec } = editingTarget
    const patch: Record<string, unknown> = {
      title: editTitle.trim() || spec.style.title,
      type: editType,
      colors: [editColor, '#162c40', '#e07a5f'],
    }
    if (editMetric !== spec.query.metrics[0]) {
      patch.metrics = [editMetric]
    }
    try {
      const res = await api.proposeChartEdit(spec, patch)
      const nextTrend = slot === 'trend' ? res.chart : trendSpec
      const nextContrib = slot === 'contrib' ? res.chart : contribSpec
      // Persist FIRST before confirming success — if PATCH fails, surface error instead of pretending saved!
      await persistDashboardCards(nextTrend, nextContrib)
      if (slot === 'trend') {
        hydratedCustomTrendRef.current = true
        setTrendHistory((h) => [...h, { spec, result: trendResultOverride }])
        setTrendSpec(res.chart)
        if (res.result) setTrendResultOverride(res.result)
      } else {
        hydratedCustomContribRef.current = true
        setContribHistory((h) => [...h, { spec, result: contribResultOverride }])
        setContribSpec(res.chart)
        if (res.result) setContribResultOverride(res.result)
      }
      if (res.re_queried) {
        setContextRevision((r) => {
          const next = r + 1
          latestRevRef.current = next
          return next
        })
        setClaimsStale(true)
        setDashboardDirtySinceLastRun(true)
        notify('分析口径已变更：已执行新 QuerySpec、持久化看板版本并使旧解释失效')
      } else {
        notify('样式已更新并持久化到看板（复用原查询结果，未重新查询数据库）')
      }
      setEditingTarget(null)
    } catch (err: any) {
      notify(`图表编辑或看板持久化失败：${err.message}`)
    }
  }

  const syncContextFromAgent = (payload: any) => {
    const syncedCtx = payload?.context
    if (!syncedCtx?.query) return
    const q = syncedCtx.query
    if (Array.isArray(q.filters)) {
      setFilters(q.filters)
    }
    if (Array.isArray(q.group_by) && q.group_by[0]) {
      setDrillDim(q.group_by[0])
    }
    if (q.period?.start && q.period?.end_exclusive) {
      const cov = snapshot?.coverage
      const yr = cov?.latest_complete_quarter_start?.slice(0, 4)
      if (cov && q.period.start === cov.latest_complete_quarter_start && q.period.end_exclusive === cov.latest_complete_quarter_end_exclusive) {
        setCustomPeriod(null)
        setPeriodKey('latest_quarter')
      } else if (cov && q.period.start === cov.latest_complete_month_start && q.period.end_exclusive === cov.latest_complete_month_end_exclusive) {
        setCustomPeriod(null)
        setPeriodKey('latest_month')
      } else if (yr && q.period.start === `${yr}-01-01` && q.period.end_exclusive === `${Number(yr) + 1}-01-01`) {
        setCustomPeriod(null)
        setPeriodKey('full_year')
      } else {
        setCustomPeriod({ start: q.period.start, end_exclusive: q.period.end_exclusive })
        setPeriodKey('custom')
      }
    }
    const cmpKind = q.comparison?.kind
    if (cmpKind === 'previous_year_same_period' || cmpKind === 'previous_period') {
      setComparisonKind(cmpKind)
    }
    if (Array.isArray(q.metrics) && q.metrics.length === 1) {
      const mId = q.metrics[0]
      if (mId && metricsMap[mId]?.unit !== 'ratio') {
        setPrimaryMetric(mId)
      }
    }
    if (typeof syncedCtx.context_revision === 'number') {
      setContextRevision(syncedCtx.context_revision)
      latestRevRef.current = syncedCtx.context_revision
    }
    api.listBranches(threadId).then((b) => setBranches(b.branches || [])).catch(() => {})
  }

  // Agent Run with Multi-Turn Context Inheritance + Full Sync-Back + Stale-Revision Race Guard (T21, T22)
  const askAgent = async (question: string) => {
    const startRev = latestRevRef.current
    const shouldResetFromDashboard = !hasSentAgentTurn || dashboardDirtySinceLastRun
    setAgentRunning(true)
    setRunSteps([{ step: 'received', status: 'running', message: '正在解析当前上下文与口径...' }])
    try {
      const ctx = {
        project_id: 'contoso_ops',
        thread_id: threadId,
        branch_id: branchId,
        context_revision: startRev,
        snapshot_id: snapshotId,
        pack_id: pack?.id || 'contoso',
        query: {
          snapshot_id: snapshotId,
          metrics: ['recognized_revenue', 'gross_profit', 'gross_margin'],
          period: { start: activePeriod.start, end_exclusive: activePeriod.end_exclusive },
          comparison: { kind: comparisonKind },
          group_by: [drillDim],
          filters,
          currency_policy: { mode: 'single_currency', currency_code: defaultCurrency },
        },
      }
      const init = await api.runAgent({
        question,
        thread_id: threadId,
        branch_id: branchId,
        context: shouldResetFromDashboard ? ctx : undefined,
        context_mode: shouldResetFromDashboard ? 'reset_from_dashboard' : 'inherit_thread',
        async_mode: true,
      })
      setActiveRunId(init.run_id)

      const TERMINAL_STATUSES = new Set(['completed', 'partial', 'blocked', 'needs_input', 'failed', 'cancelled'])
      let finalized = false
      const finalizeRun = (finalRun: any) => {
        if (finalized) return
        finalized = true
        setAgentRunning(false)
        if (latestRevRef.current !== startRev) {
          setClaimsStale(true)
          notify('检测到慢任务返回时看板筛选已更新：已拦截覆盖，旧结果标为过期。')
          return
        }
        const payload = finalRun.result || finalRun
        setActiveRun(payload)
        setHasSentAgentTurn(true)
        setDashboardDirtySinceLastRun(false)
        setClaimsStale(false)
        syncContextFromAgent(payload)
      }

      const pollUntilTerminal = async () => {
        for (let attempt = 0; attempt < 240; attempt++) {
          if (finalized) return
          const cur = await api.getRun(init.run_id).catch(() => null)
          if (cur && TERMINAL_STATUSES.has(cur.status)) {
            finalizeRun(cur)
            return
          }
          await new Promise((r) => setTimeout(r, 1500))
        }
        if (!finalized) {
          setAgentRunning(false)
          notify('诊断任务等待超时，请稍后刷新或重新提问')
        }
      }

      const es = new EventSource(`/runs/${encodeURIComponent(init.run_id)}/events`)
      es.onmessage = () => {}
      const onStep = (ev: MessageEvent) => {
        try {
          const parsed = JSON.parse(ev.data)
          if (parsed?.data?.step) {
            setRunSteps((prev) => [...prev, { step: parsed.data.step, status: parsed.data.status, message: parsed.data.message }])
          }
        } catch {}
      }
      es.addEventListener('step.running', onStep)
      es.addEventListener('step.done', onStep)
      es.addEventListener('step.blocked', onStep)
      es.addEventListener('step.needs_input', onStep)
      es.addEventListener('step.warning', onStep)
      es.addEventListener('step.cancelled', onStep)
      es.addEventListener('done', async () => {
        es.close()
        const finalRun = await api.getRun(init.run_id).catch(() => null)
        if (finalRun && TERMINAL_STATUSES.has(finalRun.status)) {
          finalizeRun(finalRun)
        } else {
          void pollUntilTerminal()
        }
      })
      es.onerror = async () => {
        es.close()
        if (finalized) return
        const cur = await api.getRun(init.run_id).catch(() => null)
        if (cur && TERMINAL_STATUSES.has(cur.status)) {
          finalizeRun(cur)
        } else {
          // SSE dropped while LLM is still reasoning: stay in running state and poll cleanly until terminal!
          void pollUntilTerminal()
        }
      }
    } catch (err: any) {
      setAgentRunning(false)
      notify(`诊断执行失败：${err.message}`)
    }
  }

  const cancelAgent = async () => {
    if (!activeRunId) return
    await api.cancelRun(activeRunId).catch(() => {})
    setAgentRunning(false)
    notify('诊断任务已取消并回收查询资源')
  }

  const handleCreateBranch = async () => {
    try {
      const created = await api.createBranch(threadId, branchId)
      const list = await api.listBranches(threadId)
      setBranches(list.branches || [])
      setBranchId(created.branch_id)
      setDashboardDirtySinceLastRun(false)
      notify(`已从 ${branchId} 新建分析分支 ${created.branch_id}（原分支保留）`)
    } catch (err: any) {
      notify(`新建分支前请先执行一次诊断任务（${err.message}）`)
    }
  }

  const handleExport = async (chartsOnly = false) => {
    setExporting(true)
    try {
      const activeCharts = [
        ...(trendSpec ? [{ ...trendSpec, result_id: (trendResultOverride || trendQ.data)?.result_id ?? trendSpec.result_id }] : []),
        ...(contribSpec ? [{ ...contribSpec, result_id: (contribResultOverride || contribQ.data)?.result_id ?? contribSpec.result_id }] : []),
        ...pinnedCharts.map((p) => p.spec),
      ]
      const currentContext = {
        project_id: 'contoso_ops',
        thread_id: threadId,
        branch_id: branchId,
        context_revision: contextRevision,
        snapshot_id: snapshotId,
        pack_id: pack?.id || 'contoso',
        query: {
          snapshot_id: snapshotId,
          metrics: ['recognized_revenue', 'gross_profit', 'gross_margin'],
          period: { start: activePeriod.start, end_exclusive: activePeriod.end_exclusive },
          comparison: { kind: comparisonKind },
          group_by: [drillDim],
          filters,
          currency_policy: { mode: 'single_currency', currency_code: defaultCurrency },
        },
      }
      const manifest = await api.exportBundle({
        bundle_id: chartsOnly ? undefined : activeRun?.bundle_id || undefined,
        snapshot_id: snapshotId,
        charts: activeCharts,
        context: currentContext,
        claims_stale: chartsOnly ? false : Boolean(claimsStale && activeRun),
        include_bundle_claims: !chartsOnly,
        dashboard_id: 'default_workbench',
        dashboard_revision: dashboardRevision,
        formats: ['html', 'pptx', 'csv', 'json', 'md'],
      })
      setExportModal(manifest)
      notify('分析包已按当前看板图表版本通过独立复算校验并完成导出')
    } catch (err: any) {
      notify(`导出被校验门禁阻断：${err.message}`)
    } finally {
      setExporting(false)
    }
  }

  const kpiRow = kpiQ.data?.rows_preview?.[0] || {}
  const tgtRow = targetKpiQ.data?.rows_preview?.[0] || {}
  const scopeText = filters.length ? filters.map((f) => `${f.dimension}=${f.value}`).join(' · ') : '全部有效业务'

  return (
    <>
      <div className="banner">
        {snapshot
          ? `${snapshot.display_label} · ${snapshot.disclaimer}`
          : '正在加载数据集快照与业务包...'}
      </div>

      <div className="app-shell">
        <nav className="sidebar" aria-label="业务导航">
          <div className="brand">
            经营诊断
            <small>OPERATIONS ANALYST</small>
          </div>
          {TABS.map((t) => (
            <button
              key={t.id}
              type="button"
              className={`nav-btn ${tab === t.id ? 'active' : ''}`}
              onClick={() => setTab(t.id)}
            >
              {t.label}
            </button>
          ))}
          <div className="sidebar-meta">
            <div>业务包：{pack?.id || '—'} v{pack?.version || '—'}</div>
            <div>快照：{snapshotId}</div>
            <div>完整期间：{snapshot?.coverage?.latest_complete_quarter_start} 起</div>
            <div>不完整月：{snapshot?.coverage?.partial_months?.join(', ') || '无'}</div>
          </div>
        </nav>

        <div className="workspace">
          <header className="topbar">
            <div>
              <h1>{TABS.find((t) => t.id === tab)?.label}</h1>
              <p>看板与诊断助手共用同一指标口径、受约束查询与证据版本（rev {contextRevision}）</p>
            </div>
            <div className="actions">
              <span className="tag warn">{snapshot?.dataset_mode || 'loading'}</span>
              <button type="button" onClick={() => setAssistantOpen((o) => !o)}>
                {assistantOpen ? '收起助手' : '展开诊断助手'}
              </button>
              <button
                type="button"
                onClick={() => {
                  setEvidenceOpen(true)
                  if (!evidenceResult && kpiQ.data) setEvidenceResult(kpiQ.data)
                }}
              >
                查看口径与证据
              </button>
              <button
                type="button"
                className="primary"
                onClick={() => handleExport(false)}
                disabled={exporting || Boolean(claimsStale && activeRun)}
                title={claimsStale && activeRun ? '看板筛选已变更，旧诊断结论已过期，请先刷新诊断或点击“仅导出当前看板”' : ''}
              >
                {exporting ? '校验并导出中...' : claimsStale && activeRun ? '旧结论已过期（禁止混导）' : '生成展示文件'}
              </button>
              {claimsStale && activeRun && (
                <button type="button" onClick={() => handleExport(true)} disabled={exporting}>
                  仅导出当前看板
                </button>
              )}
            </div>
          </header>

          <div className="filters-bar">
            <label className="filter-pill">
              快照
              <select
                value={snapshotId}
                onChange={(e) => {
                  setSnapshotId(e.target.value)
                  setFilters([])
                  setCustomPeriod(null)
                  setPeriodKey('latest_quarter')
                  setPrimaryMetric('gross_profit')
                  bumpRevision()
                }}
              >
                {(snapshotsQ.data?.snapshots || []).map((s: any) => (
                  <option key={s.id} value={s.id}>
                    {s.display_label}
                  </option>
                ))}
              </select>
            </label>

            <label className="filter-pill">
              时间窗
              <select
                value={periodKey}
                onChange={(e) => {
                  const val = e.target.value
                  if (val !== 'custom') setCustomPeriod(null)
                  setPeriodKey(val)
                  bumpRevision()
                }}
              >
                <option value="latest_quarter">最近完整季 ({snapshot?.coverage?.latest_complete_quarter_start?.slice(0, 7)} 起)</option>
                <option value="latest_month">最近完整月 ({snapshot?.coverage?.latest_complete_month_start?.slice(0, 7)})</option>
                <option value="full_year">完整年度</option>
                {customPeriod && (
                  <option value="custom">
                    对话同步 ({customPeriod.start} ~ {customPeriod.end_exclusive})
                  </option>
                )}
              </select>
            </label>

            <label className="filter-pill">
              对比
              <select
                value={comparisonKind}
                onChange={(e) => {
                  setComparisonKind(e.target.value as any)
                  bumpRevision()
                }}
              >
                <option value="previous_year_same_period">可比去年同期 (YoY)</option>
                <option value="previous_period">上一完整期间 (QoQ/MoM)</option>
              </select>
            </label>

            <span className="filter-pill">
              币种 <strong>{defaultCurrency} (单币种核验)</strong>
            </span>

            <div className="breadcrumbs">
              <span className="crumb">范围: {scopeText}</span>
              {filters.length > 0 && (
                <>
                  <button
                    type="button"
                    className="small"
                    onClick={() => {
                      setFilters((prev) => prev.slice(0, -1))
                      bumpRevision()
                    }}
                  >
                    返回上层
                  </button>
                  <button type="button" className="small" onClick={resetFilters}>
                    清空筛选
                  </button>
                </>
              )}
            </div>
          </div>

          <div className={`main-body ${assistantOpen ? '' : 'assistant-collapsed'}`}>
            <main>
              {/* TAB 1: OVERVIEW */}
              {tab === 'overview' && (
                <>
                  <div className="kpis">
                    <div className="card">
                      <div className="kpi-label">确认收入 ({defaultCurrency})</div>
                      <div className="kpi-value">{fmtMoney(kpiRow.recognized_revenue)}</div>
                      <div className={`kpi-delta ${Number(kpiRow.pct_change_recognized_revenue) >= 0 ? 'pos' : 'neg'}`}>
                        对比期 {fmtPct(kpiRow.pct_change_recognized_revenue, true)}
                      </div>
                      <div className="kpi-note">已扣折扣与退货 · 基准 {fmtMoney(kpiRow.baseline_recognized_revenue)}</div>
                    </div>

                    <div className="card">
                      <div className="kpi-label">毛利 ({defaultCurrency})</div>
                      <div className="kpi-value">{fmtMoney(kpiRow.gross_profit)}</div>
                      <div className={`kpi-delta ${Number(kpiRow.pct_change_gross_profit) >= 0 ? 'pos' : 'neg'}`}>
                        对比期 {fmtPct(kpiRow.pct_change_gross_profit, true)}
                      </div>
                      <div className="kpi-note">确认收入 − 确认成本 · 变动 {fmtMoney(kpiRow.delta_gross_profit)}</div>
                    </div>

                    <div className="card">
                      <div className="kpi-label">毛利率 (汇总毛利 / 汇总收入)</div>
                      <div className="kpi-value">{fmtPct(kpiRow.gross_margin)}</div>
                      <div className={`kpi-delta ${Number(kpiRow.delta_gross_margin) >= 0 ? 'pos' : 'neg'}`}>
                        变动 {kpiRow.delta_gross_margin != null ? `${(Number(kpiRow.delta_gross_margin) * 100).toFixed(1)} pp` : '—'}
                      </div>
                      <div className="kpi-note">基准毛利率 {fmtPct(kpiRow.baseline_gross_margin)}</div>
                    </div>

                    <div className="card">
                      <div className="kpi-label">毛利目标完成率</div>
                      {capabilities.target_gap ? (
                        <>
                          <div className="kpi-value">{fmtPct(tgtRow.gross_profit_target_attainment)}</div>
                          <div className={`kpi-delta ${Number(tgtRow.gross_profit_target_gap) >= 0 ? 'pos' : 'neg'}`}>
                            目标缺口 {fmtMoney(tgtRow.gross_profit_target_gap)}
                          </div>
                          <div className="kpi-note">目标 {fmtMoney(tgtRow.gross_profit_target)}（共同粒度预聚合）</div>
                        </>
                      ) : (
                        <>
                          <div className="kpi-value">—</div>
                          <div className="kpi-note">当前业务包未提供已核验目标表，已禁用目标达成显示（不伪造 0）。</div>
                        </>
                      )}
                    </div>
                  </div>

                  <div className="grid-2">
                    {trendSpec && (
                      <EChartCard
                        spec={trendSpec}
                        result={trendResultOverride || trendQ.data || null}
                        loading={trendQ.isLoading}
                        error={trendQ.error ? (trendQ.error as Error).message : null}
                        onEditClick={(s) => openEditor('trend', s)}
                        canUndo={trendHistory.length > 0}
                        onUndo={async () => {
                          const prev = trendHistory[trendHistory.length - 1]
                          if (!prev) return
                          try {
                            await persistDashboardCards(prev.spec, contribSpec)
                            setTrendHistory((h) => h.slice(0, -1))
                            setTrendSpec(prev.spec)
                            setTrendResultOverride(prev.result)
                            notify('已撤销至上一图表版本并同步还原配套数据与看板持久化')
                          } catch (err: any) {
                            notify(`撤销保存失败：${err.message}`)
                          }
                        }}
                        onSelectEvidence={(r, s) => {
                          setEvidenceResult(r)
                          setEvidenceChart(s)
                          setEvidenceOpen(true)
                        }}
                      />
                    )}
                    {contribSpec && (
                      <div>
                        <EChartCard
                          spec={contribSpec}
                          result={contribResultOverride || contribQ.data || null}
                          loading={contribQ.isLoading}
                          error={contribQ.error ? (contribQ.error as Error).message : null}
                          onEditClick={(s) => openEditor('contrib', s)}
                          canUndo={contribHistory.length > 0}
                          onUndo={async () => {
                            const prev = contribHistory[contribHistory.length - 1]
                            if (!prev) return
                            try {
                              await persistDashboardCards(trendSpec, prev.spec)
                              setContribHistory((h) => h.slice(0, -1))
                              setContribSpec(prev.spec)
                              setContribResultOverride(prev.result)
                              notify('已撤销至上一图表版本并同步还原配套数据与看板持久化')
                            } catch (err: any) {
                              notify(`撤销保存失败：${err.message}`)
                            }
                          }}
                          onFilterValue={applyFilter}
                          onDrillValue={drillDown}
                          onAskAgent={(q) => {
                            setAssistantOpen(true)
                            askAgent(q)
                          }}
                          onSelectEvidence={(r, s) => {
                            setEvidenceResult(r)
                            setEvidenceChart(s)
                            setEvidenceOpen(true)
                          }}
                        />
                        <div className="drill-bar">
                          {(catalogQ.data?.dimensions || [])
                            .filter((d: any) => !d.id.startsWith('date.') && d.supported_facts?.includes('sales'))
                            .slice(0, 6)
                            .map((d: any) => (
                              <button
                                key={d.id}
                                type="button"
                                className={`small ${drillDim === d.id ? 'primary' : ''}`}
                                onClick={() => setDrillDim(d.id)}
                              >
                                按{d.display_name}
                              </button>
                            ))}
                        </div>
                      </div>
                    )}
                  </div>

                  {pinnedCharts.length > 0 && (
                    <div className="grid-2">
                      {pinnedCharts.map((pc) => (
                        <EChartCard
                          key={pc.spec.chart_id}
                          spec={pc.spec}
                          result={pc.result}
                          onSelectEvidence={(r, s) => {
                            setEvidenceResult(r)
                            setEvidenceChart(s)
                            setEvidenceOpen(true)
                          }}
                        />
                      ))}
                    </div>
                  )}

                  <div className="card">
                    <div className="card-head">
                      <h2>经营发现与证据状态</h2>
                      <button
                        type="button"
                        className="small primary"
                        onClick={() => askAgent('本季度收入增长，为什么毛利目标没完成？')}
                      >
                        运行完整毛利目标诊断
                      </button>
                    </div>
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>内容类型</th>
                          <th>摘要</th>
                          <th>证据绑定</th>
                        </tr>
                      </thead>
                      <tbody>
                        {(activeRun?.claims || []).length === 0 ? (
                          <tr>
                            <td colSpan={3} style={{ color: '#647486' }}>
                              尚未运行 Agent 诊断。可直接浏览上方看板，或点击“运行完整毛利目标诊断”生成证据化结论。
                            </td>
                          </tr>
                        ) : (
                          activeRun.claims.map((c: Claim) => (
                            <tr key={c.claim_id}>
                              <td>
                                <span
                                  className={`tag ${
                                    c.claim_type === 'candidate_explanation'
                                      ? 'hyp'
                                      : c.claim_type === 'scenario_assumption'
                                        ? 'scn'
                                        : 'obs'
                                  }`}
                                >
                                  {c.claim_type}
                                </span>
                              </td>
                              <td>{c.text}</td>
                              <td>
                                {c.evidence_refs?.length
                                  ? c.evidence_refs.map((e) => e.evidence_id).join(', ')
                                  : '无（非实绩结论）'}
                              </td>
                            </tr>
                          ))
                        )}
                      </tbody>
                    </table>
                  </div>
                </>
              )}

              {/* TAB 2: TARGET GAP */}
              {tab === 'target' && (
                <div style={{ display: 'grid', gap: 14 }}>
                  {!capabilities.target_gap ? (
                    <div className="card">
                      <h2>目标差异工作台不可用</h2>
                      <p style={{ color: '#647486', fontSize: 13 }}>
                        当前快照尚未核验目标表粒度与 GrossMarginQuota 业务含义，系统拒绝伪造目标值。可返回“经营总览”执行销售与毛利同比变化诊断。
                      </p>
                    </div>
                  ) : (
                    <>
                      <div className="card">
                        <div className="card-head">
                          <h2>大区毛利目标缺口瀑布拆解（先按共同粒度预聚合，无关联放大）</h2>
                          <button type="button" className="small primary" onClick={() => askAgent('本季度收入增长，为什么毛利目标没完成？')}>
                            让 Agent 逐层定位缺口
                          </button>
                        </div>
                        {targetWaterfallQ.data && (
                          <>
                            <div style={{ display: 'flex', gap: 18, fontSize: 13, marginBottom: 12, flexWrap: 'wrap' }}>
                              <span>总目标：<strong>{fmtMoney(targetWaterfallQ.data.summary.total_target)}</strong></span>
                              <span>总实绩：<strong>{fmtMoney(targetWaterfallQ.data.summary.total_actual)}</strong></span>
                              <span>总缺口：<strong style={{ color: '#c0392b' }}>{fmtMoney(targetWaterfallQ.data.summary.total_gap)}</strong></span>
                              <span>完成率：<strong>{fmtPct(targetWaterfallQ.data.summary.attainment)}</strong></span>
                              <span>分解残差：<code>{targetWaterfallQ.data.residual}</code></span>
                            </div>
                            <table className="data-table">
                              <thead>
                                <tr>
                                  <th>步骤 / 大区</th>
                                  <th>目标</th>
                                  <th>实绩</th>
                                  <th>目标差异 (Actual - Target)</th>
                                  <th>缺口占比</th>
                                </tr>
                              </thead>
                              <tbody>
                                {targetWaterfallQ.data.rows.map((r: any, idx: number) => (
                                  <tr key={idx}>
                                    <td><strong>{r.step}</strong></td>
                                    <td>{r.target ? fmtMoney(r.target) : r.value ? fmtMoney(r.value) : '—'}</td>
                                    <td>{r.actual ? fmtMoney(r.actual) : '—'}</td>
                                    <td style={{ color: Number(r.delta) < 0 ? '#c0392b' : '#16794b', fontWeight: 600 }}>
                                      {fmtMoney(r.delta)}
                                    </td>
                                    <td>{fmtPct(r.share_of_gap)}</td>
                                  </tr>
                                ))}
                              </tbody>
                            </table>
                          </>
                        )}
                      </div>

                      {targetStoreQ.data && (
                        <EChartCard
                          spec={{
                            chart_id: 'chart_target_store',
                            revision: 1,
                            type: 'waterfall',
                            query: {
                              snapshot_id: snapshotId,
                              metrics: ['gross_profit_target_gap'],
                              period: { start: activePeriod.start, end_exclusive: activePeriod.end_exclusive },
                              group_by: ['store'],
                              filters,
                              currency_policy: { mode: 'single_currency', currency_code: defaultCurrency },
                            },
                            result_id: targetStoreQ.data.result_id,
                            context_revision: contextRevision,
                            encoding: { x: 'store', y: 'gross_profit_target_gap' },
                            style: {
                              title: '门店级毛利目标缺口分布（点击门店可下钻或追问）',
                              number_format: 'currency_0dp',
                              legend: false,
                              colors: ['#087e8b'],
                              show_data_labels: false,
                              hidden_series: [],
                            },
                            status: 'ready',
                          }}
                          result={targetStoreQ.data}
                          onFilterValue={applyFilter}
                          onAskAgent={askAgent}
                          onSelectEvidence={(r, s) => {
                            setEvidenceResult(r)
                            setEvidenceChart(s)
                            setEvidenceOpen(true)
                          }}
                        />
                      )}
                    </>
                  )}
                </div>
              )}

              {/* TAB 3: PRODUCT & STORE (PVC + SHAPLEY MIX) */}
              {tab === 'product' && (
                <div style={{ display: 'grid', gap: 14 }}>
                  <div className="card">
                    <div className="card-head">
                      <h2>可比单品对称量价成本拆解（Symmetric Volume-Price-Cost）</h2>
                      <span className="tag obs">残差 = {pvcQ.data?.residual ?? '—'}</span>
                    </div>
                    {pvcQ.data?.summary?.gross_profit_bridge ? (
                      <>
                        <div className="kpis">
                          <div className="card">
                            <div className="kpi-label">毛利总变动 (ΔG)</div>
                            <div className="kpi-value">{fmtMoney(pvcQ.data.summary.gross_profit_bridge.total_delta)}</div>
                          </div>
                          <div className="card">
                            <div className="kpi-label">销量贡献 (Volume)</div>
                            <div className="kpi-value">{fmtMoney(pvcQ.data.summary.gross_profit_bridge.volume_contribution)}</div>
                          </div>
                          <div className="card">
                            <div className="kpi-label">净成交价贡献 (Price)</div>
                            <div className="kpi-value">{fmtMoney(pvcQ.data.summary.gross_profit_bridge.price_contribution)}</div>
                          </div>
                          <div className="card">
                            <div className="kpi-label">单位成本贡献 (Cost)</div>
                            <div className="kpi-value">{fmtMoney(pvcQ.data.summary.gross_profit_bridge.cost_contribution)}</div>
                          </div>
                        </div>
                        <div style={{ fontSize: 12, color: '#647486', marginBottom: 10 }}>
                          可比单品 {pvcQ.data.summary.comparable_items} 项 · 新品进入 {pvcQ.data.summary.entry_items} 项 · 退市退出 {pvcQ.data.summary.exit_items} 项 · 新品/退出独立贡献 {fmtMoney(pvcQ.data.summary.gross_profit_bridge.entry_exit_contribution)}
                        </div>
                        <div className="table-wrap">
                          <table className="data-table">
                            <thead>
                              <tr>
                                <th>单品</th>
                                <th>状态</th>
                                <th>q0 → q1</th>
                                <th>p0 → p1</th>
                                <th>c0 → c1</th>
                                <th>毛利变动</th>
                                <th>量贡献</th>
                                <th>价贡献</th>
                                <th>成本贡献</th>
                              </tr>
                            </thead>
                            <tbody>
                              {(pvcQ.data.rows || []).slice(0, 14).map((r: any, i: number) => (
                                <tr key={i}>
                                  <td>{Object.values(r.item_key || {}).join(' / ')}</td>
                                  <td><span className={`tag ${r.status === 'comparable' ? 'obs' : 'warn'}`}>{r.status}</span></td>
                                  <td>{r.q0} → {r.q1}</td>
                                  <td>{r.p0 ?? '—'} → {r.p1 ?? '—'}</td>
                                  <td>{r.c0 ?? '—'} → {r.c1 ?? '—'}</td>
                                  <td style={{ fontWeight: 600 }}>{fmtMoney(r.gp_delta)}</td>
                                  <td>{fmtMoney(r.volume_contribution)}</td>
                                  <td>{fmtMoney(r.price_contribution)}</td>
                                  <td>{fmtMoney(r.cost_contribution)}</td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      </>
                    ) : (
                      <p style={{ color: '#647486', fontSize: 12 }}>正在计算可比单品量价成本拆解...</p>
                    )}
                  </div>

                  <div className="card">
                    <div className="card-head">
                      <h2>三因素 Shapley 量-结构-价拆解（区分组合 Mix 与单品纯调价 Price）</h2>
                      <span className="tag obs">残差 = {mixQ.data?.residual ?? '—'}</span>
                    </div>
                    {mixQ.data?.summary && (
                      <>
                        <p style={{ fontSize: 12, color: '#647486' }}>
                          综合均价变化：{fmtMoney(mixQ.data.summary.blended_avg_price_baseline, 2)} → {fmtMoney(mixQ.data.summary.blended_avg_price_current, 2)}。
                          商品组合结构（Mix）与单品价格（Price）严格分离，避免将结构变化误判为降价。
                        </p>
                        <table className="data-table">
                          <thead>
                            <tr>
                              <th>分解因子</th>
                              <th>收入变动贡献</th>
                            </tr>
                          </thead>
                          <tbody>
                            {(mixQ.data.rows || []).map((r: any, i: number) => (
                              <tr key={i}>
                                <td>{r.factor}</td>
                                <td style={{ fontWeight: 600 }}>{fmtMoney(r.effect)}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </>
                    )}
                  </div>
                </div>
              )}

              {/* TAB 4: INVENTORY */}
              {tab === 'inventory' && (
                <div className="card">
                  <div className="card-head">
                    <h2>库存时点快照与安全库存风险线索</h2>
                    <span className="tag hyp">仅作待验证线索 · 不估测已损失收入</span>
                  </div>
                  {!capabilities.inventory_analysis ? (
                    <p style={{ color: '#647486', fontSize: 13 }}>当前数据集无库存快照表。</p>
                  ) : (
                    <>
                      <p style={{ fontSize: 12, color: '#647486' }}>
                        采用窗口内最新共同快照日汇总（period_end），严禁跨日累加每日存量。
                      </p>
                      <table className="data-table">
                        <thead>
                          <tr>
                            <th>品类</th>
                            <th>期末现货库存</th>
                            <th>期末库存金额</th>
                            <th>安全库存差额 (OnHand − Safety)</th>
                            <th>风险线索</th>
                          </tr>
                        </thead>
                        <tbody>
                          {(invQ.data?.rows || []).map((r: any, i: number) => (
                            <tr key={i}>
                              <td>{r.product_category}</td>
                              <td>{fmtInt(r.inventory_on_hand)}</td>
                              <td>{fmtMoney(r.inventory_value)}</td>
                              <td style={{ color: Number(r.inventory_safety_gap) < 0 ? '#c0392b' : '#16794b', fontWeight: 600 }}>
                                {fmtInt(r.inventory_safety_gap)}
                              </td>
                              <td><span className="tag warn">{r.risk_clue}</span></td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </>
                  )}
                </div>
              )}

              {/* TAB 5: ONLINE CUSTOMER */}
              {tab === 'customer' && (
                <div className="card">
                  <div className="card-head">
                    <h2>在线客户经营（严格限定 FactOnlineSales 范围）</h2>
                    <span className="tag obs">订单组合键去重</span>
                  </div>
                  {!capabilities.online_customer_analysis ? (
                    <p style={{ color: '#647486', fontSize: 13 }}>当前数据集无在线客户订单明细表。</p>
                  ) : (
                    <>
                      <p style={{ fontSize: 12, color: '#647486' }}>
                        订单数按 <code>store_key:sales_order_number</code> 去重计算（不按明细行数）；复购率为观察期内下单 ≥ 2 次客户占比，不等同企业首次新客留存。
                      </p>
                      <table className="data-table">
                        <thead>
                          <tr>
                            <th>客户类型</th>
                            <th>在线确认收入</th>
                            <th>去重订单数</th>
                            <th>客单价 (AOV)</th>
                            <th>购买客户数</th>
                            <th>观察期内复购率</th>
                          </tr>
                        </thead>
                        <tbody>
                          {(custQ.data?.rows_preview || []).map((r: any, i: number) => (
                            <tr key={i}>
                              <td><strong>{r.customer_segment}</strong></td>
                              <td>{fmtMoney(r.online_revenue)}</td>
                              <td>{fmtInt(r.online_orders)}</td>
                              <td>{fmtMoney(r.online_aov, 2)}</td>
                              <td>{fmtInt(r.online_buyers)}</td>
                              <td>{fmtPct(r.repeat_buyer_rate)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </>
                  )}
                </div>
              )}

              {/* TAB 6: SCENARIO */}
              {tab === 'scenario' && (
                <div className="card">
                  <div className="card-head">
                    <h2>显式假设驱动的情景测算（不改写历史实绩）</h2>
                    <button
                      type="button"
                      className="small"
                      onClick={() => {
                        setCostPct(0)
                        setPricePct(0)
                        setVolMode('constant_volume')
                        setVolPct(0)
                        setFixedCost('')
                        notify('参数已恢复基准（0%），结果与冻结实绩一致')
                      }}
                    >
                      恢复基准参数
                    </button>
                  </div>
                  <div className="scenario-grid">
                    <div>
                      <div className="slider-row">
                        <label style={{ fontSize: 12 }}>
                          单位成本变化：<strong>{costPct > 0 ? `+${costPct}` : costPct}%</strong>
                        </label>
                        <input type="range" min={-20} max={20} step={1} value={costPct} onChange={(e) => setCostPct(Number(e.target.value))} />
                      </div>
                      <div className="slider-row">
                        <label style={{ fontSize: 12 }}>
                          成交单价变化：<strong>{pricePct > 0 ? `+${pricePct}` : pricePct}%</strong>
                        </label>
                        <input type="range" min={-20} max={20} step={1} value={pricePct} onChange={(e) => setPricePct(Number(e.target.value))} />
                      </div>
                      <div className="slider-row">
                        <label style={{ fontSize: 12, display: 'block', marginBottom: 4 }}>销量反应假设（显式声明，非自动预测）</label>
                        <select value={volMode} onChange={(e) => setVolMode(e.target.value as any)} style={{ width: '100%', padding: 6 }}>
                          <option value="constant_volume">保持销量不变（情景假设）</option>
                          <option value="explicit_volume_change">手动输入销量变化 %</option>
                          <option value="constant_elasticity">常弹性公式 q1 = q0*(p1/p0)^ε</option>
                        </select>
                      </div>
                      {volMode === 'explicit_volume_change' && (
                        <div className="slider-row">
                          <label style={{ fontSize: 12 }}>显式销量变化：<strong>{volPct}%</strong></label>
                          <input type="range" min={-30} max={30} step={1} value={volPct} onChange={(e) => setVolPct(Number(e.target.value))} />
                        </div>
                      )}
                      {volMode === 'constant_elasticity' && (
                        <div className="slider-row">
                          <label style={{ fontSize: 12 }}>价格弹性 ε（≤ 0，需用户提供来源）</label>
                          <input value={elasticity} onChange={(e) => setElasticity(e.target.value)} style={{ width: '100%', padding: 6 }} />
                        </div>
                      )}
                      <div className="slider-row">
                        <label style={{ fontSize: 12 }}>固定成本 F（可选，用于计算盈亏平衡 q = F / (p - c)）</label>
                        <input
                          value={fixedCost}
                          onChange={(e) => setFixedCost(e.target.value)}
                          placeholder="留空则提示缺少完整固定成本"
                          style={{ width: '100%', padding: 6 }}
                        />
                      </div>
                    </div>

                    <div>
                      {scenarioResult?.status === 'ok' ? (
                        <>
                          <div style={{ marginBottom: 10 }}>
                            <span className="tag scn">conditional_scenario_not_forecast</span>
                            <span className="tag pass">actuals_mutable = false</span>
                          </div>
                          <table className="data-table">
                            <thead>
                              <tr>
                                <th>经营指标</th>
                                <th>冻结基准实绩</th>
                                <th>情景测算值</th>
                                <th>变动差额</th>
                              </tr>
                            </thead>
                            <tbody>
                              <tr>
                                <td>收入</td>
                                <td>{fmtMoney(scenarioResult.baseline_metrics.revenue)}</td>
                                <td><strong>{fmtMoney(scenarioResult.scenario_metrics.revenue)}</strong></td>
                                <td>{fmtMoney(scenarioResult.deltas.revenue_delta)}</td>
                              </tr>
                              <tr>
                                <td>销售成本</td>
                                <td>{fmtMoney(scenarioResult.baseline_metrics.cogs)}</td>
                                <td><strong>{fmtMoney(scenarioResult.scenario_metrics.cogs)}</strong></td>
                                <td>{fmtMoney(scenarioResult.deltas.cogs_delta)}</td>
                              </tr>
                              <tr>
                                <td>毛利</td>
                                <td>{fmtMoney(scenarioResult.baseline_metrics.gross_profit)}</td>
                                <td><strong>{fmtMoney(scenarioResult.scenario_metrics.gross_profit)}</strong></td>
                                <td style={{ fontWeight: 700, color: Number(scenarioResult.deltas.gross_profit_delta) >= 0 ? '#16794b' : '#c0392b' }}>
                                  {fmtMoney(scenarioResult.deltas.gross_profit_delta)}
                                </td>
                              </tr>
                              <tr>
                                <td>毛利率</td>
                                <td>{fmtPct(scenarioResult.baseline_metrics.gross_margin)}</td>
                                <td><strong>{fmtPct(scenarioResult.scenario_metrics.gross_margin)}</strong></td>
                                <td>{scenarioResult.deltas.gross_margin_delta_pp} pp</td>
                              </tr>
                            </tbody>
                          </table>
                          <div style={{ marginTop: 10, fontSize: 12, padding: 10, background: '#f8fafc', borderRadius: 7 }}>
                            <strong>盈亏平衡检查：</strong>{' '}
                            {scenarioResult.breakeven?.feasible
                              ? `盈亏平衡销量 ${fmtInt(scenarioResult.breakeven.breakeven_units)} 件（对应收入 ${fmtMoney(scenarioResult.breakeven.breakeven_revenue)}）`
                              : scenarioResult.breakeven?.reason}
                          </div>
                          <ul style={{ fontSize: 11, color: '#647486', paddingLeft: 18 }}>
                            {(scenarioResult.limitations || []).map((l: string, i: number) => (
                              <li key={i}>{l}</li>
                            ))}
                          </ul>
                        </>
                      ) : (
                        <div style={{ fontSize: 12, color: '#78520d', padding: 14, background: '#fff8e1', borderRadius: 8 }}>
                          {scenarioResult?.error || '正在读取当前范围冻结基准实绩...'}
                        </div>
                      )}
                    </div>
                  </div>
                </div>
              )}

              {/* TAB 7: CATALOG & METRICS */}
              {tab === 'catalog' && (
                <div style={{ display: 'grid', gap: 14 }}>
                  <div className="card">
                    <h2>快照审计与指标注册表（{snapshot?.id}）</h2>
                    <p style={{ fontSize: 12, color: '#647486' }}>
                      Schema Hash: <code>{snapshot?.schema_hash?.slice(0, 16)}</code> · Content Hash: <code>{snapshot?.content_hash?.slice(0, 16)}</code> · 模式: <code>{snapshot?.dataset_mode}</code>
                    </p>
                    <div className="table-wrap">
                      <table className="data-table">
                        <thead>
                          <tr>
                            <th>指标 ID</th>
                            <th>显示名</th>
                            <th>版本</th>
                            <th>状态</th>
                            <th>可执行</th>
                            <th>聚合方式</th>
                            <th>定义</th>
                          </tr>
                        </thead>
                        <tbody>
                          {(metricsQ.data?.candidates || []).map((m: any) => (
                            <tr key={m.id}>
                              <td><code>{m.id}</code></td>
                              <td>{m.display_name}</td>
                              <td>{m.version}</td>
                              <td><span className={`tag ${m.status === 'published' ? 'pass' : 'warn'}`}>{m.status}</span></td>
                              <td>{m.executable ? '是' : `阻断 (${(m.missing_requirements || []).join(', ')})`}</td>
                              <td>{m.aggregation}</td>
                              <td>{m.definition}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>
                </div>
              )}

              <EvidenceDrawer
                open={evidenceOpen}
                onToggle={setEvidenceOpen}
                result={evidenceResult}
                chart={evidenceChart}
                metricsMap={metricsMap}
                snapshot={snapshot}
              />
            </main>

            {assistantOpen && (
              <AssistantPanel
                running={agentRunning}
                activeRun={activeRun}
                steps={runSteps}
                branches={branches}
                currentBranch={branchId}
                contextRevision={contextRevision}
                scopeSummary={scopeText}
                claimsStale={claimsStale}
                onAsk={askAgent}
                onCancel={cancelAgent}
                onCreateBranch={handleCreateBranch}
                onSwitchBranch={(b) => setBranchId(b)}
                onPinChart={async (ch) => {
                  const res = (activeRun?.results || []).find((r: any) => r.result_id === ch.result_id)
                  if (!res) {
                    notify('未找到该图表对应的查询结果，无法固定到看板')
                    return
                  }
                  const nextPinned = [...pinnedCharts.filter((x) => x.spec.chart_id !== ch.chart_id), { spec: ch, result: res }]
                  try {
                    await persistDashboardCards(trendSpec, contribSpec, nextPinned)
                    setPinnedCharts(nextPinned)
                    setTab('overview')
                    notify(`已将图表“${ch.style?.title}”固定到经营总览看板并持久化保存`)
                  } catch (err: any) {
                    notify(`固定图表持久化失败：${err.message}`)
                  }
                }}
              />
            )}
          </div>
        </div>
      </div>

      {/* Chart Editor Modal */}
      {editingTarget && (
        <div className="modal-backdrop" onClick={() => setEditingTarget(null)}>
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <h3>编辑结构化图表配置（ChartSpec）</h3>
            <p style={{ fontSize: 12, color: '#647486', margin: 0 }}>
              仅修改标题、图表类型或配色时复用原结果（不重查）；更改指标或分组将生成新 QuerySpec 并使旧解释失效。不允许直接覆盖计算结果。
            </p>
            <label>标题</label>
            <input value={editTitle} onChange={(e) => setEditTitle(e.target.value)} />
            <label>图表类型</label>
            <select value={editType} onChange={(e) => setEditType(e.target.value as any)}>
              <option value="line">折线图 (line)</option>
              <option value="bar">柱状图 (bar)</option>
              <option value="stacked_bar">堆积柱图 (stacked_bar)</option>
              <option value="waterfall">瀑布图 (waterfall)</option>
              <option value="table">数据表 (table)</option>
            </select>
            <label>主颜色</label>
            <select value={editColor} onChange={(e) => setEditColor(e.target.value)}>
              <option value="#087e8b">青蓝 (#087e8b)</option>
              <option value="#162c40">深海蓝 (#162c40)</option>
              <option value="#e07a5f">暖陶红 (#e07a5f)</option>
              <option value="#3d5a80">钢青 (#3d5a80)</option>
            </select>
            <label>主指标（更改会重新查询）</label>
            <select value={editMetric} onChange={(e) => setEditMetric(e.target.value)}>
              {(metricsQ.data?.candidates || [])
                .filter((m: any) => m.executable && m.fact === 'sales')
                .map((m: any) => (
                  <option key={m.id} value={m.id}>
                    {m.display_name} ({m.id})
                  </option>
                ))}
            </select>
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, marginTop: 18 }}>
              <button type="button" onClick={() => setEditingTarget(null)}>
                取消
              </button>
              <button type="button" className="primary" onClick={saveChartEdit}>
                应用并保存版本
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Export Manifest Modal */}
      {exportModal && (
        <div className="modal-backdrop" onClick={() => setExportModal(null)}>
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <h3>展示文件与离线分析包已生成</h3>
            <p style={{ fontSize: 12, color: '#647486' }}>
              导出 ID: <code>{exportModal.export_id}</code> · 内容哈希: <code>{exportModal.content_hash?.slice(0, 16)}</code>
              <br />
              数据模式: <strong>{exportModal.dataset_mode}</strong> · 离线 HTML 零外网请求 · 常用 PPT 图为原生可编辑图表
            </p>
            <div style={{ display: 'grid', gap: 8, marginTop: 12 }}>
              {Object.keys(exportModal.files || {}).map((fmt) => (
                <a
                  key={fmt}
                  href={`/exports/${encodeURIComponent(exportModal.export_id)}/download/${encodeURIComponent(fmt)}`}
                  target="_blank"
                  rel="noreferrer"
                  style={{
                    display: 'block',
                    padding: '8px 12px',
                    border: '1px solid #dfe6ee',
                    borderRadius: 7,
                    textDecoration: 'none',
                    color: '#087e8b',
                    fontWeight: 600,
                    fontSize: 13,
                  }}
                >
                  下载 {fmt.toUpperCase()} 文件 ↗
                </a>
              ))}
            </div>
            <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: 16 }}>
              <button type="button" className="primary" onClick={() => setExportModal(null)}>
                完成
              </button>
            </div>
          </div>
        </div>
      )}

      {toastMsg && <div className="toast">{toastMsg}</div>}
    </>
  )
}
