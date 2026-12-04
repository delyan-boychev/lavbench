import React from 'react';
import { useTranslation } from 'react-i18next';

// Solid fills stay readable on the selected tab's indigo and on the card, in both themes
const COUNT_TONES = {
  error: 'bg-rose-600 text-white border-rose-700',
  warning: 'bg-amber-400 text-amber-950 border-amber-500',
};

/**
 * @param {{
 *   adminSubTab: string,
 *   onSelectTab: (tab: string) => void,
 *   currentUser: { role: string },
 *   statusAlerts?: { count: number, severity: 'error' | 'warning' | null },
 * }} props
 */
export default function SidebarNav({ adminSubTab, onSelectTab, currentUser, statusAlerts }) {
  const { t } = useTranslation();
  const isAdmin = currentUser.role === 'admin';
  const isAdminOrJury = isAdmin || currentUser.role === 'jury';

  const tabs = [
    { id: 'competition-mgmt', label: t('admin.manage_competitions'), show: isAdminOrJury },
    { id: 'challenge-config', label: t('admin.create_competition'), show: isAdmin },
    { id: 'competitor-reg', label: t('admin.competitor_registrations'), show: true },
    { id: 'backups', label: t('admin.database_backup'), show: isAdmin },
    { id: 'user-management', label: t('admin.user_management'), show: isAdmin },
    { id: 'audit-logs', label: t('admin.audit_logs') || 'Audit Logs', show: isAdmin },
    { id: 'system-status', label: t('admin.system_status'), show: isAdminOrJury },
    { id: 'submission-queue', label: t('admin.submission_queue.title'), show: isAdminOrJury },
  ];

  return (
    <div className="admin-card p-5 flex flex-col gap-1.5">
      <h2 className="text-xs font-extrabold uppercase text-slate-400 tracking-wider mb-3 px-2">
        {t('admin.jury_control_hub')}
      </h2>
      {tabs
        .filter((tab) => tab.show)
        .map((tab) => (
          <button
            key={tab.id}
            type="button"
            onClick={() => onSelectTab(tab.id)}
            aria-current={adminSubTab === tab.id ? 'page' : undefined}
            className={`text-left px-4 py-2.5 rounded-lg text-xs font-bold transition-all duration-200 cursor-pointer ${
              adminSubTab === tab.id
                ? 'bg-indigo-600 text-white shadow-md'
                : 'text-slate-300 hover:bg-slate-800'
            }`}
          >
            {tab.label}
            {tab.id === 'system-status' && statusAlerts?.count > 0 && (
              <span
                className={`ml-2 px-1.5 py-0.5 rounded-full border text-[10px] font-bold tabular-nums ${COUNT_TONES[statusAlerts.severity]}`}
                aria-label={t('status.alert_count', { count: statusAlerts.count })}
              >
                {statusAlerts.count}
              </span>
            )}
          </button>
        ))}
    </div>
  );
}
