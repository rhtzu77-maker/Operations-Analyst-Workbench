import { useState } from 'react'
import type { Claim } from '../lib/api'

interface Props {
  running: boolean
  activeRun: any
  steps: { step: string; status: string; message: string }[]
  branches: { branch_id: string; parent_branch_id?: string | null; context_revision: number }[]
  currentBranch: string
  contextRevision: number
  scopeSummary: string
  claimsStale: boolean
  onAsk: (question: string) => void
  onCancel: () => void
  onCreateBranch: () => void
  onSwitchBranch: (branchId: string) => void
  onPinChart?: (chart: any) => void
}

const PRESETS = [
  '本季度收入增长，为什么毛利目标没完成？',
  '哪些门店和商品贡献了主要变化？',
  '再只看线上渠道，按子类下钻',
  '如果降低单位成本 5%，毛利目标缺口能补多少？',
]

export function AssistantPanel({
  running,
  activeRun,
  steps,
  branches,
  currentBranch,
  contextRevision,
  scopeSummary,
  claimsStale,
  onAsk,
  onCancel,
  onCreateBranch,
  onSwitchBranch,
  onPinChart,
}: Props) {
  const [input, setInput] = useState('')

  const submit = () => {
    const q = input.trim()
    if (!q || running) return
    onAsk(q)
    setInput('')
  }

  const claims: Claim[] = activeRun?.claims || []
  const evidenceRefs: any[] = activeRun?.evidence_refs || []
  const proposedCharts: any[] = activeRun?.charts || []
  const narrativeAudit: any = activeRun?.llm_narrative_audit || null
  const [showEvidenceList, setShowEvidenceList] = useState(false)

  const COL_LABELS: Record<string, string> = {
    recognized_revenue: '确认收入',
    gross_profit: '毛利',
    gross_margin: '毛利率',
    gross_profit_target: '毛利目标',
    gross_profit_target_gap: '毛利目标缺口',
    gross_profit_target_attainment: '毛利目标达成率',
    sales_units: '净销量',
    delta_gross_profit: '毛利变动',
    delta_recognized_revenue: '收入变动',
    delta_sales_units: '销量变动',
    inventory_on_hand: '期末现货库存',
    inventory_safety_gap: '安全库存差额',
    online_orders: '在线去重订单数',
    'gross_profit_bridge.total_delta': '量价成本毛利总变动',
    mix_effect: '商品结构贡献 (Shapley Mix)',
    'deltas.gross_profit_delta': '情景毛利变动',
    'target_gap_impact.remaining_gap': '情景剩余目标缺口',
  }

  const formatEvidenceVal = (ev: any) => {
    const raw = ev?.value
    if (raw === null || raw === undefined || raw === '') return '-'
    const n = Number(raw)
    if (Number.isNaN(n)) return String(raw)
    if (ev.unit === 'ratio') return `${(n * 100).toFixed(2)}%`
    if (ev.unit === 'currency' && Math.abs(n) >= 10000) {
      return `${n.toLocaleString('en-US', { maximumFractionDigits: 2 })}（约 ${(n / 10000).toFixed(2)} 万）`
    }
    return n.toLocaleString('en-US', { maximumFractionDigits: 2 })
  }

  return (
    <aside className="assistant">
      <div className="assistant-header">
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
          <h2>诊断助手</h2>
          <span className="tag">rev {contextRevision}</span>
        </div>
        <p style={{ fontSize: 12, color: '#647486', margin: '2px 0 8px' }}>
          围绕当前看板范围选择方法、下钻定位、验证解释并进入情景测算。
        </p>

        <div style={{ display: 'flex', gap: 6, alignItems: 'center', marginBottom: 8, flexWrap: 'wrap' }}>
          <select
            value={currentBranch}
            onChange={(e) => onSwitchBranch(e.target.value)}
            style={{ fontSize: 11, padding: '3px 6px', borderRadius: 5, border: '1px solid #dfe6ee', flex: 1 }}
          >
            {branches.length === 0 ? (
              <option value="main">分支: main</option>
            ) : (
              branches.map((b) => (
                <option key={b.branch_id} value={b.branch_id}>
                  分支: {b.branch_id} (rev {b.context_revision})
                </option>
              ))
            )}
          </select>
          <button type="button" className="small" onClick={onCreateBranch} disabled={running}>
            新建分支
          </button>
        </div>

        <div style={{ fontSize: 11, color: '#087e8b' }}>当前范围：{scopeSummary}</div>
      </div>

      <div className="assistant-scroll">
        <div>
          {PRESETS.map((p) => (
            <button key={p} type="button" className="prompt-btn" disabled={running} onClick={() => onAsk(p)}>
              {p}
            </button>
          ))}
        </div>

      {running && (
        <div style={{ marginTop: 10, padding: 10, background: '#f2f9f9', borderRadius: 7, fontSize: 12 }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
            <strong>正在执行诊断工具链...</strong>
            <button type="button" className="small danger" onClick={onCancel}>
              取消任务
            </button>
          </div>
          {steps.length > 0 && (
            <div className="step-list">
              {steps.map((s, i) => (
                <div key={i} className="step-item">
                  <strong>{s.step}</strong> · <span style={{ color: '#647486' }}>{s.message}</span>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {!running && activeRun && (
        <div style={{ marginTop: 12 }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 6, flexWrap: 'wrap', gap: 4 }}>
            <span className={`tag ${activeRun.status === 'completed' ? 'pass' : activeRun.status === 'blocked' ? 'fail' : 'warn'}`}>
              状态：{activeRun.status}
            </span>
            {activeRun.planner_mode === 'llm_guided' ? (
              <span className="tag pass" title="已接入真实大模型动态规划">
                LLM: {activeRun.llm_usage?.model || 'API'} · {activeRun.llm_usage?.calls || 0}次
              </span>
            ) : (
              <span className="tag" title="离线确定性规则引擎">
                离线规则模式
              </span>
            )}
            {activeRun.bundle_id && (
              <span style={{ fontSize: 11, color: '#647486' }}>包 <code>{activeRun.bundle_id}</code></span>
            )}
          </div>

          {steps.length > 0 && (
            <details style={{ marginBottom: 8, fontSize: 11, color: '#647486' }}>
              <summary style={{ cursor: 'pointer', userSelect: 'none' }}>查看推理过程（{steps.length} 步）</summary>
              <div className="step-list" style={{ marginTop: 4 }}>
                {steps.map((s, i) => (
                  <div key={i} className="step-item">
                    <strong>{s.step}</strong> · <span>{s.message}</span>
                  </div>
                ))}
              </div>
            </details>
          )}

          {claimsStale && (
            <div style={{ fontSize: 11, color: '#9b1c1c', background: '#fde8e8', padding: '6px 8px', borderRadius: 6, marginBottom: 8 }}>
              看板筛选条件已更新，以下历史诊断结论已标记为过期，请重新追问刷新。
            </div>
          )}

          {activeRun.blocked_reason && (
            <div style={{ fontSize: 12, color: '#9b1c1c', background: '#fff5f5', padding: 10, borderRadius: 7, border: '1px solid #f5c2c2', marginBottom: 8 }}>
              {activeRun.blocked_reason}
            </div>
          )}

          {activeRun.summary_markdown && (
            <div
              className={`claim-card ${claimsStale ? 'stale' : ''}`}
              style={{ whiteSpace: 'pre-wrap', background: '#f7fbfc', borderColor: '#cde4e8', lineHeight: 1.55 }}
            >
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 4 }}>
                <span className="tag pass">综合诊断摘要（已核验）</span>
                {evidenceRefs.length > 0 && (
                  <button
                    type="button"
                    className="small"
                    style={{ fontSize: 10, padding: '2px 6px' }}
                    onClick={() => setShowEvidenceList((v) => !v)}
                  >
                    {showEvidenceList ? '收起证据对照' : `展开引用 (${evidenceRefs.length})`}
                  </button>
                )}
              </div>
              {activeRun.summary_markdown}
            </div>
          )}

          {showEvidenceList && evidenceRefs.length > 0 && (
            <div
              style={{
                fontSize: 11,
                background: '#f8fafc',
                border: '1px solid #dfe6ee',
                borderRadius: 6,
                padding: 8,
                marginBottom: 8,
                maxHeight: 200,
                overflowY: 'auto',
              }}
            >
              <div style={{ fontWeight: 600, marginBottom: 4, color: '#162c40' }}>证据编号对照（含万元参考显示）</div>
              {evidenceRefs.map((ev: any) => (
                <div key={ev.evidence_id} style={{ padding: '3px 0', borderBottom: '1px dashed #e5ecf2' }}>
                  <code style={{ color: '#087e8b', fontWeight: 600 }}>[{ev.evidence_id}]</code>{' '}
                  <strong>{formatEvidenceVal(ev)}</strong>
                  <div style={{ color: '#647486', fontSize: 10 }}>
                    {COL_LABELS[ev.column] || ev.column}
                    {ev.row_key && Object.keys(ev.row_key).length > 0 ? ` · ${JSON.stringify(ev.row_key)}` : ''}
                    {ev.calculation_rule ? ` · ${ev.calculation_rule}` : ''}
                  </div>
                </div>
              ))}
            </div>
          )}

          {narrativeAudit && narrativeAudit.attempted && (!narrativeAudit.accepted || (narrativeAudit.outcome && narrativeAudit.outcome !== 'accepted')) && (
            <details style={{ marginBottom: 8, fontSize: 11, color: '#92400e', background: '#fffbeb', padding: '6px 8px', borderRadius: 6, border: '1px solid #fde68a' }}>
              <summary style={{ cursor: 'pointer', userSelect: 'none' }}>
                {narrativeAudit.outcome === 'repaired_deterministic' || narrativeAudit.outcome === 'repaired_via_llm'
                  ? '摘要引用格式已自动定向修复并通过复算（点击查看审计记录）'
                  : narrativeAudit.outcome === 'partial_paragraph_replaced'
                    ? `已保留通过核验的段落，仅替换 ${narrativeAudit.replaced_paragraph_indices?.length || 0} 段问题文本（点击查看详情）`
                    : 'LLM 摘要校验未通过，已回退确定性摘要（点击查看拒绝原因）'}
              </summary>
              <div style={{ marginTop: 4 }}>
                {(narrativeAudit.rejection_reasons || []).map((r: string, idx: number) => (
                  <div key={idx}>• {r}</div>
                ))}
              </div>
            </details>
          )}

          {claims.map((c) => {
            const cls = c.claim_type === 'candidate_explanation' ? 'hyp' : c.claim_type === 'scenario_assumption' ? 'scn' : 'obs'
            const lbl = c.claim_type === 'candidate_explanation' ? '待验证解释' : c.claim_type === 'scenario_assumption' ? '情景假设' : '观察到的变化'
            return (
              <div key={c.claim_id} className={`claim-card ${claimsStale ? 'stale' : ''}`}>
                <div style={{ marginBottom: 4 }}>
                  <span className={`tag ${cls}`}>{lbl}</span>
                  {c.evidence_refs?.map((e) => (
                    <code key={e.evidence_id} style={{ fontSize: 10, color: '#087e8b', marginLeft: 4 }}>
                      [{e.evidence_id}]
                    </code>
                  ))}
                </div>
                <div>{c.text}</div>
              </div>
            )
          })}

          {proposedCharts.length > 0 && onPinChart && (
            <div style={{ marginTop: 8 }}>
              {proposedCharts.slice(0, 2).map((ch) => (
                <button
                  key={ch.chart_id}
                  type="button"
                  className="small"
                  style={{ width: '100%', marginTop: 4 }}
                  onClick={() => onPinChart(ch)}
                >
                  + 固定图表到看板：{ch.style?.title || ch.chart_id}
                </button>
              ))}
            </div>
          )}

          {activeRun.next_questions?.length > 0 && (
            <div style={{ marginTop: 10 }}>
              <div style={{ fontSize: 11, color: '#647486', marginBottom: 4 }}>建议后续追问：</div>
              {activeRun.next_questions.map((nq: string) => (
                <button key={nq} type="button" className="prompt-btn" onClick={() => onAsk(nq)}>
                  ↳ {nq}
                </button>
              ))}
            </div>
          )}
        </div>
      )}

      </div>

      <div className="ask-row">
        <input
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => e.key === 'Enter' && submit()}
          placeholder="追问，如：再只看线上渠道"
          disabled={running}
        />
        <button type="button" className="primary" onClick={submit} disabled={running || !input.trim()}>
          追问
        </button>
      </div>
    </aside>
  )
}
