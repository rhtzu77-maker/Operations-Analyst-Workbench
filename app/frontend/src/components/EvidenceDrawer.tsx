import type { AnalysisResult, ChartSpec } from '../lib/api'

interface Props {
  open: boolean
  onToggle: (open: boolean) => void
  result: AnalysisResult | null
  chart: ChartSpec | null
  metricsMap: Record<string, any>
  snapshot: any
}

export function EvidenceDrawer({ open, onToggle, result, chart, metricsMap, snapshot }: Props) {
  return (
    <details
      className="evidence-drawer"
      open={open}
      onToggle={(e) => onToggle((e.target as HTMLDetailsElement).open)}
    >
      <summary>
        口径、查询与证据抽屉 {result ? `· 当前结果 ${result.result_id} (${result.snapshot_id})` : '· 点击任意卡片的“口径与证据”查看详情'}
      </summary>
      <div style={{ marginTop: 12 }}>
        {!result ? (
          <p style={{ fontSize: 12, color: '#647486' }}>尚未选中具体卡片结果。打开后将显示对应 MetricSpec、QuerySpec、编译 SQL、校验结果与原始数据预览。</p>
        ) : (
          <div style={{ display: 'grid', gap: 12 }}>
            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center', fontSize: 12 }}>
              <span className={`tag ${result.validation.numeric === 'pass' ? 'pass' : 'fail'}`}>
                数值复算: {result.validation.numeric}
              </span>
              <span className={`tag ${result.validation.data_integrity === 'pass' ? 'pass' : 'fail'}`}>
                数据完整性: {result.validation.data_integrity}
              </span>
              <span className="tag warn">数据模式: {result.dataset_mode}</span>
              <span className="tag">QueryHash: {result.query_hash.slice(0, 14)}</span>
              {snapshot && <span style={{ color: '#647486' }}>快照时间范围: {snapshot.coverage?.min_date} ~ {snapshot.coverage?.max_date}</span>}
            </div>

            {chart && (
              <div>
                <strong style={{ fontSize: 12 }}>涉及指标定义（MetricSpec）</strong>
                <div className="table-wrap" style={{ marginTop: 6 }}>
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>指标 ID</th>
                        <th>名称</th>
                        <th>版本</th>
                        <th>状态</th>
                        <th>定义</th>
                      </tr>
                    </thead>
                    <tbody>
                      {chart.query.metrics.map((mid) => {
                        const m = metricsMap[mid]
                        return (
                          <tr key={mid}>
                            <td><code>{mid}</code></td>
                            <td>{m?.display_name || mid}</td>
                            <td>{result.metric_versions[mid] || m?.version || '—'}</td>
                            <td>{m?.status || '—'}</td>
                            <td>{m?.definition || '—'}</td>
                          </tr>
                        )
                      })}
                    </tbody>
                  </table>
                </div>
              </div>
            )}

            {result.compiled_sql && (
              <div>
                <strong style={{ fontSize: 12 }}>受约束编译 SQL（只读 DuckDB 沙箱执行）</strong>
                <pre className="sql-box" style={{ marginTop: 6 }}>{result.compiled_sql}</pre>
              </div>
            )}

            <div>
              <strong style={{ fontSize: 12 }}>结果表预览（共 {result.row_count} 行）</strong>
              <div className="table-wrap" style={{ maxHeight: 220, marginTop: 6 }}>
                <table className="data-table">
                  <thead>
                    <tr>
                      {result.columns.map((c) => (
                        <th key={c}>{c}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {result.rows_preview.slice(0, 15).map((row, idx) => (
                      <tr key={idx}>
                        {result.columns.map((c) => (
                          <td key={c}>{typeof row[c] === 'number' ? Number(row[c]).toLocaleString('en-US', { maximumFractionDigits: 4 }) : String(row[c] ?? '—')}</td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          </div>
        )}
      </div>
    </details>
  )
}
