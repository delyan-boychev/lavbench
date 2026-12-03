import React from 'react';
import { useTranslation } from 'react-i18next';
import Badge from '../../ui/Badge';

const COMPONENTS = ['api', 'scoring', 'workspaces'];

/**
 * One card per component: what students feel, with the reasons behind a status that is not operational.
 * @param {{
 *   components: Record<string, string | null>,
 *   reasons: Record<string, string[]>,
 * }} props
 */
export default function ComponentCards({ components, reasons }) {
  const { t } = useTranslation();
  const shown = COMPONENTS.filter((name) => components[name] != null);

  return (
    <section aria-labelledby="status-components-heading" className="flex flex-col gap-3">
      <h3 id="status-components-heading" className="text-sm font-bold text-white px-1">
        {t('status.components.heading')}
      </h3>
      <ul className="grid grid-cols-1 md:grid-cols-3 gap-4">
        {shown.map((name) => (
          <li key={name} className="admin-card p-4 flex flex-col gap-2">
            <h4 className="text-xs font-bold uppercase tracking-wider text-slate-400">
              {t(`status.components.${name}`)}
            </h4>
            <span>
              <Badge status={components[name]} />
            </span>
            {(reasons[name] || []).length > 0 && (
              <ul className="text-[11px] text-slate-400 flex flex-col gap-0.5">
                {reasons[name].map((reason) => (
                  <li key={reason}>{t(`status.reason.${reason}`, reason)}</li>
                ))}
              </ul>
            )}
          </li>
        ))}
      </ul>
      {components.workspaces == null && (
        <p className="text-xs text-slate-500 px-1">{t('status.components.workspaces_off')}</p>
      )}
    </section>
  );
}
