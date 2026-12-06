import React, { useEffect, useId, useState, useLayoutEffect, useMemo, useRef } from 'react';
import { useAuth } from '../../AuthContext';
import { useApp } from '../../context/AppContext';
import Button from '../ui/Button';
import Modal from '../ui/Modal';
import TabScrollContainer from '../ui/TabScrollContainer';
import EmptyState from '../ui/EmptyState';
import { useTranslation } from 'react-i18next';
import { RefreshCw, BarChart3, Layers, CheckSquare, LocateFixed } from 'lucide-react';
import WindowBadge from '../ui/WindowBadge';
import { competitorKey } from '../../utils/competitorKey';
import { parsePoints } from '../../utils/points';
import Row from './LeaderboardRow';
import { useSaveManualPoints } from '../../hooks/useLeaderboardMutations';
import LoadingIndicator from '../ui/LoadingIndicator';
import Notice from '../ui/Notice';
import Pagination from '../ui/Pagination';
import { revealElement } from '../../utils/reveal';

export default function LeaderboardTable({
  board,
  challenge,
  loading,
  tab: activeTab = 'general',
  onTabChange,
  onPageChange,
  onRefresh,
}) {
  const { currentUser } = useAuth();
  const { showToast } = useApp();
  const { t } = useTranslation();
  const isFinalized = challenge?.scores_finalized;
  const tasks = board?.tasks || [];
  const metric = board?.metric_name || challenge?.metric_name || 'Score';
  const isAdmin = currentUser?.role === 'admin';
  const isJury = currentUser?.role === 'jury';
  const isJuryOrAdmin = isAdmin || isJury;

  const isCompetitor = currentUser?.role === 'competitor';

  const challengeStages = challenge?.stages;
  const [expandedUserIds, setExpandedUserIds] = useState(new Set());
  const revealResults = challenge?.reveal_results;

  const savePointsMutation = useSaveManualPoints();

  // The server lists only the tasks this viewer may see; a stage shows once it has opened
  const visibleStages = React.useMemo(() => {
    if (!isCompetitor) return challengeStages || [];
    return challengeStages?.filter((st) => st.window?.state !== 'not_started') || [];
  }, [challengeStages, isCompetitor]);

  const isStageTab = visibleStages.some((st) => st.id === activeTab);

  const [scoringModalOpen, setScoringModalOpen] = useState(false);
  const [scoringUser, setScoringUser] = useState(null);
  const [scoringName, setScoringName] = useState('');
  const [scoringTask, setScoringTask] = useState(null);
  const [scoringPoints, setScoringPoints] = useState('');
  const [scoringReason, setScoringReason] = useState('');
  const [scoringErrors, setScoringErrors] = useState(/** @type {Record<string, string>} */ ({}));
  const scoringFormId = useId();

  const handleEditPoints = (user, task, currentPts, displayName) => {
    setScoringUser(user);
    setScoringName(displayName);
    setScoringTask(task);
    setScoringPoints(currentPts ? currentPts.toString() : '0');
    setScoringReason('');
    setScoringErrors({});
    setScoringModalOpen(true);
  };

  const isReasonMandatory = React.useMemo(() => {
    return !!challenge?.scores_finalized;
  }, [challenge]);

  const handleSavePointsSubmit = async (e) => {
    e.preventDefault();
    if (savePointsMutation.isPending) return;
    const pts = parsePoints(scoringPoints);
    const errors = /** @type {Record<string, string>} */ ({});
    if (pts === null) errors.points = t('leaderboard.save_points_error');
    if (isReasonMandatory && !scoringReason.trim()) {
      errors.reason = t('leaderboard.reason_required_error', 'Justification reason is required.');
    }
    setScoringErrors(errors);
    if (Object.keys(errors).length > 0) {
      document.getElementById(`${scoringFormId}-${errors.points ? 'points' : 'reason'}`)?.focus();
      return;
    }

    try {
      await savePointsMutation.mutateAsync({
        challengeId: challenge.id,
        user_id: competitorKey(scoringUser),
        points: { [scoringTask.id]: pts },
        reason: scoringReason.trim() || undefined,
      });

      showToast(
        t('leaderboard.save_points_success', {
          pts,
          name: scoringUser.name || scoringUser.username || scoringUser.alias_id,
        }),
      );
      setScoringModalOpen(false);
      if (onRefresh) onRefresh();
    } catch {
      showToast(t('leaderboard.server_error'), 'error');
    }
  };

  // The API orders each view and ranks over every row; a row carries the rank of each view
  const displayData = useMemo(() => {
    const rankOf = (entry) => {
      if (entry.is_baseline_entry) return null;
      if (activeTab === 'general') return entry.rank ?? null;
      return (isStageTab ? entry.stage_ranks : entry.task_ranks)?.[activeTab] ?? null;
    };
    return (board?.items || []).map((entry) => ({ ...entry, rank: rankOf(entry) }));
  }, [board, activeTab, isStageTab]);

  const ownRow = isCompetitor ? board?.own_row : null;
  const ownRowElsewhere = !!ownRow && ownRow.page !== board?.page;
  const ownKey = competitorKey(ownRow?.entry?.user);
  const jumpingToRef = useRef(/** @type {number | null} */ (null));
  const jumpToOwnRow = () => {
    jumpingToRef.current = ownRow.page;
    onPageChange(ownRow.page);
  };

  const rowKey = (entry) =>
    entry.is_baseline_entry ? 'baseline' : (competitorKey(entry.user) ?? `row-${entry.rank}`);
  const rowOrderSignature = `${activeTab}|${board?.page}|${displayData.map(rowKey).join(',')}`;

  const rowElementsRef = useRef({});
  const rowPositionsRef = useRef({});

  // Measuring every row is costly, so only re-measure when row order, tab or expansion changes
  useLayoutEffect(() => {
    const oldPositions = rowPositionsRef.current;
    const newPositions = {};
    Object.keys(rowElementsRef.current).forEach((key) => {
      const el = rowElementsRef.current[key];
      if (el) {
        newPositions[key] = el.getBoundingClientRect().top;
      }
    });

    Object.entries(newPositions).forEach(([key, newTop]) => {
      const oldTop = oldPositions[key];
      if (oldTop !== undefined) {
        const delta = oldTop - newTop;
        if (Math.abs(delta) > 0.5) {
          const el = rowElementsRef.current[key];
          if (el) {
            el.animate([{ transform: `translateY(${delta}px)` }, { transform: 'translateY(0)' }], {
              duration: 600,
              easing: 'cubic-bezier(0.16, 1, 0.3, 1)',
            });
          }
        }
      }
    });

    rowPositionsRef.current = newPositions;
  }, [rowOrderSignature, expandedUserIds, loading]);

  // Once the own row's page has loaded, bring the row into view
  useEffect(() => {
    if (jumpingToRef.current === null || board?.page !== jumpingToRef.current) return;
    jumpingToRef.current = null;
    revealElement(rowElementsRef.current[ownKey]);
  }, [board?.page, ownKey]);

  const handleToggleExpand = (userId) => {
    setExpandedUserIds((prev) => {
      const next = new Set(prev);
      if (next.has(userId)) {
        next.delete(userId);
      } else {
        next.add(userId);
      }
      return next;
    });
  };

  if (loading) {
    return (
      <EmptyState minHeight={150}>
        <LoadingIndicator message={t('leaderboard.loading')} />
      </EmptyState>
    );
  }
  // Calculate Sub-column visibility rules
  const showPublicCols = true;

  // The API says whether the whole view, not only this page, has these columns to show
  const hasPrivateData = !!board?.has_private_scores;
  const hasPointsData = !!board?.has_points;

  // Determine if current stage tab has its own reveal
  const activeStage = isStageTab ? visibleStages.find((st) => st.id === activeTab) : null;
  const stageRevealed = activeStage && activeStage.is_finalized && activeStage.reveal_results;

  // Any revealed stage makes private/points columns relevant in the general tab too
  const anyStageRevealed = visibleStages.some((st) => st.is_finalized && st.reveal_results);

  // The API nulls every private score this viewer may not see (one rule, on the
  // server), so the private columns simply follow the data
  const showPrivateCols = hasPrivateData;
  const showPointsCols =
    (isJuryOrAdmin ||
      (isFinalized && revealResults) ||
      (!isJuryOrAdmin &&
        !isFinalized &&
        (stageRevealed || (activeTab === 'general' && anyStageRevealed)))) &&
    hasPointsData;

  // Per-task tab visibility: check the specific task's stage reveal status
  const activeTaskForPerTab =
    !isStageTab && activeTab !== 'general' ? tasks.find((t) => t.id === activeTab) : null;
  const taskStage = activeTaskForPerTab?.stage_id
    ? challengeStages?.find((st) => st.id === activeTaskForPerTab.stage_id)
    : null;
  const taskStageRevealed = taskStage?.is_finalized && taskStage?.reveal_results;

  const perTaskShowPrivateCols = !!activeTaskForPerTab && hasPrivateData;

  const perTaskShowPointsCols =
    isJuryOrAdmin ||
    (isFinalized && revealResults) ||
    (!isJuryOrAdmin && !isFinalized && taskStageRevealed);

  const renderRow = (entry, key) => (
    <Row
      key={key}
      rowRef={(el) => {
        if (el) {
          rowElementsRef.current[key] = el;
        } else {
          delete rowElementsRef.current[key];
        }
      }}
      entry={entry}
      rank={entry.rank}
      tasks={tasks}
      isCurrentUser={isCompetitor && entry.user?.id != null && entry.user.id === currentUser?.id}
      isFinalized={isFinalized}
      doubleBlind={challenge?.double_blind !== false}
      isExpanded={expandedUserIds.has(key)}
      onToggleExpand={() => handleToggleExpand(key)}
      challengeId={challenge?.id}
      showPublicCols={showPublicCols}
      showPrivateCols={showPrivateCols}
      showPointsCols={showPointsCols}
      perTaskShowPrivateCols={perTaskShowPrivateCols}
      perTaskShowPointsCols={perTaskShowPointsCols}
      activeTab={activeTab}
      challenge={challenge}
      onEditPoints={handleEditPoints}
    />
  );

  return (
    <div className="flex flex-col gap-4">
      {/* Header */}
      <div className="flex flex-wrap justify-between items-center gap-3">
        <div className="flex items-center gap-3">
          <div>
            <h2 className="text-lg font-bold text-slate-100">{t('leaderboard.title')}</h2>
            <p className="text-xs text-slate-400 mt-0.5">
              {t('leaderboard.metric')}{' '}
              <span className="text-indigo-400 font-semibold">{metric}</span>
              {board?.is_normalized && (
                <span
                  className="text-[10px] text-slate-500 ml-1"
                  title={t('leaderboard.normalized_hint')}
                >
                  {t('leaderboard.normalized')}
                </span>
              )}
              {' · '}
              {t('leaderboard.participants', { count: board?.participants ?? 0 })}
              <span className="ml-2">
                <WindowBadge window={board?.window ?? challenge?.window} />
              </span>
            </p>
          </div>
          <div className="flex items-center gap-2">
            <button
              onClick={() => onRefresh && onRefresh()}
              className="p-2 rounded-lg text-slate-400 hover:text-indigo-400 hover:bg-slate-800 transition-colors"
              title={t('leaderboard.refresh')}
            >
              <RefreshCw size={16} />
            </button>
          </div>
        </div>
      </div>

      {/* Tabs for General Standings vs Stages vs Tasks */}
      <div className="flex flex-col gap-3 w-full border-b border-slate-800 pb-3">
        {/* Overview Row */}
        <div className="flex flex-col sm:flex-row sm:items-center gap-1 sm:gap-4">
          <div className="flex items-center gap-1.5 text-slate-400 min-w-[100px] sm:min-w-[120px] flex-shrink-0">
            <BarChart3 size={14} className="text-indigo-400" />
            <span className="text-[10px] font-extrabold uppercase tracking-wider">
              {t('leaderboard.tab_group_overview')}
            </span>
          </div>
          <div className="flex-grow min-w-0">
            <TabScrollContainer>
              <div className="flex gap-1.5 flex-nowrap py-0.5">
                <button
                  onClick={() => onTabChange('general')}
                  className={`px-4 py-2 rounded-lg text-xs font-bold transition-all duration-200 cursor-pointer ${
                    activeTab === 'general'
                      ? 'bg-indigo-600/20 text-indigo-300 border border-indigo-500/30 shadow-inner'
                      : 'text-slate-400 hover:text-slate-200 hover:bg-white/5 border border-transparent'
                  }`}
                >
                  {t('leaderboard.general_tab')}
                </button>
              </div>
            </TabScrollContainer>
          </div>
        </div>

        {/* Stages Row */}
        {visibleStages.length > 0 && (
          <div className="flex flex-col sm:flex-row sm:items-center gap-1 sm:gap-4">
            <div className="flex items-center gap-1.5 text-slate-400 min-w-[100px] sm:min-w-[120px] flex-shrink-0">
              <Layers size={14} className="text-emerald-400" />
              <span className="text-[10px] font-extrabold uppercase tracking-wider">
                {t('leaderboard.tab_group_stages')}
              </span>
            </div>
            <div className="flex-grow min-w-0">
              <TabScrollContainer>
                <div className="flex gap-1.5 flex-nowrap py-0.5">
                  {visibleStages.map((stage) => (
                    <button
                      key={stage.id}
                      onClick={() => onTabChange(stage.id)}
                      className={`px-4 py-2 rounded-lg text-xs font-bold transition-all duration-200 cursor-pointer flex-shrink-0 ${
                        activeTab === stage.id
                          ? 'bg-indigo-600/20 text-indigo-300 border border-indigo-500/30 shadow-inner'
                          : 'text-slate-400 hover:text-slate-200 hover:bg-white/5 border border-transparent'
                      }`}
                    >
                      {t('challenge.stage_title', {
                        number: stage.stage_number,
                        title: stage.title,
                      })}
                      <span className="ml-1.5">
                        <WindowBadge window={stage.window} />
                      </span>
                    </button>
                  ))}
                </div>
              </TabScrollContainer>
            </div>
          </div>
        )}

        {/* Tasks Row */}
        {tasks.length > 0 && (
          <div className="flex flex-col sm:flex-row sm:items-center gap-1 sm:gap-4">
            <div className="flex items-center gap-1.5 text-slate-400 min-w-[100px] sm:min-w-[120px] flex-shrink-0">
              <CheckSquare size={14} className="text-amber-400" />
              <span className="text-[10px] font-extrabold uppercase tracking-wider">
                {t('leaderboard.tab_group_tasks')}
              </span>
            </div>
            <div className="flex-grow min-w-0">
              <TabScrollContainer>
                <div className="flex gap-1.5 flex-nowrap py-0.5">
                  {tasks.map((task) => (
                    <button
                      key={task.id}
                      onClick={() => onTabChange(task.id)}
                      className={`px-4 py-2 rounded-lg text-xs font-bold transition-all duration-200 cursor-pointer flex-shrink-0 ${
                        activeTab === task.id
                          ? 'bg-indigo-600/20 text-indigo-300 border border-indigo-500/30 shadow-inner'
                          : 'text-slate-400 hover:text-slate-200 hover:bg-white/5 border border-transparent'
                      }`}
                    >
                      {task.title}
                    </button>
                  ))}
                </div>
              </TabScrollContainer>
            </div>
          </div>
        )}
      </div>

      {/* The jury sees private scores only for final results */}
      {isJury &&
        !isFinalized &&
        !(isStageTab ? activeStage?.is_finalized : taskStage?.is_finalized) && (
          <Notice className="mb-3">{t('leaderboard.private_hidden_until_final')}</Notice>
        )}

      {/* Finalized Internal Notice */}
      {isStageTab && activeStage?.is_finalized && !activeStage?.reveal_results && (
        <Notice tone="warning" className="mb-3">
          {t(
            'leaderboard.stage_finalized_internal_notice',
            'This stage is finalized internally. Results are not public.',
          )}
        </Notice>
      )}

      {/* Table */}
      <div className="surface overflow-hidden">
        {ownRowElsewhere && (
          <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-2 border-b border-slate-800 text-xs text-slate-400">
            <span>{t('leaderboard.own_row_on_page', { page: ownRow.page })}</span>
            <Button variant="secondary" className="btn-sm gap-1.5" onClick={jumpToOwnRow}>
              <LocateFixed size={14} />
              {t('leaderboard.jump_to_own_row')}
            </Button>
          </div>
        )}
        {displayData.length === 0 ? (
          <EmptyState
            surface={false}
            message={t('leaderboard.no_submissions')}
            icon={<BarChart3 size={32} className="text-slate-500" />}
          />
        ) : (
          <div className="overflow-x-auto">
            <table className="data-table w-full border-collapse">
              <thead>
                <tr className="border-b border-slate-800 text-xs font-semibold text-slate-400 uppercase tracking-wider">
                  <th className="px-4 py-3 text-center w-10"></th>
                  <th className="px-4 py-3 text-center w-14">#</th>
                  <th className="px-4 py-3 text-left">{t('leaderboard.participant_header')}</th>

                  {activeTab === 'general' || isStageTab ? (
                    <>
                      <th className="px-4 py-3 text-right text-indigo-400 text-[10px] font-bold whitespace-nowrap">
                        {t('leaderboard.summed_public_score', 'Summed Public Score')}
                      </th>
                      {showPrivateCols && (
                        <th className="px-4 py-3 text-right text-emerald-400 text-[10px] font-bold whitespace-nowrap">
                          {t('leaderboard.summed_private_score', 'Summed Private Score')}
                        </th>
                      )}
                      {showPointsCols && (
                        <th className="px-4 py-3 text-right text-amber-500 text-[10px] font-extrabold uppercase tracking-wider whitespace-nowrap">
                          {t('leaderboard.total_points')}
                        </th>
                      )}
                    </>
                  ) : (
                    <>
                      {showPublicCols && (
                        <th className="px-4 py-3 text-right text-indigo-400 text-[10px] font-bold whitespace-nowrap">
                          {t('leaderboard.public_score')}
                        </th>
                      )}
                      {perTaskShowPrivateCols && (
                        <th className="px-4 py-3 text-right text-emerald-400 text-[10px] font-bold whitespace-nowrap">
                          {t('leaderboard.private_score')}
                        </th>
                      )}
                      {perTaskShowPointsCols && (
                        <th className="px-4 py-3 text-right text-amber-400 text-[10px] font-bold whitespace-nowrap">
                          {t('leaderboard.manual_points')}
                        </th>
                      )}
                    </>
                  )}
                </tr>
              </thead>
              {ownRowElsewhere && (
                <tbody className="border-b-2 border-indigo-500/30">
                  {renderRow({ ...ownRow.entry, rank: ownRow.rank }, `own-${ownKey}`)}
                </tbody>
              )}
              <tbody>{displayData.map((entry) => renderRow(entry, rowKey(entry)))}</tbody>
            </table>
          </div>
        )}
        {board && (
          <Pagination
            page={board.page}
            pages={board.pages}
            total={board.total}
            perPage={board.per_page}
            onPageChange={onPageChange}
            itemName={t('leaderboard.pagination_item_name')}
            className="px-4 pb-4"
          />
        )}
      </div>

      {/* Points Modal */}
      <Modal
        isOpen={scoringModalOpen}
        onClose={() => setScoringModalOpen(false)}
        title={t('leaderboard.score_competitor_title', { name: scoringName })}
        footer={
          <div className="flex gap-2">
            <Button variant="secondary" onClick={() => setScoringModalOpen(false)}>
              {t('common.cancel', 'Cancel')}
            </Button>
            <Button
              type="submit"
              form={scoringFormId}
              variant="primary"
              disabled={savePointsMutation.isPending}
              isLoading={savePointsMutation.isPending}
            >
              {t('common.save', 'Save')}
            </Button>
          </div>
        }
      >
        <form
          id={scoringFormId}
          onSubmit={handleSavePointsSubmit}
          noValidate
          className="flex flex-col gap-4 text-sm text-slate-300"
        >
          {/* Task Details */}
          <div>
            <h4 className="text-xs font-bold text-slate-400 uppercase tracking-wider mb-1">
              {t('leaderboard.task_details', 'Task Details')}
            </h4>
            <div className="bg-slate-900/60 p-3 rounded-lg border border-slate-800">
              <span className="font-semibold text-slate-200">{scoringTask?.title}</span>
            </div>
          </div>

          {/* Competitor Details */}
          <div>
            <h4 className="text-xs font-bold text-slate-400 uppercase tracking-wider mb-1">
              {t('leaderboard.competitor_details', 'Competitor Details')}
            </h4>
            <div className="bg-slate-900/60 p-3 rounded-lg border border-slate-800 flex flex-col gap-1.5">
              {isFinalized ? (
                <>
                  <div>
                    <span className="text-slate-500">{t('leaderboard.real_name', 'Name')}: </span>
                    <span className="text-slate-200 font-semibold">
                      {scoringUser?.name
                        ? `${scoringUser.name} ${scoringUser.surname}`
                        : scoringUser?.username}
                    </span>
                  </div>
                  <div>
                    <span className="text-slate-500">
                      {t('leaderboard.username', 'Username')}:{' '}
                    </span>
                    <span className="text-slate-200">{scoringUser?.username}</span>
                  </div>
                  <div>
                    <span className="text-slate-500">{t('leaderboard.school', 'School')}: </span>
                    <span className="text-slate-200">{scoringUser?.school || '—'}</span>
                  </div>
                  <div>
                    <span className="text-slate-500">{t('leaderboard.grade', 'Grade')}: </span>
                    <span className="text-slate-200">
                      {scoringUser?.grade
                        ? t('leaderboard.grade_value', { grade: scoringUser.grade })
                        : '—'}
                    </span>
                  </div>
                  <div>
                    <span className="text-slate-500">{t('leaderboard.city', 'City')}: </span>
                    <span className="text-slate-200">{scoringUser?.city || '—'}</span>
                  </div>
                </>
              ) : (
                <div>
                  <span className="text-slate-500">{t('leaderboard.alias_id', 'Alias')}: </span>
                  <span className="text-slate-200 font-semibold font-mono">
                    {scoringUser?.alias_id}
                  </span>
                </div>
              )}
            </div>
          </div>

          {/* Points Input */}
          <div className="flex flex-col gap-1.5">
            <label
              htmlFor={`${scoringFormId}-points`}
              className="text-xs font-bold text-slate-400 uppercase tracking-wider"
            >
              {t('leaderboard.points_input_label', 'Points (0-100)')}
            </label>
            <input
              id={`${scoringFormId}-points`}
              aria-invalid={scoringErrors.points ? true : undefined}
              aria-describedby={scoringErrors.points ? `${scoringFormId}-points-error` : undefined}
              type="number"
              min="0"
              max="100"
              step="0.01"
              inputMode="decimal"
              value={scoringPoints}
              onChange={(e) => {
                setScoringPoints(e.target.value);
                setScoringErrors(({ points: _cleared, ...rest }) => rest);
              }}
              className={`w-full px-3 py-2 bg-slate-950 border border-slate-800 focus:border-indigo-500 focus:ring-1 focus:ring-indigo-500/20 rounded font-mono text-sm text-indigo-300 ${
                scoringErrors.points ? '!border-rose-500/60 !ring-1 !ring-rose-500/30' : ''
              }`}
              placeholder={t('leaderboard.points_input_placeholder')}
            />
            {scoringErrors.points && (
              <p
                id={`${scoringFormId}-points-error`}
                className="text-[11px] text-rose-400 font-medium animate-fadein"
              >
                {scoringErrors.points}
              </p>
            )}
          </div>

          {/* Reason Input (only shown when mandatory after finalization) */}
          {isReasonMandatory && (
            <div className="flex flex-col gap-1.5">
              <label
                htmlFor={`${scoringFormId}-reason`}
                className="text-xs font-bold text-slate-400 uppercase tracking-wider flex justify-between"
              >
                <span>{t('leaderboard.reason_label', 'Justification Reason')}</span>
                <span className="text-rose-400 text-[10px] font-extrabold uppercase">
                  {t('common.required', 'Required')}
                </span>
              </label>
              <textarea
                id={`${scoringFormId}-reason`}
                aria-invalid={scoringErrors.reason ? true : undefined}
                aria-describedby={
                  scoringErrors.reason ? `${scoringFormId}-reason-error` : undefined
                }
                value={scoringReason}
                onChange={(e) => {
                  setScoringReason(e.target.value);
                  setScoringErrors(({ reason: _cleared, ...rest }) => rest);
                }}
                rows={3}
                className={`w-full px-3 py-2 bg-slate-950 border border-slate-800 focus:border-indigo-500 focus:ring-1 focus:ring-indigo-500/20 rounded text-sm text-slate-300 resize-none ${
                  scoringErrors.reason ? '!border-rose-500/60 !ring-1 !ring-rose-500/30' : ''
                }`}
                placeholder={t(
                  'leaderboard.reason_required_placeholder',
                  'Enter justification (mandatory)...',
                )}
              />
              {scoringErrors.reason && (
                <p
                  id={`${scoringFormId}-reason-error`}
                  className="text-[11px] text-rose-400 font-medium animate-fadein"
                >
                  {scoringErrors.reason}
                </p>
              )}
            </div>
          )}
        </form>
      </Modal>
    </div>
  );
}
