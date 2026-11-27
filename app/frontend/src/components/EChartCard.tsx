import { useEffect, useRef, useState } from 'react'
import * as echarts from 'echarts'
import type { AnalysisResult, ChartSpec } from '../lib/api'

interface Props {
  spec: ChartSpec
  result: AnalysisResult | null
  loading?: boolean
  error?: string | null
  onSelectEvidence?: (result: AnalysisResult, spec: ChartSpec) => void
  onFilterValue?: (dimension: string, value: string) => void
  onDrillValue?: (dimension: string, value: string) => void
  onAskAgent?: (prompt: string) => void
  onEditClick?: (spec: ChartSpec) => void
  canUndo?: boolean
  onUndo?: () => void
  footerNote?: string
}

export function EChartCard({
  spec,
  result,
  loading,
  error,
  onSelectEvidence,
  onFilterValue,
  onDrillValue,
  onAskAgent,
  onEditClick,
  canUndo,
  onUndo,
  footerNote,
}: Props) {
  const chartDivRef = useRef<HTMLDivElement | null>(null)
  const chartInstRef = useRef<echarts.ECharts | null>(null)
  const [clickedItem, setClickedItem] = useState<{ dim: string; value: string } | null>(null)
  const [hiddenLegend, setHiddenLegend] = useState<string[]>([])

  useEffect(() => {
    if (!chartDivRef.current || spec.type === 'table' || !result || result.status !== 'ok') {
      return
    }
    if (!chartInstRef.current) {
      chartInstRef.current = echarts.init(chartDivRef.current)
    }
    const inst = chartInstRef.current
    const rows = result.rows_preview || []
    const xCol = spec.encoding.x || result.columns[0]
    const yCol = spec.encoding.y || result.columns[1]
    const y2Col = spec.encoding.y_secondary
    const xData = rows.map((r) => String(r[xCol] ?? '未归属'))

    let option: echarts.EChartsOption
    if (spec.type === 'heatmap') {
      const xs = [...new Set(rows.map((r) => String(r[xCol])))]
      const ys = [...new Set(rows.map((r) => String(r[yCol])))]
      const valCol = spec.encoding.series || result.columns[2]
      const data = rows.map((r) => [xs.indexOf(String(r[xCol])), ys.indexOf(String(r[yCol])), Number(r[valCol] ?? 0)])
      const vals = data.map((d) => d[2])
      option = {
        tooltip: { position: 'top' },
        grid: { left: 72, right: 24, top: 24, bottom: 52 },
        xAxis: { type: 'category', data: xs, splitArea: { show: true } },
        yAxis: { type: 'category', data: ys, splitArea: { show: true } },
        visualMap: {
          min: Math.min(...vals, 0),
          max: Math.max(...vals, 1),
          calculable: true,
          orient: 'horizontal',
          left: 'center',
          bottom: 0,
          inRange: { color: ['#e07a5f', '#f4f1de', '#087e8b'] },
        },
        series: [{ name: valCol, type: 'heatmap', data, label: { show: true, fontSize: 10 } }],
      }
    } else if (spec.type === 'waterfall') {
      const yVals = rows.map((r) => Number(r[yCol] ?? 0))
      option = {
        tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
        grid: { left: 68, right: 20, top: 26, bottom: 58 },
        xAxis: { type: 'category', data: xData, axisLabel: { rotate: xData.length > 5 ? 20 : 0, fontSize: 11 } },
        yAxis: { type: 'value' },
        series: [
          {
            name: yCol,
            type: 'bar',
            data: yVals.map((v) => ({
              value: Number(v.toFixed(2)),
              itemStyle: { color: v < 0 ? '#d9534f' : '#087e8b', borderRadius: [4, 4, 0, 0] },
            })),
            label: { show: spec.style.show_data_labels, position: 'top' },
          },
        ],
      }
    } else {
      const series: echarts.SeriesOption[] = [
        {
          name: yCol,
          type: spec.type === 'line' ? 'line' : spec.type === 'scatter' ? 'scatter' : 'bar',
          smooth: spec.type === 'line',
          stack: spec.type === 'stacked_bar' ? 'total' : undefined,
          data: rows.map((r) => {
            const v = Number(r[yCol] ?? 0)
            if (spec.type === 'bar' && v < 0) {
              return { value: Number(v.toFixed(2)), itemStyle: { color: '#d9534f' } }
            }
            return Number(v.toFixed(2))
          }),
          itemStyle: { color: spec.style.colors[0] || '#087e8b' },
          label: { show: spec.style.show_data_labels, position: 'top', fontSize: 10 },
        },
      ]
      if (y2Col && rows.some((r) => y2Col in r)) {
        series.push({
          name: y2Col,
          type: spec.type === 'line' ? 'line' : 'bar',
          smooth: spec.type === 'line',
          stack: spec.type === 'stacked_bar' ? 'total' : undefined,
          data: rows.map((r) => Number(Number(r[y2Col] ?? 0).toFixed(2))),
          itemStyle: { color: spec.style.colors[1] || '#162c40' },
        })
      }
      option = {
        color: spec.style.colors,
        tooltip: { trigger: 'axis' },
        legend: spec.style.legend ? { top: 0, textStyle: { fontSize: 11 } } : { show: false },
        grid: { left: 68, right: 20, top: spec.style.legend ? 32 : 16, bottom: 54 },
        xAxis: { type: 'category', data: xData, axisLabel: { rotate: xData.length > 6 ? 22 : 0, fontSize: 11 } },
        yAxis: { type: 'value' },
        series,
      }
    }

    inst.setOption(option, true)
    inst.off('click')
    inst.on('click', (params: any) => {
      if (params?.name && spec.query.group_by?.[0]) {
        setClickedItem({ dim: spec.query.group_by[0], value: String(params.name) })
      }
    })
    inst.off('legendselectchanged')
    inst.on('legendselectchanged', (params: any) => {
      const hidden = Object.entries(params.selected || {})
        .filter(([, visible]) => !visible)
        .map(([k]) => k)
      setHiddenLegend(hidden)
    })

    const onResize = () => inst.resize()
    window.addEventListener('resize', onResize)
    return () => {
      window.removeEventListener('resize', onResize)
    }
  }, [spec, result])

  useEffect(() => {
    return () => {
      chartInstRef.current?.dispose()
      chartInstRef.current = null
    }
  }, [])

  return (
    <div className="card">
      <div className="card-head">
        <div>
          <h2>
            {spec.style.title} <span style={{ fontSize: 11, color: '#647486', fontWeight: 400 }}>v{spec.revision}</span>
          </h2>
          {spec.style.subtitle && <div style={{ fontSize: 11, color: '#647486' }}>{spec.style.subtitle}</div>}
        </div>
        <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
          {canUndo && onUndo && (
            <button type="button" className="small" onClick={onUndo}>
              撤销编辑
            </button>
          )}
          {onEditClick && (
            <button type="button" className="small" onClick={() => onEditClick(spec)}>
              编辑图表
            </button>
          )}
          {result && onSelectEvidence && (
            <button type="button" className="small" onClick={() => onSelectEvidence(result, spec)}>
              口径与证据
            </button>
          )}
        </div>
      </div>

      {hiddenLegend.length > 0 && (
        <div style={{ fontSize: 11, color: '#78520d', background: '#fff8e1', padding: '4px 8px', borderRadius: 5, marginBottom: 8 }}>
          图例显隐提示：已仅在视觉上隐藏系列 [{hiddenLegend.join(', ')}]，不改变底层数据筛选范围。
        </div>
      )}

      {loading && <div className="chart-container" style={{ display: 'grid', placeItems: 'center', color: '#647486' }}>正在执行受约束查询...</div>}

      {!loading && error && (
        <div style={{ padding: 16, background: '#fff5f5', border: '1px solid #f5c2c2', borderRadius: 7, fontSize: 12, color: '#9b1c1c' }}>
          <strong>查询已阻断或受限：</strong> {error}
        </div>
      )}

      {!loading && !error && result && result.status !== 'ok' && (
        <div style={{ padding: 16, background: '#fff8e6', border: '1px solid #f0d799', borderRadius: 7, fontSize: 12, color: '#78520d' }}>
          <strong>当前无法计算（{result.status}）：</strong> {result.blocked_reason}
          {result.suggested_alternatives?.length > 0 && (
            <div style={{ marginTop: 6 }}>替代建议：{result.suggested_alternatives.join('；')}</div>
          )}
        </div>
      )}

      {!loading && !error && result && result.status === 'ok' && spec.type === 'table' && (
        <div className="table-wrap" style={{ maxHeight: 270 }}>
          <table className="data-table">
            <thead>
              <tr>
                {result.columns.map((c) => (
                  <th key={c}>{c}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {result.rows_preview.slice(0, 30).map((row, i) => (
                <tr key={i}>
                  {result.columns.map((c) => (
                    <td key={c}>{typeof row[c] === 'number' ? Number(row[c]).toLocaleString('en-US', { maximumFractionDigits: 2 }) : String(row[c] ?? '—')}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {!loading && !error && result && result.status === 'ok' && spec.type !== 'table' && (
        <div ref={chartDivRef} className="chart-container" />
      )}

      {clickedItem && (
        <div className="click-menu">
          <span>
            已选中 <strong>{clickedItem.dim} = {clickedItem.value}</strong>：
          </span>
          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
            {onFilterValue && (
              <button
                type="button"
                className="small"
                onClick={() => {
                  onFilterValue(clickedItem.dim, clickedItem.value)
                  setClickedItem(null)
                }}
              >
                筛选当前页
              </button>
            )}
            {onDrillValue && (
              <button
                type="button"
                className="small"
                onClick={() => {
                  onDrillValue(clickedItem.dim, clickedItem.value)
                  setClickedItem(null)
                }}
              >
                下钻下一层
              </button>
            )}
            {onAskAgent && (
              <button
                type="button"
                className="small primary"
                onClick={() => {
                  onAskAgent(`针对 ${clickedItem.dim}=${clickedItem.value}，为什么发生变化？请定位主要门店/单品并做量价成本拆解`)
                  setClickedItem(null)
                }}
              >
                让 Agent 分析这一项
              </button>
            )}
            <button type="button" className="small" onClick={() => setClickedItem(null)}>
              关闭
            </button>
          </div>
        </div>
      )}

      {result?.coverage_warnings?.length ? (
        <div style={{ fontSize: 11, color: '#78520d', marginTop: 8 }}>
          ⚠ {result.coverage_warnings.join(' | ')}
        </div>
      ) : null}

      <div className="kpi-note" style={{ marginTop: 8, display: 'flex', justifyContent: 'space-between', flexWrap: 'wrap' }}>
        <span>{footerNote || '同一 QuerySpec 驱动图表、诊断解释与离线导出。'}</span>
        {result && (
          <span>
            结果 <code>{result.result_id}</code> · {result.row_count} 行 · {result.cache_hit ? '缓存命中' : `${result.duration_ms}ms`}
          </span>
        )}
      </div>
    </div>
  )
}
