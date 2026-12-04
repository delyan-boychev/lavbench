import React from 'react';
import WindowBadge from '../ui/WindowBadge';
import { useTranslation } from 'react-i18next';
import { formatDateTime } from '../../utils/formatDate';
import { Calendar, Clock } from 'lucide-react';

function StatCard({ label, value, accent = undefined }) {
  return (
    <div
      style={{
        background: 'var(--bg-elevated)',
        border: '1px solid var(--border)',
        borderRadius: 'var(--radius-md)',
        padding: '12px 16px',
      }}
    >
      <div
        style={{
          fontSize: '0.7rem',
          color: 'var(--text-muted)',
          fontWeight: 600,
          marginBottom: 4,
          textTransform: 'uppercase',
          letterSpacing: '0.05em',
        }}
      >
        {label}
      </div>
      <div style={{ fontSize: '0.9rem', fontWeight: 600, color: accent || 'var(--text-primary)' }}>
        {value}
      </div>
    </div>
  );
}

export default function ChallengeOverview({ challenge }) {
  const { t } = useTranslation();
  if (!challenge) return null;
  // The server's window: the current stage's for a competitor, so the competition end
  // the students never need stays off their screen
  const window = challenge.window;

  return (
    <div className="surface" style={{ padding: '24px 28px' }}>
      <div
        style={{
          display: 'flex',
          flexWrap: 'wrap',
          justifyContent: 'space-between',
          alignItems: 'flex-start',
          gap: 12,
          marginBottom: 12,
        }}
      >
        <h1 style={{ fontSize: '1.3rem', fontWeight: 700, color: 'var(--text-primary)' }}>
          {challenge.title}
        </h1>
        <WindowBadge window={window} />
      </div>

      {challenge.description && (
        <p
          style={{
            fontSize: '0.875rem',
            color: 'var(--text-secondary)',
            marginBottom: 18,
            lineHeight: 1.65,
          }}
        >
          {challenge.description}
        </p>
      )}

      <div
        style={{
          display: 'flex',
          flexWrap: 'wrap',
          gap: 20,
          marginBottom: 20,
          fontSize: '0.8125rem',
          color: 'var(--text-secondary)',
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
          <Calendar size={14} />
          <span>
            <strong>{t('challenge.start')}</strong>{' '}
            {formatDateTime(window?.opens_at, challenge.timezone)}
          </span>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
          <Clock size={14} />
          <span>
            <strong>{t('challenge.end')}</strong>{' '}
            {formatDateTime(window?.ends_at, challenge.timezone)}
          </span>
        </div>
      </div>

      <div
        style={{
          display: 'grid',
          gridTemplateColumns: 'repeat(auto-fit, minmax(130px, 1fr))',
          gap: 10,
          paddingTop: 16,
          borderTop: '1px solid var(--border)',
        }}
      >
        <StatCard
          label={t('challenge.daily_limit_label')}
          value={t('challenge.runs_per_task_day', { count: challenge.max_eval_requests })}
        />
        <StatCard
          label={t('challenge.ram_limit_label')}
          value={t('challenge.gb', { count: (challenge.ram_limit_mb / 1024).toFixed(0) })}
        />
        <StatCard
          label={t('challenge.time_limit_label')}
          value={t('challenge.seconds_short', { count: challenge.time_limit_sec })}
        />
        <StatCard
          label={t('challenge.hardware_label')}
          value={challenge.gpu_required ? t('challenge.gpu_cluster') : t('challenge.cpu_only')}
          accent={challenge.gpu_required ? 'var(--accent)' : undefined}
        />
        <StatCard
          label={t('challenge.tasks_label')}
          value={
            challenge.num_tasks !== undefined
              ? challenge.num_tasks
              : challenge.tasks
                ? challenge.tasks.length
                : 0
          }
        />
      </div>

      {challenge.stages?.length > 0 && (
        <div style={{ marginTop: 24, paddingTop: 16, borderTop: '1px solid var(--border)' }}>
          <h2
            style={{
              fontSize: '0.85rem',
              fontWeight: 700,
              color: 'var(--text-muted)',
              textTransform: 'uppercase',
              letterSpacing: '0.06em',
              marginBottom: 12,
            }}
          >
            {t('challenge.competition_stages')}
          </h2>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            {[...challenge.stages]
              .sort((a, b) => a.stage_number - b.stage_number)
              .map((st) => {
                return (
                  <div
                    key={st.id}
                    style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      alignItems: 'center',
                      background: 'var(--bg-elevated)',
                      border: '1px solid var(--border)',
                      borderRadius: 'var(--radius-md)',
                      padding: '10px 14px',
                      fontSize: '0.8rem',
                    }}
                  >
                    <div style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
                      <span style={{ fontWeight: 600, color: 'var(--text-primary)' }}>
                        {t('challenge.stage_title', { number: st.stage_number, title: st.title })}
                      </span>
                      <span style={{ fontSize: '0.75rem', color: 'var(--text-secondary)' }}>
                        {t('challenge.stage_time_range', {
                          start: formatDateTime(st.start_time, challenge.timezone),
                          end: formatDateTime(st.end_time, challenge.timezone),
                        })}
                      </span>
                    </div>
                    <WindowBadge window={st.window} />
                  </div>
                );
              })}
          </div>
        </div>
      )}
    </div>
  );
}
