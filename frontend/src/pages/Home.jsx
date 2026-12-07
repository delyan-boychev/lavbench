import React, { useEffect } from 'react';
import { useParams } from 'react-router';
import { useApp } from '../context/AppContext';
import ChallengeOverview from '../components/challenge/ChallengeOverview';
import TaskSidebar from '../components/challenge/TaskSidebar';
import TaskDetail from '../components/challenge/TaskDetail';
import NotebookSubmit from '../components/challenge/NotebookSubmit';
import WorkspaceCard from '../components/challenge/WorkspaceCard';
import EmptyState from '../components/ui/EmptyState';
import ChallengeNotFound from '../components/challenge/ChallengeNotFound';
import useChallengeNotFound from '../hooks/useChallengeNotFound';
import { useAuth } from '../AuthContext';
import { useTranslation } from 'react-i18next';
import { FileText, AlertTriangle } from 'lucide-react';
import { useReveal } from '../hooks/useReveal';
import { useMyStatusQuery, taskStatus } from '../hooks/useMyStatusQuery';
import { useGuide } from '../context/GuideContext';
import HowThisRoundWorks, { howtoKey } from '../components/challenge/HowThisRoundWorks';
import { submitPaths } from '../utils/submitPaths';

export default function Home() {
  const { challengeId } = useParams();
  const { selectedChallenge, setSelectedChallengeById, selectedTask, setSelectedTask } = useApp();
  const { t } = useTranslation();
  const { currentUser } = useAuth();
  const notFound = useChallengeNotFound(challengeId);
  // On one column the task opens below the list, so bring it up to the reader
  const [detailRef, revealDetail] = useReveal({ singleColumnOnly: true });
  const isCompetitor = currentUser?.role === 'competitor';
  const { data: myStatus } = useMyStatusQuery(selectedChallenge?.id, { enabled: isCompetitor });
  // The "?" in the competition bar reopens the panel at the top of this page
  const { howtoOpen } = useGuide();
  const [howtoRef, revealHowto] = useReveal({ focus: 'heading' });
  useEffect(() => {
    if (howtoOpen) revealHowto();
  }, [howtoOpen, revealHowto]);

  useEffect(() => {
    if (challengeId) {
      setSelectedChallengeById(challengeId);
    }
  }, [challengeId, setSelectedChallengeById]);

  // Set default selected task if none is selected and tasks are available
  useEffect(() => {
    if (selectedChallenge?.tasks?.length > 0 && !selectedTask) {
      setSelectedTask(selectedChallenge.tasks[0]);
    }
  }, [selectedChallenge, selectedTask, setSelectedTask]);

  if (notFound) return <ChallengeNotFound />;

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 28 }} className="animate-fadein">
      {selectedChallenge ? (
        <>
          {isCompetitor && (
            <div ref={howtoRef}>
              <HowThisRoundWorks
                key={howtoKey(currentUser.id, selectedTask, selectedChallenge)}
                storageKey={howtoKey(currentUser.id, selectedTask, selectedChallenge)}
                challenge={selectedChallenge}
                task={selectedTask}
                myStatus={myStatus}
                taskRow={taskStatus(myStatus, selectedTask?.id)}
              />
            </div>
          )}
          <ChallengeOverview challenge={selectedChallenge} />

          {/* minmax(0, 1fr) lets wide task content (tables, code) scroll instead of
              stretching the page; an inline gridTemplateColumns would override lg: */}
          <div className="grid grid-cols-1 gap-6 items-start lg:grid-cols-[300px_minmax(0,1fr)]">
            {/* Sidebar with tasks */}
            <div className="min-w-0">
              <TaskSidebar
                tasks={selectedChallenge.tasks}
                selectedTask={selectedTask}
                onSelect={(task) => {
                  setSelectedTask(task);
                  revealDetail();
                }}
              />
            </div>

            {/* Workspace, submission and task detail */}
            <div
              ref={detailRef}
              key={selectedTask?.id || 'no-task'}
              style={{ display: 'flex', flexDirection: 'column', gap: 24 }}
              className="animate-fadein min-w-0"
            >
              {selectedTask ? (
                <>
                  {isCompetitor && (
                    <WorkspaceCard
                      task={selectedTask}
                      enabled={submitPaths(selectedTask).includes('workspace')}
                      timezone={selectedChallenge.timezone || 'UTC'}
                    />
                  )}
                  <NotebookSubmit task={selectedTask} challenge={selectedChallenge} />
                  <TaskDetail task={selectedTask} />
                </>
              ) : (
                <EmptyState
                  minHeight={200}
                  message={t('challenge.no_task_selected')}
                  icon={<FileText size={32} />}
                />
              )}
            </div>
          </div>
        </>
      ) : (
        <EmptyState
          minHeight={300}
          message={t('challenge.no_competition_selected')}
          icon={<AlertTriangle size={32} />}
        />
      )}
    </div>
  );
}
