import React from 'react';
import { NavLink, useLocation, useNavigate } from 'react-router';
import { useAuth } from '../../AuthContext';
import { useApp } from '../../context/AppContext';
import SelectField from '../ui/SelectField';
import { useTranslation } from 'react-i18next';
import { Layout, Trophy, Pencil, Shield, Flag, CircleHelp } from 'lucide-react';
import { useGuide } from '../../context/GuideContext';

function TabIcon({ name }) {
  const iconStyle = { flexShrink: 0 };
  switch (name) {
    case 'challenge':
      return <Layout size={18} style={iconStyle} />;
    case 'leaderboard':
      return <Trophy size={18} style={iconStyle} />;
    case 'submissions':
      return <Pencil size={18} style={iconStyle} />;
    case 'admin':
      return <Shield size={18} style={iconStyle} />;
    default:
      return null;
  }
}

export default function CompetitionBar() {
  const { currentUser } = useAuth();
  const { challenges, selectedChallenge, setSelectedChallengeById } = useApp();
  const location = useLocation();
  const navigate = useNavigate();
  const { t } = useTranslation();
  const { openHowto } = useGuide();

  // The panel lives on the task page, so the "?" opens that page when another one is shown
  const showHowto = () => {
    openHowto();
    if (selectedChallenge && !isTabActive('challenge')) {
      navigate(`/challenges/${selectedChallenge.id}`);
    }
  };

  const isTabActive = (tab) => {
    const path = location.pathname;
    if (tab === 'challenge') {
      return (
        path === '/challenges' ||
        (path.startsWith('/challenges/') &&
          !path.endsWith('/leaderboard') &&
          !path.endsWith('/submissions'))
      );
    }
    if (tab === 'leaderboard') {
      return (
        path === '/leaderboard' ||
        (path.startsWith('/challenges/') && path.endsWith('/leaderboard'))
      );
    }
    if (tab === 'submissions') {
      return (
        path === '/submissions' ||
        (path.startsWith('/challenges/') && path.endsWith('/submissions'))
      );
    }
    if (tab === 'admin') {
      return path.startsWith('/admin');
    }
    return false;
  };

  const getNavTabClass = (tab) => {
    return `nav-tab${isTabActive(tab) ? ' active' : ''}`;
  };

  const handleChallengeChange = (val) => {
    if (!val) return;
    const newId = val;
    setSelectedChallengeById(newId);

    const path = location.pathname;
    if (path.startsWith('/challenges')) {
      const parts = path.split('/');
      if (parts.length > 3) {
        navigate(`/challenges/${newId}/${parts[3]}`);
      } else {
        navigate(`/challenges/${newId}`);
      }
    } else if (path === '/leaderboard') {
      navigate(`/challenges/${newId}/leaderboard`);
    } else if (path === '/submissions') {
      navigate(`/challenges/${newId}/submissions`);
    }
  };

  return (
    <div
      data-sticky-header
      style={{
        background: 'var(--bg-bar)',
        borderBottom: '1px solid var(--border)',
        position: 'sticky',
        top: 56,
        zIndex: 90,
        backdropFilter: 'blur(10px)',
        WebkitBackdropFilter: 'blur(10px)',
      }}
    >
      <div
        style={{
          maxWidth: 1400,
          margin: '0 auto',
          padding: '8px 12px',
          display: 'flex',
          flexWrap: 'wrap',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 8,
          minHeight: 48,
        }}
      >
        {/* Competition selector */}
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 8,
            flex: '0 1 auto',
            minWidth: 0,
            maxWidth: '100%',
          }}
        >
          <span
            style={{
              fontSize: '0.72rem',
              fontWeight: 600,
              color: 'var(--text-muted)',
              textTransform: 'uppercase',
              letterSpacing: '0.06em',
              whiteSpace: 'nowrap',
            }}
          >
            {t('nav.competition_label')}
          </span>
          {currentUser?.role === 'competitor' ? (
            <div
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: 6,
                padding: '4px 12px',
                background: 'rgba(99, 102, 241, 0.08)',
                border: '1px solid rgba(99, 102, 241, 0.2)',
                borderRadius: 'var(--radius-sm)',
                fontSize: '0.72rem',
                fontWeight: 700,
                color: 'rgb(129, 140, 248)',
                userSelect: 'none',
                minWidth: 0,
              }}
              title={t('nav.assigned_competition_tooltip')}
              data-testid="competitor-competition-label"
            >
              <Flag size={12} strokeWidth={2.5} style={{ flexShrink: 0 }} />
              <span className="truncate">
                {selectedChallenge ? selectedChallenge.title : t('nav.no_competition_assigned')}
              </span>
            </div>
          ) : (
            <SelectField
              options={challenges.map((c) => ({
                value: c.id,
                label: `${c.title}${c.is_archived ? t('nav.archived_suffix') : ''}`,
              }))}
              value={selectedChallenge?.id || ''}
              onChange={handleChallengeChange}
              placeholder={t('nav.no_competitions_placeholder')}
              className="min-w-0 max-w-[60vw] md:max-w-md"
            />
          )}
          {selectedChallenge?.is_archived && (
            <span className="pill pill-muted">{t('nav.archived_pill')}</span>
          )}
          {currentUser?.role === 'competitor' && selectedChallenge && (
            <button
              type="button"
              onClick={showHowto}
              aria-label={t('nav.howto_open')}
              title={t('nav.howto_open')}
              data-testid="howto-open"
              className="inline-flex items-center justify-center w-8 h-8 rounded-md text-slate-400 hover:text-slate-200 hover:bg-slate-800 cursor-pointer flex-shrink-0"
            >
              <CircleHelp size={16} />
            </button>
          )}
        </div>

        {/* Tab navigation */}
        <nav style={{ display: 'flex', gap: 4, overflowX: 'auto', padding: '4px 0' }}>
          <NavLink
            to={selectedChallenge ? `/challenges/${selectedChallenge.id}` : '/challenges'}
            end
            className={getNavTabClass('challenge')}
            id="tab-challenge"
          >
            <TabIcon name="challenge" />
            <span>{t('nav.challenge_tab')}</span>
          </NavLink>
          <NavLink
            to={
              selectedChallenge ? `/challenges/${selectedChallenge.id}/leaderboard` : '/leaderboard'
            }
            end
            className={getNavTabClass('leaderboard')}
            id="tab-leaderboard"
          >
            <TabIcon name="leaderboard" />
            <span>{t('nav.leaderboard_tab')}</span>
          </NavLink>
          <NavLink
            to={
              selectedChallenge ? `/challenges/${selectedChallenge.id}/submissions` : '/submissions'
            }
            end
            className={getNavTabClass('submissions')}
            id="tab-submissions"
          >
            <TabIcon name="submissions" />
            <span>{t('nav.submissions_tab')}</span>
          </NavLink>
          {(currentUser?.role === 'admin' || currentUser?.role === 'jury') && (
            <NavLink to="/admin" className={getNavTabClass('admin')} id="tab-admin">
              <TabIcon name="admin" />
              <span>{t('nav.admin_panel_tab')}</span>
            </NavLink>
          )}
        </nav>
      </div>
    </div>
  );
}
