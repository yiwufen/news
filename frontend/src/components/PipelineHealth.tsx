import { useEffect, useState } from 'react'
import { Alert, Space, Tag, Typography } from 'antd'
import { fetchPipelineStatus } from '../api/processing'
import type { PipelineStatus } from '../api/types'

const guidance: Record<string, string> = {
  tripped: 'Processing halted. Repair the dependency, then restart knowledge-ingestion and verify document progress.',
  stalled: 'No recent success with pending work. Check the processing log and provider limits.',
  stale: 'Heartbeat overdue. Check the ingestion worker and shared database.',
  detection_unavailable: 'Cannot verify the worker. Check Docker access and container inspection.',
  unknown_success: 'Check invalid success timestamps in the processing log.',
  index: 'Check the embedding model and index. Document success does not guarantee vector coverage.',
  coverage_unavailable: 'Vector coverage unknown. Check the knowledge database and index mount.',
  stopped: 'No worker detected. Check knowledge-ingestion and process detection.',
  heartbeat_unavailable: 'Heartbeat unavailable. Check the worker version and shared database.',
  metrics_unavailable: 'Document counts unavailable. Check the shared database and schema.',
  llm: 'Check the offline LLM settings and provider availability.',
  embedding: 'Check the embedding settings and provider availability.',
  unknown_age: 'Check missing article ingestion times.',
  fail_fast: 'Repeated enhancement failures. Check credentials and quota.',
  backlog_growing: 'Backlog grew for three consecutive runs. Check capacity and errors.',
}

const date = (value?: string | null) => value ? new Date(value).toLocaleString() : 'Unknown'

function age(seconds: number | null | undefined) {
  if (seconds == null) return '—'
  if (seconds < 60) return '<1 min'
  return seconds < 3600 ? Math.floor(seconds / 60) + ' min' : Math.floor(seconds / 3600) + ' h'
}

export default function PipelineHealth() {
  const [pipeline, setPipeline] = useState<PipelineStatus | null>()
  useEffect(() => {
    let active = true
    const load = async () => {
      const result = await fetchPipelineStatus().catch(() => null)
      if (active) setPipeline(result)
    }
    load()
    const timer = window.setInterval(load, 60000)
    return () => { active = false; window.clearInterval(timer) }
  }, [])

  if (pipeline === undefined) return null
  if (!pipeline) return <Alert type="warning" showIcon message="Pipeline status unavailable. Check Admin connectivity." style={{ marginBottom: 16 }} />

  const { offline, fetch, mode } = pipeline
  const breaker = offline.circuit_breaker
  const alerts = offline.alerts ?? ['heartbeat_unavailable']
  const observations = Object.entries(offline.dependencies ?? {})
  return (
    <Alert
      style={{ marginBottom: 16 }}
      type={offline.severity ?? 'warning'}
      showIcon
      message={
        <Space wrap>
          <Typography.Text strong>Offline pipeline · {offline.state?.replace(/_/g, ' ') ?? 'unknown'}</Typography.Text>
          <Tag>Worker {offline.detection_available === false ? 'unknown' : offline.running ? 'running' : 'stopped'}</Tag>
          <Tag>Fetch {fetch.detection_available === false ? 'unknown' : fetch.running ? 'running' : 'stopped'}</Tag>
          <Typography.Text type="secondary">{mode}</Typography.Text>
        </Space>
      }
      description={
        <Space direction="vertical" size={6}>
          {alerts.filter(key => guidance[key] && !(key === 'fail_fast' && breaker?.tripped)
            && !['auth_401', 'auth_403', 'quota_429'].includes(offline.dependencies?.[key]?.status ?? ''))
            .map(key => <Typography.Text strong key={key}>{guidance[key]}</Typography.Text>)}
          <Space wrap size="large">
            <span>Backlog <b>{offline.backlog?.toLocaleString() ?? 'Unknown'}</b></span>
            <span>Oldest pending <b>{age(offline.oldest_pending_age)}</b></span>
            <span>Last success <b>{date(offline.last_success_at)}</b></span>
            <span>Units/run <b>{offline.units_per_run ?? '—'}</b> ({offline.recent_runs?.length ?? 0} runs)</span>
          </Space>
          <Space wrap size="large">
            <span>Heartbeat {date(offline.heartbeat_at)}</span>
            <span>Breaker {breaker ? (breaker.tripped ? 'tripped' : 'closed') : 'unknown'}</span>
            {!!breaker?.consecutive_failures && <span>{breaker.consecutive_failures} consecutive failures · {breaker.last_reason}</span>}
          </Space>
          <Space wrap>
            <Typography.Text type="secondary">Last observed</Typography.Text>
            {(['llm', 'embedding', 'index'] as const).map(role => {
              const obs = offline.dependencies?.[role]
              if (role === 'index' && !obs) return null
              return (
                <Tag key={role} color={obs && obs.status !== 'ok' ? 'red' : 'default'}>
                  {role === 'llm' ? 'LLM' : role === 'index' ? 'Vector index' : 'Embedding'} · {obs ? obs.status + ' · ' + date(obs.observed_at) : 'unknown'}
                </Tag>
              )
            })}
          </Space>
          {offline.vector_coverage && (
            <span>Vector coverage <b>{offline.vector_coverage.state}</b>
              {offline.vector_coverage.missing_units != null && ` · ${offline.vector_coverage.missing_units.toLocaleString()} missing unit${offline.vector_coverage.missing_units === 1 ? "" : "s"}`}
            </span>
          )}
          {offline.vector_coverage?.state === 'incomplete' &&
            'After verifying the model and backup, authorize knowledge-cli index-vectors to backfill missing units.'}
          {(offline.vector_coverage?.state === 'unverified' || offline.dependencies?.index?.status === 'rebuild_required') &&
            'Confirm the configured embedding space before running knowledge-cli index-vectors --rebuild.'}
          {observations.some(([, obs]) => obs.status.startsWith('auth_')) && 'Check the affected provider’s key and endpoint.'}
          {observations.some(([, obs]) => obs.status === 'quota_429') && 'Check provider quota and rate limits.'}
        </Space>
      }
    />
  )
}
