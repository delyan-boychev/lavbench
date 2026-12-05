import React from 'react';
import { Outlet, Navigate, useLocation } from 'react-router';
import { useTranslation } from 'react-i18next';
import { useAuth } from '../../AuthContext';
import Navbar from './Navbar';
import CompetitionBar from './CompetitionBar';
import LoadingIndicator from '../ui/LoadingIndicator';
import QueryErrorState from '../ui/QueryErrorState';
import ErrorBoundary from '../ErrorBoundary';

export default function ProtectedLayout() {
  const { t } = useTranslation();
  const { currentUser, authLoading, authCheckError, fetchUser } = useAuth();
  const location = useLocation();

  if (authLoading) {
    return (
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          minHeight: '100vh',
          background: 'var(--bg-base)',
        }}
      >
        <LoadingIndicator message={t('common.loading')} />
      </div>
    );
  }

  if (authCheckError) {
    return (
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          minHeight: '100vh',
          padding: 24,
          background: 'var(--bg-base)',
        }}
      >
        <QueryErrorState message={t('api.ERR_AUTH_UNAVAILABLE')} onRetry={fetchUser} />
      </div>
    );
  }

  if (!currentUser) return <Navigate to="/login" replace state={{ from: location }} />;

  return (
    <div
      style={{
        minHeight: '100vh',
        display: 'flex',
        flexDirection: 'column',
        background: 'var(--bg-base)',
      }}
    >
      <Navbar />
      <CompetitionBar />
      <main
        style={{
          flex: 1,
          maxWidth: 1400,
          width: '100%',
          margin: '0 auto',
          padding: '20px 16px',
        }}
      >
        <div key={location.pathname} className="animate-fadein">
          {/* A page crash keeps the navbar usable and resets on navigation */}
          <ErrorBoundary key={location.pathname}>
            <Outlet />
          </ErrorBoundary>
        </div>
      </main>
      <footer
        style={{
          borderTop: '1px solid var(--border)',
          padding: '16px 24px',
          textAlign: 'center',
          fontSize: '0.75rem',
          color: 'var(--text-muted)',
          background: 'var(--bg-surface)',
        }}
      >
        {t('common.footer')}
      </footer>
    </div>
  );
}
