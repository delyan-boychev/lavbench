import React from 'react';
import { useTranslation } from 'react-i18next';
import QueryErrorState from '../ui/QueryErrorState';

/**
 * The environment sections while nanoColab's catalog cannot be read: nothing can be chosen,
 * and saving keeps the environment as it is.
 * @param {{ catalog: { refetch?: () => void } }} props
 */
export default function CatalogError({ catalog }) {
  const { t } = useTranslation();
  return (
    <section className="border-t border-white/5 pt-6 mt-2" data-testid="catalog-error">
      <QueryErrorState
        message={t('environment.catalog_failed')}
        onRetry={catalog.refetch ? () => catalog.refetch() : null}
        minHeight={0}
      />
    </section>
  );
}
