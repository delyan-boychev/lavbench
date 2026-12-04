import React, { useState, useEffect, useMemo, useCallback } from 'react';
import { useTranslation, Trans } from 'react-i18next';
import InputField from '../ui/InputField';
import FormView from '../ui/FormView';
import SelectField from '../ui/SelectField';
import ToggleField from '../ui/ToggleField';
import FileUploader from '../ui/FileUploader';
import FileDropZone from '../ui/FileDropZone';
import TabScrollContainer from '../ui/TabScrollContainer';
import Notice from '../ui/Notice';
import HfDataSection from './HfDataSection';
import UploadList from '../ui/UploadList';
import { isActive } from '../../hooks/useUploadQueue';
import { useSystemStatusQuery } from '../../hooks/useSystemStatusQuery';
import { useTaskProblemText } from '../../hooks/useApiError';
import {
  BASELINE_SUBMISSION_FILE,
  LABELS_FILE,
  storedVisibility,
  uploadVisibility,
} from '../../utils/taskFiles';
import {
  Pencil,
  BarChart3,
  Lock,
  Box,
  Folder,
  Plus,
  FileText,
  X,
  Trash2,
  Package,
  AlertTriangle,
} from 'lucide-react';
import CodeHighlight from '../ui/CodeHighlight';

// The tab that holds each field, so a failed save can open the tab of its first error
const FIELD_TABS = {
  title: 'general',
  folder_name: 'general',
  stage_id: 'general',
  description: 'general',
  max_submissions_per_period: 'general',
  submission_period_hours: 'general',
  public_eval_percentage: 'evaluation',
  metrics_config: 'evaluation',
  ram_limit_mb: 'sandbox',
  time_limit_sec: 'sandbox',
  banned_imports: 'sandbox',
  whitelisted_imports: 'sandbox',
  base_docker_image: 'environment',
  apt_packages: 'environment',
  pip_requirements: 'environment',
  files: 'files',
  hidden_files: 'files',
  baseline: 'files',
  reason: 'files',
};
// File tasks run no code, so they have no sandbox tab; their environment tab holds only HF data
const MODE_TABS = {
  notebook: ['general', 'evaluation', 'sandbox', 'environment', 'files'],
  file: ['general', 'evaluation', 'environment', 'files'],
};
const PUBLIC_ACCEPT = '.parquet,.csv,.py,.txt,.json,.jsonl,.tsv,.pkl,.ipynb';
const HIDDEN_ACCEPT = '.parquet,.csv,.txt,.json,.jsonl,.tsv,.pkl';
const TAB_ORDER = ['general', 'evaluation', 'sandbox', 'environment', 'files'];
// One shared empty object, since a new default each render would look like new errors
const NO_ERRORS = /** @type {Record<string, string>} */ ({});

/** The tab of the earliest field with an error, in tab order. */
function tabOfFirstError(errors) {
  const tabs = Object.keys(errors || {})
    .map((field) => FIELD_TABS[field])
    .filter(Boolean);
  return TAB_ORDER.find((tab) => tabs.includes(tab)) || null;
}

/** Shown next to the GPU switch: GPU tasks wait in the queue while no GPU worker reports in. */
function GpuWorkerHint({ isAdmin }) {
  const { t } = useTranslation();
  // The jury reads its own projection of the status, which carries the same flag
  const { data } = useSystemStatusQuery({ role: isAdmin ? 'admin' : 'jury' });
  if (!data || data.gpu_worker_online) return null;
  return (
    <p className="text-[11px] text-amber-300 mt-2" data-testid="gpu-worker-hint">
      {t('admin.tasks.no_gpu_worker')}
    </p>
  );
}

/** Stored files with a delete toggle, then newly picked files with a remove button. */
function FileRows({ existing, deleted, onToggleDelete, added, onRemove, locked = false }) {
  const { t } = useTranslation();
  return (
    <>
      {existing.length > 0 && (
        <div className="flex flex-col gap-2">
          {existing.map((f) => {
            const isDeleted = deleted.includes(f.filename);
            return (
              <div
                key={f.filename}
                data-testid={`existing-file-${f.filename}`}
                className={`flex items-center justify-between p-3 rounded-lg text-xs transition-colors ${
                  isDeleted
                    ? 'bg-red-500/10 border border-red-500/20'
                    : 'bg-slate-950 border border-white/5'
                }`}
              >
                <div className="flex items-center gap-2 min-w-0 flex-1">
                  <FileText size={16} className={isDeleted ? 'text-red-400' : 'text-indigo-400'} />
                  <span
                    className={`truncate flex-1 font-mono ${
                      isDeleted ? 'line-through text-slate-500' : 'text-slate-200'
                    }`}
                  >
                    {f.filename}
                  </span>
                  <span className="text-slate-500 text-[10px]">
                    {(f.size_bytes / 1024).toFixed(1)} KB
                  </span>
                </div>
                {!locked && (
                  <button
                    type="button"
                    onClick={() => onToggleDelete(f.filename)}
                    className={`text-xs px-3 py-1.5 rounded font-bold transition-colors ml-2 ${
                      isDeleted
                        ? 'bg-slate-800 text-slate-300 hover:bg-slate-700'
                        : 'bg-red-500/20 text-red-400 hover:bg-red-500/30'
                    }`}
                  >
                    {isDeleted ? t('admin.tasks.undo_delete') : t('admin.stages.delete')}
                  </button>
                )}
              </div>
            );
          })}
        </div>
      )}
      {added.length > 0 && (
        <div className="flex flex-col gap-2">
          {added.map((file, idx) => (
            <div
              key={`${file.name}-${idx}`}
              className="flex items-center justify-between p-3 bg-slate-950 border border-white/5 rounded-lg text-xs text-slate-300"
            >
              <div className="flex items-center gap-2 min-w-0 flex-1">
                <FileText size={16} className="text-emerald-400" />
                <span className="truncate flex-1 font-mono text-slate-200">{file.name}</span>
                <span className="text-slate-500 text-[10px]">
                  {(file.size / 1024).toFixed(1)} KB
                </span>
              </div>
              <button
                type="button"
                onClick={() => onRemove(idx)}
                className="inline-flex items-center justify-center min-h-8 min-w-8 rounded text-slate-500 hover:text-rose-400 transition-colors ml-2"
                aria-label={t('common.remove_file', { name: file.name })}
              >
                <X size={14} />
              </button>
            </div>
          ))}
        </div>
      )}
    </>
  );
}

/** A Ready or Missing badge for a file a mode requires. */
function RequiredBadge({ ready, missingLabel, readyLabel = '' }) {
  const { t } = useTranslation();
  return ready ? (
    <span className="text-[10px] text-emerald-400 bg-emerald-500/10 px-2 py-0.5 rounded-full border border-emerald-500/20 font-bold uppercase tracking-wider">
      {readyLabel || t('admin.tasks.ready_badge')}
    </span>
  ) : (
    <span className="text-[10px] text-amber-400 bg-amber-500/10 px-2 py-0.5 rounded-full border border-amber-500/20 font-bold uppercase tracking-wider font-mono">
      {missingLabel}
    </span>
  );
}

export default function TaskForm({
  taskForm,
  setTaskForm,
  isCreatingTask,
  editingTask,
  setEditingTask,
  onClose,
  handleSaveCreateTask,
  handleSaveUpdateTask,
  challenges,
  selectedChallenge,
  availableMetrics,
  formatMetricName,
  taskFiles,
  setTaskFiles,
  baselineFile,
  setBaselineFile,
  formatDateTime,
  savingTask = false,
  evaluatorScript,
  setEvaluatorScript,
  evaluatorDeleted,
  setEvaluatorDeleted,
  errors = NO_ERRORS,
  dirty = false,
  hiddenFiles = /** @type {File[]} */ ([]),
  setHiddenFiles = (/** @type {any} */ _files) => {},
  isAdmin = false,
  published = false,
  modeLocked = false,
  needsReason = false,
  onToggleEmergency = (/** @type {boolean} */ _enabled) => {},
  emergencyBusy = false,
  hfZipFile = /** @type {File | null} */ (null),
  setHfZipFile = (/** @type {File | null} */ _file) => {},
  hfZipDeleted = false,
  onToggleHfZipDeleted = () => {},
  uploadItems = /** @type {import('../../hooks/useUploadQueue').UploadItem[]} */ ([]),
  onCancelUpload = (/** @type {number} */ _id) => {},
  onRetryUpload = (/** @type {number} */ _id) => {},
}) {
  const { t } = useTranslation();
  const problemText = useTaskProblemText();
  const [activeTab, setActiveTab] = useState('general');
  const fileMode = taskForm.evaluation_mode === 'file';
  // After publish only an admin may replace the evaluator, as with the hidden files
  const evaluatorLocked = published && !isAdmin;
  // The server reports when competitor runs lock the scoring of this task
  const scoringLocked = Boolean(editingTask?.scoring_locked);
  const taskChallengeId = editingTask ? editingTask.challenge_id : selectedChallenge?.id;
  const workspacesOn = Boolean(
    (challenges || []).find((c) => c.id === taskChallengeId)?.workspaces_enabled,
  );
  const visibleTabs = MODE_TABS[fileMode ? 'file' : 'notebook'];
  const shownTab = visibleTabs.includes(activeTab) ? activeTab : 'general';
  // Switch tabs during render, so the field is on screen when FormView focuses it
  const [shownErrors, setShownErrors] = useState(errors);
  if (errors !== shownErrors) {
    setShownErrors(errors);
    const errorTab = tabOfFirstError(errors);
    if (errorTab) setActiveTab(errorTab);
  }
  const [evaluatorMetricName, setEvaluatorMetricName] = useState(
    editingTask?.evaluator_metric_name || '',
  );
  const [, setEvalParsedData] = useState(null);
  const [evaluatorOptions, setEvaluatorOptions] = useState({});

  const evaluatorIsActive =
    evaluatorScript != null || (editingTask?.evaluator_script_path && !evaluatorDeleted);

  useEffect(() => {
    if (!evaluatorMetricName || !evaluatorIsActive) return;
    let metricsObj = {};
    try {
      metricsObj = JSON.parse(taskForm.metrics_config) || {};
    } catch {
      /* noop */
    }
    const current = metricsObj[evaluatorMetricName];
    if (!current) {
      const updated = {
        ...metricsObj,
        [evaluatorMetricName]: { weight: 1.0, options: evaluatorOptions },
      };
      setTaskForm({ ...taskForm, metrics_config: JSON.stringify(updated) });
    } else if (JSON.stringify(current.options) !== JSON.stringify(evaluatorOptions)) {
      const updated = {
        ...metricsObj,
        [evaluatorMetricName]: { ...current, options: evaluatorOptions },
      };
      setTaskForm({ ...taskForm, metrics_config: JSON.stringify(updated) });
    }
  }, [evaluatorMetricName, evaluatorIsActive, evaluatorOptions]); // eslint-disable-line react-hooks/exhaustive-deps

  const handleScriptParsed = useCallback(
    (data) => {
      setEvalParsedData(data);
      if (data) {
        setEvaluatorMetricName(data.metricName);
        setEvaluatorOptions(data.options);
        setTaskForm((prev) => {
          const updated = {
            [data.metricName]: { weight: 1.0, options: data.options },
          };
          return { ...prev, metrics_config: JSON.stringify(updated) };
        });
      }
    },
    [setTaskForm],
  );

  const removeMetricFromConfig = (mName) => {
    if (!mName) return;
    let metricsObj;
    try {
      metricsObj = JSON.parse(taskForm.metrics_config) || {};
    } catch {
      return;
    }
    if (metricsObj[mName]) {
      const updated = { ...metricsObj };
      delete updated[mName];
      setTaskForm({ ...taskForm, metrics_config: JSON.stringify(updated) });
    }
  };

  const existingBaselineFile = useMemo(() => {
    if (!editingTask?.files) return null;
    const arr = Array.isArray(editingTask.files)
      ? editingTask.files
      : typeof editingTask.files === 'string' && editingTask.files.trim() !== ''
        ? JSON.parse(editingTask.files)
        : [];
    return arr.find((f) => f.type === 'baseline');
  }, [editingTask]);

  const existingBaselineName = useMemo(() => {
    if (editingTask?.baseline_notebook_path) {
      return editingTask.baseline_notebook_path.split('/').pop();
    }
    if (existingBaselineFile) {
      return existingBaselineFile.filename;
    }
    return null;
  }, [editingTask, existingBaselineFile]);

  const existingFilesList = useMemo(() => {
    if (!editingTask?.files) return [];
    const arr = Array.isArray(editingTask.files)
      ? editingTask.files
      : typeof editingTask.files === 'string' && editingTask.files.trim() !== ''
        ? JSON.parse(editingTask.files)
        : [];
    const activeBaselineName = baselineFile
      ? baselineFile.name
      : !editingTask?.baselineDeleted && existingBaselineName
        ? existingBaselineName
        : null;
    return arr.filter((f) => f.type !== 'baseline' && f.filename !== activeBaselineName);
  }, [editingTask, baselineFile, existingBaselineName]);

  const deletedNames = editingTask?.filesToDelete || [];
  const existingPublic = existingFilesList.filter((f) => storedVisibility(f) === 'public');
  const existingHidden = existingFilesList.filter((f) => storedVisibility(f) === 'hidden');
  const toggleDelete = (filename) => {
    const next = deletedNames.includes(filename)
      ? deletedNames.filter((x) => x !== filename)
      : [...deletedNames, filename];
    setEditingTask({ ...editingTask, filesToDelete: next });
  };
  const hiddenNames = [
    ...hiddenFiles.map((f) => f.name),
    ...existingHidden.filter((f) => !deletedNames.includes(f.filename)).map((f) => f.filename),
  ];
  const hasLabels = hiddenNames.includes(LABELS_FILE);
  const hasBaselineSubmission = hiddenNames.includes(BASELINE_SUBMISSION_FILE);
  const hasBaselineNotebook = Boolean(
    baselineFile || (existingBaselineName && !editingTask?.baselineDeleted),
  );

  const newIpynbs = useMemo(() => {
    return [...(baselineFile ? [baselineFile] : []), ...taskFiles].filter((f) =>
      f.name.endsWith('.ipynb'),
    );
  }, [baselineFile, taskFiles]);

  const availableIpynbs = useMemo(() => {
    const names = newIpynbs.map((f) => f.name);
    if (existingBaselineName) {
      if (!names.includes(existingBaselineName)) {
        names.push(existingBaselineName);
      }
    }
    return names;
  }, [newIpynbs, existingBaselineName]);

  const handleSelectActiveBaseline = (name) => {
    const matchedNewFile = newIpynbs.find((f) => f.name === name);
    if (matchedNewFile) {
      setBaselineFile(matchedNewFile);
      if (editingTask) {
        setEditingTask({ ...editingTask, baselineDeleted: true });
      }
      const otherNewIpynbs = newIpynbs.filter((f) => f.name !== name);
      const nonIpynb = taskFiles.filter((f) => !f.name.endsWith('.ipynb'));
      setTaskFiles([...nonIpynb, ...otherNewIpynbs]);
    } else {
      setBaselineFile(null);
      if (editingTask) {
        setEditingTask({ ...editingTask, baselineDeleted: false });
      }
      const nonIpynb = taskFiles.filter((f) => !f.name.endsWith('.ipynb'));
      setTaskFiles([...nonIpynb, ...newIpynbs]);
    }
  };

  useEffect(() => {
    const usingExistingBaseline = existingBaselineName && !editingTask?.baselineDeleted;
    if (!baselineFile && !usingExistingBaseline) {
      const ipynbsInResources = taskFiles.filter((f) => f.name.endsWith('.ipynb'));
      if (ipynbsInResources.length > 0) {
        const promoted = ipynbsInResources[0];
        setBaselineFile(promoted);
        setTaskFiles((prev) => prev.filter((f) => f !== promoted));
      }
    }
  }, [
    baselineFile,
    taskFiles,
    existingBaselineName,
    editingTask?.baselineDeleted,
    setBaselineFile,
    setTaskFiles,
  ]);

  const evalContent = (function () {
    let metricsObj = {};
    try {
      metricsObj = JSON.parse(taskForm.metrics_config) || {};
    } catch {
      /* noop */
    }
    const columnsDef = metricsObj._columns || [];
    const metricsOnly = /** @type {Record<string, any>} */ ({ ...metricsObj });
    delete metricsOnly._columns;
    const selectedCount = Object.keys(metricsOnly).length;

    const updateMetricsConfig = (updated) => {
      setTaskForm({ ...taskForm, metrics_config: JSON.stringify(updated) });
    };

    const addColumn = () => {
      const newCol = { name: '', type: 'string', desc: '' };
      updateMetricsConfig({ ...metricsObj, _columns: [...columnsDef, newCol] });
    };

    const updateColumn = (idx, field, value) => {
      const updated = [...columnsDef];
      updated[idx] = { ...updated[idx], [field]: value };
      updateMetricsConfig({ ...metricsObj, _columns: updated });
    };

    const removeColumn = (idx) => {
      const updated = columnsDef.filter((_, i) => i !== idx);
      updateMetricsConfig({ ...metricsObj, _columns: updated });
    };

    const columnNames = columnsDef.map((c) => c.name).filter(Boolean);

    const effectiveMetrics = evaluatorMetricName
      ? { ...availableMetrics, [evaluatorMetricName]: {} }
      : availableMetrics;

    return (
      <div className="flex flex-col gap-6">
        {/* COLUMN DEFINITIONS */}
        <div
          className={`relative z-20 flex-col gap-4 border border-emerald-500/20 p-5 bg-emerald-950/10 rounded-xl ${evaluatorIsActive ? 'hidden' : 'flex'}`}
        >
          <div className="flex justify-between items-center">
            <h3 className="text-sm font-bold text-emerald-300">
              {t('admin.tasks.column_definitions')}
            </h3>
            <button
              type="button"
              onClick={addColumn}
              className="text-xs font-medium text-emerald-300 hover:text-emerald-200 bg-emerald-500/10 hover:bg-emerald-500/20 px-3 py-1.5 rounded-lg transition-colors"
            >
              <Plus size={14} />
              {t('admin.tasks.add_column')}
            </button>
          </div>
          <p className="text-xs text-slate-400">
            <Trans
              i18nKey="admin.tasks.column_definitions_desc"
              components={{ code: <code className="text-emerald-300" /> }}
            />
          </p>

          {columnsDef.length > 0 ? (
            <div className="overflow-x-auto rounded-lg border border-white/5">
              <table className="w-full text-left text-sm text-slate-300">
                <thead className="bg-slate-900/80 text-xs uppercase text-slate-400">
                  <tr>
                    <th className="px-4 py-3 rounded-tl-lg">{t('admin.tasks.column_name')}</th>
                    <th className="px-4 py-3">{t('admin.tasks.column_type')}</th>
                    <th className="px-4 py-3">{t('admin.tasks.column_description')}</th>
                    <th className="px-4 py-3 rounded-tr-lg text-right">
                      {t('admin.tasks.remove')}
                    </th>
                  </tr>
                </thead>
                <tbody className="bg-slate-950/50 divide-y divide-white/5">
                  {columnsDef.map((col, idx) => (
                    <tr key={idx} className="hover:bg-slate-900/50 transition-colors">
                      <td className="px-4 py-3">
                        <input
                          type="text"
                          placeholder={t('admin.tasks.column_name_placeholder')}
                          value={col.name}
                          onChange={(e) => updateColumn(idx, 'name', e.target.value)}
                          className="w-28 text-xs bg-slate-900 border border-white/10 rounded-md text-slate-200 py-1.5 px-2 focus:outline-none focus:ring-1 focus:ring-emerald-500 placeholder-slate-600"
                        />
                      </td>
                      <td className="px-4 py-3">
                        <SelectField
                          options={['integer', 'float', 'string', 'binary', 'list', 'struct'].map(
                            (t) => ({ value: t, label: t }),
                          )}
                          value={col.type}
                          onChange={(val) => updateColumn(idx, 'type', val)}
                        />
                      </td>
                      <td className="px-4 py-3">
                        <input
                          type="text"
                          placeholder={t('admin.tasks.column_desc_placeholder')}
                          value={col.desc}
                          onChange={(e) => updateColumn(idx, 'desc', e.target.value)}
                          className="w-36 text-xs bg-slate-900 border border-white/10 rounded-md text-slate-200 py-1.5 px-2 focus:outline-none focus:ring-1 focus:ring-emerald-500 placeholder-slate-600"
                        />
                      </td>
                      <td className="px-4 py-3 text-right">
                        <button
                          type="button"
                          onClick={() => removeColumn(idx)}
                          className="text-red-400 hover:text-red-300 hover:bg-red-400/10 p-1.5 rounded-lg transition-colors"
                        >
                          <Trash2 className="h-4 w-4" />
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <div className="text-xs text-slate-500 italic p-3 bg-slate-900/30 rounded-lg border border-dashed border-white/5 text-center">
              {t('admin.tasks.no_columns_defined')}
            </div>
          )}
        </div>

        {/* METRICS CONFIGURATION */}
        <div className="relative z-10 flex flex-col gap-4 border border-indigo-500/20 p-5 bg-indigo-950/10 rounded-xl">
          <div className="flex justify-between items-center">
            <h3 className="text-sm font-bold text-indigo-300">
              {t('admin.tasks.evaluation_metrics')}
            </h3>
            <span className="bg-indigo-600/30 text-indigo-300 text-xs py-1 px-2.5 rounded-full font-medium">
              {t('admin.tasks.metrics_selected_count', { count: selectedCount })}
            </span>
          </div>

          {selectedCount >= 10 && (
            <div className="text-xs text-amber-500 font-medium bg-amber-500/10 p-2 rounded border border-amber-500/20">
              {t('admin.tasks.maximum_metric_limit')}
            </div>
          )}

          {!evaluatorIsActive && (
            <div className="flex gap-2 w-full min-w-0">
              <SelectField
                options={Object.keys(effectiveMetrics)
                  .filter((m) => !metricsOnly[m])
                  .sort()
                  .map((m) => ({ value: m, label: formatMetricName(m) }))}
                value=""
                onChange={(mName) => {
                  if (mName && !metricsOnly[mName]) {
                    let updatedObj = { ...metricsObj };
                    const schema = effectiveMetrics[mName] || {};
                    let defaultOpts = { column: columnNames[0] || '' };
                    if (schema.average) defaultOpts.average = schema.average[0];
                    if (schema.rouge_type) defaultOpts.rouge_type = schema.rouge_type[0];
                    if (schema.k) defaultOpts.k = parseInt(schema.k[0]);
                    if (schema.threshold) defaultOpts.threshold = parseFloat(schema.threshold[0]);
                    if (schema.beta) defaultOpts.beta = parseInt(schema.beta[0]);
                    if (schema.shape) defaultOpts.shape = '0';
                    if (schema.multioutput) defaultOpts.multioutput = schema.multioutput[0];
                    updatedObj[mName] = { weight: 1.0, options: defaultOpts };
                    updateMetricsConfig(updatedObj);
                  }
                }}
                placeholder={t('admin.tasks.add_eval_metric')}
                disabled={selectedCount >= 10}
                className="min-w-0"
              />
            </div>
          )}

          {selectedCount > 0 && (
            <div className="overflow-x-auto rounded-lg border border-white/5">
              <table className="w-full text-left text-sm text-slate-300">
                <thead className="bg-slate-900/80 text-xs uppercase text-slate-400">
                  <tr>
                    <th className="px-4 py-3 rounded-tl-lg">{t('admin.tasks.metric')}</th>
                    <th className="px-4 py-3">{t('admin.tasks.weight')}</th>
                    {!evaluatorIsActive && (
                      <th className="px-4 py-3">{t('admin.tasks.column_mapping')}</th>
                    )}
                    <th className={`px-4 py-3 ${evaluatorIsActive ? 'rounded-tr-lg' : ''}`}>
                      {t('admin.tasks.parameters')}
                    </th>
                    {!evaluatorIsActive && (
                      <th className="px-4 py-3 text-right rounded-tr-lg">
                        {t('admin.tasks.remove')}
                      </th>
                    )}
                  </tr>
                </thead>
                <tbody className="bg-slate-950/50 divide-y divide-white/5">
                  {Object.keys(metricsOnly).map((mName) => {
                    const currentWeight =
                      metricsOnly[mName].weight !== undefined ? metricsOnly[mName].weight : 1.0;
                    const schema = effectiveMetrics[mName] || {};
                    const opts = metricsOnly[mName].options || {};
                    const isEvalMetric = mName === evaluatorMetricName && evaluatorIsActive;

                    return (
                      <tr key={mName} className="hover:bg-slate-900/50 transition-colors">
                        <td className="px-4 py-3 font-medium text-slate-200">
                          {formatMetricName(mName)}
                        </td>
                        <td className="px-4 py-3">
                          {isEvalMetric ? (
                            <span className="text-xs text-slate-400 font-mono">
                              {currentWeight}
                            </span>
                          ) : (
                            <input
                              type="number"
                              step="0.1"
                              min="0"
                              value={currentWeight}
                              onChange={(e) => {
                                let updatedObj = { ...metricsObj };
                                updatedObj[mName].weight = parseFloat(e.target.value) || 0;
                                updateMetricsConfig(updatedObj);
                              }}
                              className="w-16 text-center text-xs bg-slate-900 border border-white/10 rounded-md text-slate-200 py-1 px-2 focus:outline-none focus:ring-1 focus:ring-indigo-500"
                            />
                          )}
                        </td>
                        {!evaluatorIsActive && (
                          <td className="px-4 py-3">
                            <SelectField
                              options={columnNames.map((cn) => ({ value: cn, label: cn }))}
                              value={opts.column || ''}
                              onChange={(val) => {
                                let updatedObj = { ...metricsObj };
                                updatedObj[mName].options = { ...opts, column: val };
                                updateMetricsConfig(updatedObj);
                              }}
                              placeholder={t('admin.tasks.no_columns_option')}
                            />
                          </td>
                        )}
                        <td className="px-4 py-3">
                          {isEvalMetric ? (
                            <span className="text-xs text-slate-500 italic">
                              {t('admin.tasks.evaluator_auto_params')}
                            </span>
                          ) : (
                            <div className="flex flex-wrap gap-2">
                              {Object.keys(schema).map((param) => {
                                if (schema[param] === 'string') {
                                  return (
                                    <div
                                      key={param}
                                      className="flex items-center gap-1.5 bg-slate-900/80 p-1 rounded border border-white/5"
                                    >
                                      <span className="text-[10px] text-slate-400 capitalize">
                                        {param}:
                                      </span>
                                      <input
                                        type="text"
                                        placeholder="0"
                                        value={opts[param] || ''}
                                        onChange={(e) => {
                                          let updatedObj = { ...metricsObj };
                                          updatedObj[mName].options = {
                                            ...opts,
                                            [param]: e.target.value,
                                          };
                                          updateMetricsConfig(updatedObj);
                                        }}
                                        className="w-16 text-center text-[11px] bg-slate-950 border border-transparent rounded text-slate-200 py-0.5 focus:border-indigo-500/50 focus:outline-none"
                                      />
                                    </div>
                                  );
                                } else if (Array.isArray(schema[param])) {
                                  return (
                                    <div
                                      key={param}
                                      className="flex items-center gap-1.5 bg-slate-900/80 p-1 rounded border border-white/5"
                                    >
                                      <span className="text-[10px] text-slate-400 capitalize">
                                        {param.replace('_', ' ')}:
                                      </span>
                                      <SelectField
                                        options={schema[param].map((val) => ({
                                          value: val.toString(),
                                          label: val.toString(),
                                        }))}
                                        value={(opts[param] || schema[param][0]).toString()}
                                        onChange={(val) => {
                                          let updatedObj = { ...metricsObj };
                                          updatedObj[mName].options = {
                                            ...opts,
                                            [param]: val,
                                          };
                                          updateMetricsConfig(updatedObj);
                                        }}
                                      />
                                    </div>
                                  );
                                }
                                return null;
                              })}
                            </div>
                          )}
                        </td>
                        {!evaluatorIsActive && (
                          <td className="px-4 py-3 text-right">
                            <button
                              type="button"
                              className="text-red-400 hover:text-red-300 hover:bg-red-400/10 p-1.5 rounded-lg transition-colors"
                              title={t('admin.tasks.remove_metric_title')}
                              onClick={() => {
                                let updatedObj = { ...metricsObj };
                                delete updatedObj[mName];
                                updateMetricsConfig(updatedObj);
                              }}
                            >
                              <Trash2 className="h-4 w-4" />
                            </button>
                          </td>
                        )}
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}

          {/* FORMAT VISUALIZER */}
          {columnsDef.length > 0 && !evaluatorIsActive && (
            <div className="flex flex-col gap-4 border border-white/10 p-5 bg-slate-900/40 rounded-xl">
              <h3 className="text-sm font-bold text-slate-200 uppercase tracking-wider">
                {t('admin.tasks.parquet_preview')}
              </h3>
              <p className="text-xs text-slate-400">{t('admin.tasks.parquet_preview_desc')}</p>
              <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
                {/* submission.parquet */}
                <div className="rounded-xl border border-indigo-500/20 bg-slate-950/60 overflow-hidden">
                  <div className="bg-indigo-500/10 px-4 py-3 border-b border-indigo-500/20">
                    <span className="text-sm font-semibold text-indigo-300">
                      submission.parquet
                    </span>
                    <span className="text-[10px] text-slate-500 ml-3">
                      {t('admin.tasks.produced_by_notebook')}
                    </span>
                  </div>
                  <div className="p-0">
                    <table className="w-full text-left text-xs">
                      <thead className="bg-slate-900/80 border-b border-white/5">
                        <tr>
                          <th className="px-4 py-2 text-slate-400 font-medium">
                            {t('admin.tasks.column_name')}
                          </th>
                          <th className="px-4 py-2 text-slate-400 font-medium">
                            {t('admin.tasks.column_type')}
                          </th>
                          <th className="px-4 py-2 text-slate-400 font-medium">
                            {t('admin.tasks.used_by')}
                          </th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-white/5">
                        {columnsDef.map((col, idx) => {
                          const usedBy = Object.keys(metricsOnly).filter((mName) => {
                            const mOpts = metricsOnly[mName].options || {};
                            return mOpts.column === col.name;
                          });
                          return (
                            <tr key={idx} className="hover:bg-slate-900/50 transition-colors">
                              <td className="px-4 py-2.5">
                                <code className="text-emerald-300 font-semibold">{col.name}</code>
                              </td>
                              <td className="px-4 py-2.5 text-slate-400">{col.type}</td>
                              <td className="px-4 py-2.5">
                                {usedBy.length > 0 ? (
                                  <div className="flex flex-wrap gap-1">
                                    {usedBy.map((m) => (
                                      <span
                                        key={m}
                                        className="text-[10px] bg-indigo-500/15 text-indigo-300 px-1.5 py-0.5 rounded"
                                      >
                                        {formatMetricName(m)}
                                      </span>
                                    ))}
                                  </div>
                                ) : (
                                  <span className="text-slate-600 italic">—</span>
                                )}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                </div>

                {/* labels.parquet */}
                <div className="rounded-xl border border-emerald-500/20 bg-slate-950/60 overflow-hidden">
                  <div className="bg-emerald-500/10 px-4 py-3 border-b border-emerald-500/20">
                    <span className="text-sm font-semibold text-emerald-300">labels.parquet</span>
                    <span className="text-[10px] text-slate-500 ml-3">
                      {t('admin.tasks.uploaded_by_admin')}
                    </span>
                  </div>
                  <div className="p-0">
                    <table className="w-full text-left text-xs">
                      <thead className="bg-slate-900/80 border-b border-white/5">
                        <tr>
                          <th className="px-4 py-2 text-slate-400 font-medium">
                            {t('admin.tasks.column_name')}
                          </th>
                          <th className="px-4 py-2 text-slate-400 font-medium">
                            {t('admin.tasks.column_type')}
                          </th>
                          <th className="px-4 py-2 text-slate-400 font-medium">
                            {t('admin.tasks.role')}
                          </th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-white/5">
                        {columnsDef.map((col, idx) => (
                          <tr key={idx} className="hover:bg-slate-900/50 transition-colors">
                            <td className="px-4 py-2.5">
                              <code className="text-emerald-300 font-semibold">{col.name}</code>
                            </td>
                            <td className="px-4 py-2.5 text-slate-400">{col.type}</td>
                            <td className="px-4 py-2.5">
                              <span className="text-slate-400">
                                {col.name === 'id'
                                  ? t('admin.tasks.join_key')
                                  : t('admin.tasks.ground_truth')}
                              </span>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              </div>
            </div>
          )}
        </div>
      </div>
    );
  })();

  const TABS = [
    { id: 'general', label: t('admin.tasks.tabs.general'), Icon: Pencil },
    { id: 'evaluation', label: t('admin.tasks.tabs.evaluation'), Icon: BarChart3 },
    { id: 'sandbox', label: t('admin.tasks.tabs.sandbox'), Icon: Lock },
    { id: 'environment', label: t('admin.tasks.tabs.environment'), Icon: Box },
    { id: 'files', label: t('admin.tasks.tabs.files'), Icon: Folder },
  ].filter((tab) => visibleTabs.includes(tab.id));
  // The saved task's readiness follows each finished upload
  const problemTask = Array.isArray(editingTask?.problem_codes) ? editingTask : taskForm;
  const problemCodes = Array.isArray(problemTask?.problem_codes) ? problemTask.problem_codes : [];

  return (
    <FormView
      title={
        isCreatingTask
          ? t('admin.tasks.create_task_under', { title: selectedChallenge?.title })
          : t('admin.tasks.edit_task', { title: editingTask?.title })
      }
      onSubmit={isCreatingTask ? handleSaveCreateTask : handleSaveUpdateTask}
      onCancel={() => onClose?.()}
      dirty={dirty}
      errors={errors}
      submitLabel={
        isCreatingTask ? t('admin.tasks.create_task_btn') : t('admin.stages.save_changes_btn')
      }
      submitting={savingTask}
    >
      <SelectField
        label={t('admin.tasks.mode.label')}
        value={taskForm.evaluation_mode}
        onChange={(val) => setTaskForm({ ...taskForm, evaluation_mode: val })}
        options={[
          { value: 'notebook', label: t('admin.tasks.mode.notebook') },
          { value: 'file', label: t('admin.tasks.mode.file') },
        ]}
        disabled={modeLocked}
        error={errors.evaluation_mode}
        hint={
          modeLocked
            ? t('admin.tasks.mode.locked_hint')
            : t(fileMode ? 'admin.tasks.mode.file_hint' : 'admin.tasks.mode.notebook_hint')
        }
      />

      {problemCodes.length > 0 && (
        <div className="bg-amber-900/30 border border-amber-500/40 rounded-lg p-3">
          <div className="flex items-start gap-2">
            <AlertTriangle className="w-4 h-4 text-amber-400 mt-0.5 shrink-0" />
            <div>
              <p className="text-xs font-semibold text-amber-300 uppercase tracking-wider">
                {t('admin.task_problems_title')}
              </p>
              <ul className="text-sm text-amber-200 mt-1 space-y-1">
                {problemCodes.map((code) => (
                  <li key={code} className="flex items-start gap-2">
                    <span className="text-amber-400 mt-0.5">•</span>
                    <span>{problemText(problemTask, code)}</span>
                  </li>
                ))}
              </ul>
            </div>
          </div>
        </div>
      )}

      <UploadList items={uploadItems} onCancel={onCancelUpload} onRetry={onRetryUpload} />

      <div className="mb-2">
        <TabScrollContainer>
          {TABS.map((tab) => (
            <button
              key={tab.id}
              type="button"
              onClick={() => setActiveTab(tab.id)}
              aria-pressed={shownTab === tab.id}
              className={`flex items-center justify-center gap-2 py-2.5 px-4 rounded-lg text-xs sm:text-sm font-medium transition-all duration-200 whitespace-nowrap ${
                shownTab === tab.id
                  ? 'bg-indigo-600/20 text-indigo-300 border border-indigo-500/30 shadow-inner'
                  : 'text-slate-400 hover:text-slate-200 hover:bg-white/5 border border-transparent'
              }`}
            >
              <span className={shownTab === tab.id ? 'text-indigo-400' : 'text-slate-500'}>
                <tab.Icon />
              </span>
              {tab.label}
            </button>
          ))}
        </TabScrollContainer>
      </div>

      <div className="flex flex-col gap-8 min-h-[400px]">
        {/* TAB: GENERAL */}
        {shownTab === 'general' && (
          <div className="animate-fadein flex flex-col gap-5">
            <InputField
              label={t('admin.tasks.task_title')}
              value={taskForm.title}
              onChange={(e) => setTaskForm({ ...taskForm, title: e.target.value })}
              error={errors.title}
              required
            />

            <InputField
              label={t('admin.tasks.folder_name')}
              value={taskForm.folder_name}
              onChange={(e) => setTaskForm({ ...taskForm, folder_name: e.target.value })}
              error={errors.folder_name}
              disabled={published}
              placeholder={t('admin.tasks.folder_name_placeholder')}
              hint={t(
                published ? 'admin.tasks.folder_name_locked' : 'admin.tasks.folder_name_hint',
              )}
            />

            <SelectField
              label={t('admin.tasks.stage_optional')}
              value={taskForm.stage_id}
              onChange={(val) => setTaskForm({ ...taskForm, stage_id: val })}
              error={errors.stage_id}
              // Moving a published task would change the files its workspaces were given
              disabled={published}
              hint={published ? t('admin.tasks.folder_name_locked') : ''}
              options={[
                { value: '', label: t('admin.tasks.stage_none') },
                ...(
                  challenges.find(
                    (c) =>
                      c.id === (editingTask ? editingTask.challenge_id : selectedChallenge?.id),
                  )?.stages || []
                ).map((st) => {
                  const challenge = challenges.find(
                    (c) =>
                      c.id === (editingTask ? editingTask.challenge_id : selectedChallenge?.id),
                  );
                  return {
                    value: st.id.toString(),
                    label: t('admin.tasks.stage_option_label', {
                      number: st.stage_number,
                      title: st.title,
                      start: formatDateTime(st.start_time, challenge?.timezone),
                      end: formatDateTime(st.end_time, challenge?.timezone),
                    }),
                  };
                }),
              ]}
            />

            <InputField
              multiline
              label={t('admin.tasks.description_markdown')}
              value={taskForm.description}
              onChange={(e) => setTaskForm({ ...taskForm, description: e.target.value })}
              rows={6}
            />

            <div className="grid grid-cols-1 md:grid-cols-2 gap-5 mt-4 pt-6 border-t border-white/5">
              <InputField
                label={t('admin.tasks.max_submissions')}
                type="number"
                value={taskForm.max_submissions_per_period}
                onChange={(e) =>
                  setTaskForm({ ...taskForm, max_submissions_per_period: e.target.value })
                }
                placeholder={t('admin.tasks.max_submissions_placeholder')}
                min={1}
              />
              <InputField
                label={t('admin.tasks.submission_period_hours')}
                type="number"
                value={taskForm.submission_period_hours}
                onChange={(e) =>
                  setTaskForm({ ...taskForm, submission_period_hours: e.target.value })
                }
                placeholder={t('admin.tasks.submission_period_placeholder')}
                min={1}
              />
            </div>

            {/* File tasks always have the switch; notebook tasks only in workspace rounds */}
            {editingTask && isAdmin && (editingTask.evaluation_mode === 'file' || workspacesOn) && (
              <div
                className="bg-slate-900/50 p-4 rounded-xl border border-white/5"
                data-testid="emergency-upload"
              >
                <ToggleField
                  label={t('admin.tasks.emergency.label')}
                  id="task-emergency-upload"
                  checked={editingTask.emergency_upload_enabled}
                  disabled={emergencyBusy}
                  onChange={(e) => onToggleEmergency(e.target.checked)}
                />
                <p className="text-[11px] text-slate-500 mt-2">{t('admin.tasks.emergency.hint')}</p>
              </div>
            )}
          </div>
        )}

        {/* TAB: EVALUATION */}
        {shownTab === 'evaluation' && (
          <div className="animate-fadein flex flex-col gap-6">
            {scoringLocked && (
              <Notice tone="warning">
                <span data-testid="scoring-locked">{t('admin.tasks.scoring_locked')}</span>
              </Notice>
            )}
            {/* Once competitors have submitted, the server refuses scoring changes */}
            <fieldset
              disabled={scoringLocked}
              className="flex flex-col gap-6 min-w-0 border-0 p-0 m-0"
            >
              <div className="grid bg-slate-900/40 p-5 rounded-xl border border-white/5">
                <div className="flex flex-col gap-2">
                  <div className="flex justify-between items-center">
                    <label className="text-xs font-semibold text-slate-300 uppercase tracking-wide">
                      {t('admin.tasks.public_eval_split_percentage', {
                        percentage: taskForm.public_eval_percentage,
                      })}
                    </label>
                    <span className="text-xs font-bold text-indigo-400">
                      {taskForm.public_eval_percentage}%
                    </span>
                  </div>
                  <input
                    type="range"
                    min="0"
                    max="100"
                    value={taskForm.public_eval_percentage}
                    onChange={(e) =>
                      setTaskForm({
                        ...taskForm,
                        public_eval_percentage: parseInt(e.target.value) || 0,
                      })
                    }
                    className="w-full accent-indigo-500 h-2 bg-slate-950 rounded-lg cursor-pointer border border-white/5 mt-2"
                  />
                </div>
              </div>

              {/* CUSTOM EVALUATOR SCRIPT */}
              <div className="flex flex-col gap-4 border border-violet-500/20 p-5 bg-violet-950/10 rounded-xl">
                <div className="flex justify-between items-center">
                  <h3 className="text-sm font-bold text-violet-300">
                    {t('admin.tasks.custom_evaluator_script')}
                  </h3>
                </div>
                <p className="text-xs text-slate-400">{t('admin.tasks.custom_evaluator_desc')}</p>
                {evaluatorLocked && (
                  <Notice tone="info">{t('admin.tasks.hidden_files_admin_only')}</Notice>
                )}

                {/* Existing Evaluator (editing) */}
                {editingTask?.evaluator_script_path && !evaluatorScript && !evaluatorDeleted && (
                  <div className="flex items-center justify-between p-3 bg-slate-950 border border-violet-500/15 rounded-lg text-xs">
                    <div className="flex items-center gap-2 min-w-0 flex-1">
                      <FileText size={16} className="text-violet-400 shrink-0" />
                      <div className="min-w-0 flex-1">
                        <span className="truncate text-slate-200 font-semibold font-mono block">
                          evaluator.py
                        </span>
                        {editingTask.evaluator_metric_name && (
                          <span className="text-violet-400 text-[10px] font-mono">
                            {editingTask.evaluator_metric_name}
                          </span>
                        )}
                      </div>
                    </div>
                    {!evaluatorLocked && (
                      <button
                        type="button"
                        onClick={() => {
                          setEvaluatorDeleted(true);
                          setEvaluatorMetricName('');
                          setEvalParsedData(null);
                          removeMetricFromConfig(editingTask?.evaluator_metric_name);
                        }}
                        className="inline-flex items-center justify-center min-h-8 min-w-8 text-red-400 hover:text-red-300 hover:bg-red-400/10 p-1.5 rounded-lg transition-colors ml-2"
                        aria-label={t('common.remove_file', {
                          name: t('admin.tasks.custom_evaluator_script'),
                        })}
                      >
                        <X size={14} />
                      </button>
                    )}
                  </div>
                )}

                {/* Replace / Upload */}
                {!evaluatorLocked &&
                  (!editingTask?.evaluator_script_path || evaluatorDeleted) &&
                  !evaluatorScript && (
                    <FileDropZone
                      accept=".py"
                      onFiles={([file]) => {
                        setEvaluatorScript(file);
                        setEvaluatorDeleted(false);
                      }}
                      className="border-2 border-dashed border-slate-700/50 rounded-xl p-6 text-center hover:border-violet-500/30 focus-within:border-violet-500/60 transition-colors cursor-pointer flex flex-col items-center gap-2"
                      draggingClassName="!border-violet-500/60"
                    >
                      <FileText size={24} className="text-slate-500" />
                      <span className="text-xs text-slate-400 font-medium">
                        {t('admin.tasks.custom_evaluator_upload_label')}
                      </span>
                      <span className="text-[10px] text-slate-500">.py</span>
                    </FileDropZone>
                  )}

                {/* Newly selected evaluator script */}
                {evaluatorScript && (
                  <div className="flex flex-col gap-2">
                    <div className="flex items-center justify-between p-3 bg-slate-950 border border-emerald-500/15 rounded-lg text-xs">
                      <div className="flex items-center gap-2 min-w-0 flex-1">
                        <FileText size={16} className="text-emerald-400 shrink-0" />
                        <div className="min-w-0 flex-1">
                          <span className="truncate text-slate-200 font-semibold font-mono block">
                            {evaluatorScript.name}
                          </span>
                          <span className="text-slate-500 text-[10px]">
                            {(evaluatorScript.size / 1024).toFixed(1)} KB
                          </span>
                        </div>
                      </div>
                      <button
                        type="button"
                        onClick={() => {
                          setEvaluatorScript(null);
                          setEvaluatorMetricName('');
                          setEvalParsedData(null);
                          removeMetricFromConfig(evaluatorMetricName);
                        }}
                        className="inline-flex items-center justify-center min-h-8 min-w-8 rounded text-slate-500 hover:text-rose-400 transition-colors ml-2"
                        aria-label={t('common.remove_file', { name: evaluatorScript.name })}
                      >
                        <X size={14} />
                      </button>
                    </div>
                    {/* Read file content preview */}
                    <ScriptPreview file={evaluatorScript} onParsed={handleScriptParsed} />
                  </div>
                )}
              </div>

              {evalContent}
            </fieldset>
          </div>
        )}

        {/* TAB: SANDBOX */}
        {shownTab === 'sandbox' && (
          <div className="animate-fadein flex flex-col gap-8">
            <div className="flex flex-col gap-4">
              <h3 className="text-sm font-bold text-slate-200 uppercase tracking-wider mb-2">
                {t('admin.tasks.resource_limits')}
              </h3>
              <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-5">
                <InputField
                  label={t('admin.tasks.override_ram')}
                  type="number"
                  value={taskForm.ram_limit_mb}
                  onChange={(e) => setTaskForm({ ...taskForm, ram_limit_mb: e.target.value })}
                  placeholder={t('admin.tasks.ram_limit_placeholder')}
                  min={128}
                  max={8192}
                />
                <InputField
                  label={t('admin.tasks.override_timeout')}
                  type="number"
                  value={taskForm.time_limit_sec}
                  onChange={(e) => setTaskForm({ ...taskForm, time_limit_sec: e.target.value })}
                  placeholder={t('admin.tasks.time_limit_placeholder')}
                  min={1}
                />
                <div className="flex items-center h-full pt-5">
                  <div className="bg-slate-900/50 p-3 w-full rounded-xl border border-white/5 h-full flex flex-col justify-center">
                    <ToggleField
                      label={t('admin.tasks.requires_gpu_worker_node')}
                      id="task-gpu-req"
                      checked={taskForm.gpu_required}
                      onChange={(e) => setTaskForm({ ...taskForm, gpu_required: e.target.checked })}
                    />
                    {taskForm.gpu_required && <GpuWorkerHint isAdmin={isAdmin} />}
                  </div>
                </div>
              </div>
            </div>

            <div className="flex flex-col gap-4 border-t border-white/5 pt-6">
              <h3 className="text-sm font-bold text-slate-200 uppercase tracking-wider mb-2">
                {t('admin.tasks.ast_security_rules')}
              </h3>
              <div className="flex flex-col md:flex-row gap-5 mb-4">
                <div className="bg-slate-900/50 p-4 w-full rounded-xl border border-white/5">
                  <ToggleField
                    label={t('admin.tasks.ban_magic_commands')}
                    id="rule-magic"
                    checked={taskForm.ban_magic_commands}
                    onChange={(e) =>
                      setTaskForm({ ...taskForm, ban_magic_commands: e.target.checked })
                    }
                  />
                  <p className="text-[11px] text-slate-500 mt-2">
                    {t('admin.tasks.ban_magic_desc')}
                  </p>
                </div>
              </div>

              <div className="grid grid-cols-1 md:grid-cols-2 gap-5">
                <InputField
                  label={t('admin.tasks.banned_libraries')}
                  value={taskForm.banned_imports}
                  onChange={(e) => setTaskForm({ ...taskForm, banned_imports: e.target.value })}
                  placeholder={t('admin.tasks.banned_libraries_placeholder')}
                />
                <InputField
                  label={t('admin.tasks.whitelisted_libraries_label')}
                  value={taskForm.whitelisted_imports}
                  onChange={(e) =>
                    setTaskForm({ ...taskForm, whitelisted_imports: e.target.value })
                  }
                  placeholder={t('admin.tasks.whitelisted_libraries_placeholder')}
                />
              </div>
            </div>
          </div>
        )}

        {/* TAB: ENVIRONMENT */}
        {shownTab === 'environment' && (
          <div className="animate-fadein flex flex-col gap-8">
            {!fileMode && (
              <div className="flex flex-col gap-4 bg-slate-900/30 p-6 rounded-2xl border border-white/5">
                <div className="flex items-center gap-3 mb-2">
                  <div className="bg-blue-500/20 p-2 rounded-lg">
                    <Package className="w-5 h-5 text-blue-400" />
                  </div>
                  <h3 className="text-sm font-bold text-slate-200 uppercase tracking-wider">
                    {t('admin.tasks.docker_sandbox')}
                  </h3>
                </div>
                <p className="text-xs text-slate-400 mb-4">
                  {t('admin.tasks.docker_sandbox_desc')}
                </p>

                <InputField
                  label={t('admin.tasks.base_image')}
                  value={taskForm.base_docker_image}
                  onChange={(e) => setTaskForm({ ...taskForm, base_docker_image: e.target.value })}
                  placeholder={t('admin.tasks.base_image_placeholder')}
                  error={errors.base_docker_image}
                />
                <InputField
                  label={t('admin.tasks.apt_packages')}
                  value={taskForm.apt_packages}
                  onChange={(e) => setTaskForm({ ...taskForm, apt_packages: e.target.value })}
                  placeholder={t('admin.tasks.apt_packages_placeholder')}
                  error={errors.apt_packages}
                />
                <InputField
                  multiline
                  label={t('admin.tasks.pip_requirements')}
                  value={taskForm.pip_requirements}
                  onChange={(e) => setTaskForm({ ...taskForm, pip_requirements: e.target.value })}
                  placeholder={t('admin.tasks.pip_requirements_placeholder')}
                  error={errors.pip_requirements}
                  rows={4}
                />
              </div>
            )}

            <HfDataSection
              task={editingTask}
              file={hfZipFile}
              onFileChange={setHfZipFile}
              removeMarked={hfZipDeleted}
              onToggleRemove={onToggleHfZipDeleted}
              locked={published}
              busy={uploadItems.some(isActive)}
            />
          </div>
        )}

        {/* TAB: FILES */}
        {shownTab === 'files' && (
          <div className="animate-fadein grid grid-cols-1 lg:grid-cols-2 gap-6">
            {/* PUBLIC: shipped to every student */}
            <div
              className="bg-slate-900/40 p-6 rounded-2xl border border-white/5 flex flex-col gap-4"
              data-testid="public-files"
            >
              {published ? (
                <>
                  <h3 className="text-sm font-bold text-slate-200 uppercase tracking-wider">
                    {t('admin.tasks.public_files')}
                  </h3>
                  <Notice tone="info">{t('admin.tasks.public_files_locked')}</Notice>
                </>
              ) : (
                <FileUploader
                  files={[...(baselineFile ? [baselineFile] : []), ...taskFiles]}
                  onChange={(newFilesOrFn) => {
                    const resolvedFiles =
                      typeof newFilesOrFn === 'function'
                        ? newFilesOrFn([...(baselineFile ? [baselineFile] : []), ...taskFiles])
                        : newFilesOrFn;
                    // The server always hides these names, so they belong in the hidden list
                    const hidden = resolvedFiles.filter(
                      (f) => uploadVisibility(f.name, 'public') === 'hidden',
                    );
                    if (hidden.length > 0) {
                      setHiddenFiles((prev) => [
                        ...prev.filter((f) => !hidden.some((h) => h.name === f.name)),
                        ...hidden,
                      ]);
                    }
                    const publicFiles = resolvedFiles.filter((f) => !hidden.includes(f));
                    const ipynb = publicFiles.filter((f) => f.name.endsWith('.ipynb'));
                    if (ipynb.length > 0) {
                      const chosen = ipynb[ipynb.length - 1];
                      setBaselineFile(chosen);
                      if (editingTask) {
                        setEditingTask({ ...editingTask, baselineDeleted: false });
                      }
                      const otherIpynbs = ipynb.slice(0, ipynb.length - 1);
                      const nonIpynb = publicFiles.filter((f) => !f.name.endsWith('.ipynb'));
                      setTaskFiles([...nonIpynb, ...otherIpynbs]);
                    } else {
                      setBaselineFile(null);
                      setTaskFiles(publicFiles);
                    }
                  }}
                  multiple
                  accept={PUBLIC_ACCEPT}
                  label={t('admin.tasks.public_files')}
                  description={t(
                    fileMode
                      ? 'admin.tasks.public_files_desc_file'
                      : 'admin.tasks.public_files_desc',
                  )}
                  hideFileList={true}
                  error={[errors.files, errors.baseline].filter(Boolean).join(' ')}
                />
              )}

              <div className="flex flex-col gap-3 border-t border-white/5 pt-4">
                <div className="flex justify-between items-center gap-2">
                  <h4 className="text-xs font-bold text-slate-200 uppercase tracking-wider">
                    {t(fileMode ? 'admin.tasks.starter_notebook' : 'admin.tasks.baseline_code')}
                  </h4>
                  {fileMode ? (
                    <span className="text-[10px] text-slate-400">{t('admin.tasks.optional')}</span>
                  ) : (
                    <RequiredBadge
                      ready={hasBaselineNotebook}
                      missingLabel={t('admin.tasks.missing_baseline')}
                    />
                  )}
                </div>
                {fileMode && (
                  <p className="text-[11px] text-slate-500">
                    {t('admin.tasks.starter_notebook_desc')}
                  </p>
                )}

                {existingBaselineName && !baselineFile && (
                  <div
                    className={`flex items-center justify-between p-3 rounded-lg text-xs transition-colors ${
                      editingTask.baselineDeleted
                        ? 'bg-red-500/10 border border-red-500/20'
                        : 'bg-slate-950 border border-indigo-500/15'
                    }`}
                  >
                    <div className="flex items-center gap-2 min-w-0 flex-1">
                      <FileText
                        size={16}
                        className={editingTask.baselineDeleted ? 'text-red-400' : 'text-indigo-400'}
                      />
                      <span
                        className={`truncate flex-1 font-mono ${
                          editingTask.baselineDeleted
                            ? 'line-through text-slate-500'
                            : 'text-indigo-300 font-semibold'
                        }`}
                      >
                        {existingBaselineName}
                      </span>
                    </div>
                    {!published && (
                      <button
                        type="button"
                        onClick={() =>
                          setEditingTask({
                            ...editingTask,
                            baselineDeleted: !editingTask.baselineDeleted,
                          })
                        }
                        className={`text-xs px-3 py-1.5 rounded font-bold transition-colors ml-2 ${
                          editingTask.baselineDeleted
                            ? 'bg-slate-800 text-slate-300 hover:bg-slate-700'
                            : 'bg-red-500/20 text-red-400 hover:bg-red-500/30'
                        }`}
                      >
                        {editingTask.baselineDeleted
                          ? t('admin.tasks.undo_delete')
                          : t('admin.stages.delete')}
                      </button>
                    )}
                  </div>
                )}

                {baselineFile && (
                  <div className="flex items-center justify-between p-3 bg-slate-950 border border-emerald-500/15 rounded-lg text-xs">
                    <div className="flex items-center gap-2 min-w-0 flex-1">
                      <FileText size={16} className="text-emerald-400" />
                      <span className="truncate flex-1 text-slate-200 font-semibold font-mono">
                        {baselineFile.name}
                      </span>
                      <span className="text-slate-500 text-[10px]">
                        {(baselineFile.size / 1024).toFixed(1)} KB
                      </span>
                    </div>
                    <button
                      type="button"
                      onClick={() => setBaselineFile(null)}
                      className="inline-flex items-center justify-center min-h-8 min-w-8 rounded text-slate-500 hover:text-rose-400 transition-colors ml-2"
                      aria-label={t('common.remove_file', { name: baselineFile.name })}
                    >
                      <X size={14} />
                    </button>
                  </div>
                )}

                {!fileMode && !hasBaselineNotebook && (
                  <p className="text-xs text-slate-500 italic py-2">
                    {t('admin.tasks.baseline_required_help')}
                  </p>
                )}

                {availableIpynbs.length > 1 && (
                  <div className="flex flex-col gap-2 mt-2 border-t border-white/5 pt-4">
                    <label className="text-[11px] font-bold text-slate-400 uppercase tracking-wider">
                      {t('admin.tasks.select_active_baseline', 'Select Active Baseline Notebook')}
                    </label>
                    <div className="flex flex-col gap-2">
                      {availableIpynbs.map((name) => {
                        const isActive = baselineFile
                          ? baselineFile.name === name
                          : !editingTask?.baselineDeleted && existingBaselineName === name;
                        return (
                          <label
                            key={name}
                            className={`flex items-center gap-3 p-3 rounded-lg border text-xs cursor-pointer transition-all ${
                              isActive
                                ? 'bg-indigo-600/10 border-indigo-500/50 text-indigo-300'
                                : 'bg-slate-950 border-white/5 text-slate-400 hover:text-slate-200'
                            }`}
                          >
                            <input
                              type="radio"
                              name="active-baseline-notebook"
                              checked={isActive}
                              onChange={() => {
                                handleSelectActiveBaseline(name);
                              }}
                              className="accent-indigo-500"
                            />
                            <span className="font-mono truncate flex-1">{name}</span>
                          </label>
                        );
                      })}
                    </div>
                  </div>
                )}
              </div>

              <div className="flex flex-col gap-2 border-t border-white/5 pt-4">
                <h4 className="text-xs font-bold text-slate-200 uppercase tracking-wider">
                  {t('admin.tasks.other_public_files')}
                </h4>
                <FileRows
                  existing={existingPublic}
                  deleted={deletedNames}
                  onToggleDelete={toggleDelete}
                  added={taskFiles}
                  onRemove={(idx) => setTaskFiles((prev) => prev.filter((_, i) => i !== idx))}
                  locked={published}
                />
                {taskFiles.length === 0 && existingPublic.length === 0 && (
                  <p className="text-xs text-slate-500 italic">
                    {t('admin.tasks.no_public_files')}
                  </p>
                )}
              </div>
            </div>

            {/* HIDDEN: scoring only, never shipped to students */}
            <div
              className="bg-slate-900/40 p-6 rounded-2xl border border-white/5 flex flex-col gap-4"
              data-testid="hidden-files"
            >
              {published && !isAdmin ? (
                <>
                  <h3 className="text-sm font-bold text-slate-200 uppercase tracking-wider">
                    {t('admin.tasks.hidden_files')}
                  </h3>
                  <Notice tone="info">{t('admin.tasks.hidden_files_admin_only')}</Notice>
                </>
              ) : (
                <FileUploader
                  files={hiddenFiles}
                  onChange={setHiddenFiles}
                  multiple
                  accept={HIDDEN_ACCEPT}
                  label={t('admin.tasks.hidden_files')}
                  description={t(
                    fileMode
                      ? 'admin.tasks.hidden_files_desc_file'
                      : 'admin.tasks.hidden_files_desc',
                  )}
                  hideFileList={true}
                  error={errors.hidden_files}
                />
              )}

              <div className="flex flex-wrap gap-2">
                <RequiredBadge
                  ready={hasLabels}
                  missingLabel={t('admin.tasks.missing_labels_parquet')}
                  readyLabel={t('admin.tasks.file_ready', { file: LABELS_FILE })}
                />
                {fileMode && (
                  <RequiredBadge
                    ready={hasBaselineSubmission}
                    missingLabel={t('admin.tasks.missing_baseline_submission')}
                    readyLabel={t('admin.tasks.file_ready', { file: BASELINE_SUBMISSION_FILE })}
                  />
                )}
              </div>

              <FileRows
                existing={existingHidden}
                deleted={deletedNames}
                onToggleDelete={toggleDelete}
                added={hiddenFiles}
                onRemove={(idx) => setHiddenFiles((prev) => prev.filter((_, i) => i !== idx))}
                locked={published && !isAdmin}
              />

              {published && (
                <InputField
                  label={t('admin.tasks.hidden_reason')}
                  value={taskForm.reason}
                  onChange={(e) => setTaskForm({ ...taskForm, reason: e.target.value })}
                  disabled={!isAdmin}
                  required={isAdmin && needsReason}
                  error={errors.reason}
                  hint={t(
                    isAdmin
                      ? 'admin.tasks.hidden_reason_hint'
                      : 'admin.tasks.hidden_reason_jury_hint',
                  )}
                />
              )}
            </div>
          </div>
        )}
      </div>
    </FormView>
  );
}

function countBracketsInString(str, depth) {
  let d = depth;
  for (let j = 0; j < str.length; j++) {
    const ch = str[j];
    if (ch === '"' || ch === "'") {
      const quote = ch;
      j++;
      while (j < str.length && str[j] !== quote) {
        if (str[j] === '\\') j++;
        j++;
      }
    } else {
      if (ch === '[' || ch === '{') d++;
      if (ch === ']' || ch === '}') d--;
    }
  }
  return d;
}

function parsePythonValue(text, varName) {
  const lines = text.split('\n');
  const startIdx = lines.findIndex((l) => new RegExp(`^\\s*${varName}\\s*=`).test(l));
  if (startIdx === -1) return null;

  let bracketDepth = 0;
  let jsonLines = [];
  let started = false;

  for (let i = startIdx; i < lines.length; i++) {
    const line = lines[i];
    if (!started) {
      const eqIdx = line.indexOf('=');
      const afterEq = line.substring(eqIdx + 1).trim();
      if (afterEq) {
        jsonLines.push(afterEq);
        bracketDepth = countBracketsInString(afterEq, bracketDepth);
        started = true;
      }
    } else {
      jsonLines.push(line);
      bracketDepth = countBracketsInString(line, bracketDepth);
    }
    if (started && bracketDepth <= 0) break;
  }

  const valueStr = jsonLines.join('\n').trim();
  if (!valueStr) return null;

  const cleaned = valueStr.replace(/,\s*([\]}])/g, '$1').replace(/\s*#[^\n]*/g, '');

  try {
    return JSON.parse(cleaned);
  } catch {
    const pyToJson = cleaned
      .replace(/\bTrue\b/g, 'true')
      .replace(/\bFalse\b/g, 'false')
      .replace(/\bNone\b/g, 'null');
    try {
      return JSON.parse(pyToJson);
    } catch {
      return null;
    }
  }
}

function extractReturnKeys(text) {
  const returnMatch = text.match(/return\s*\{([^}]+)\}/);
  if (!returnMatch) return [];
  return returnMatch[1]
    .split(',')
    .map((k) => {
      const m = k.match(/["']([^"']+)["']/);
      return m ? m[1] : null;
    })
    .filter(Boolean);
}

function ScriptPreview({ file, onParsed }) {
  const { t } = useTranslation();
  const [content, setContent] = useState('');
  const [parsed, setParsed] = useState(null);
  const [errors, setErrors] = useState([]);
  const [options, setOptions] = useState({});

  useEffect(() => {
    if (!file) return;
    setErrors([]);
    setParsed(null);
    setOptions({});
    const reader = new FileReader();
    reader.onload = (e) => {
      const text = e.target.result;
      if (typeof text !== 'string') return;
      setContent(text);

      const metricName = text.match(/^METRIC_NAME\s*=\s*["']([^"']+)["']/m)?.[1] || '';
      const subCols = parsePythonValue(text, 'SUBMISSION_COLUMNS');
      const lblCols = parsePythonValue(text, 'LABELS_COLUMNS');
      const opts = parsePythonValue(text, 'EVALUATOR_OPTIONS');
      const returnKeys = extractReturnKeys(text);

      const errs = [];
      if (!metricName) errs.push(t('admin.tasks.evaluator_err_missing_metric_name'));
      if (!subCols) errs.push(t('admin.tasks.evaluator_err_missing_sub_columns'));
      if (!lblCols) errs.push(t('admin.tasks.evaluator_err_missing_lbl_columns'));

      const data = {
        metricName,
        subCols: subCols || [],
        lblCols: lblCols || [],
        options: opts || {},
        returnKeys,
      };
      setParsed(data);
      setOptions(opts || {});
      setErrors(errs);
      if (onParsed) onParsed(errs.length === 0 ? data : null);
    };
    reader.readAsText(file);
  }, [file, onParsed]); // eslint-disable-line react-hooks/exhaustive-deps

  const handleOptionChange = (key, value) => {
    const next = { ...options, [key]: value };
    setOptions(next);
    if (onParsed) {
      const data = parsed ? { ...parsed, options: next } : null;
      onParsed(data);
    }
  };

  if (!content) return null;

  const metricWarning =
    parsed?.metricName &&
    parsed.returnKeys.length > 0 &&
    !parsed.returnKeys.includes(parsed.metricName)
      ? t('admin.tasks.evaluator_err_metric_not_in_return', {
          name: parsed.metricName,
          keys: parsed.returnKeys.join(', '),
        })
      : null;

  return (
    <div className="flex flex-col gap-3">
      {/* Validation errors */}
      {errors.length > 0 && (
        <div className="bg-red-500/10 border border-red-500/20 rounded-lg p-3 text-xs text-red-400">
          {errors.map((e, i) => (
            <div key={i}>{e}</div>
          ))}
        </div>
      )}

      {/* Warning if METRIC_NAME not in return keys */}
      {metricWarning && (
        <div className="bg-amber-500/10 border border-amber-500/20 rounded-lg p-3 text-xs text-amber-400">
          {metricWarning}
        </div>
      )}

      {/* Syntax-highlighted code */}
      {parsed?.metricName && (
        <div className="flex items-center gap-2 px-3 py-2 bg-violet-500/10 border border-violet-500/20 rounded-t-lg">
          <span className="text-[10px] text-slate-400 uppercase tracking-wider">
            {t('admin.tasks.evaluator_metric_label')}:
          </span>
          <span className="text-xs font-mono font-bold text-violet-300">{parsed.metricName}</span>
        </div>
      )}
      <div className="rounded-lg border border-white/5 overflow-hidden">
        <CodeHighlight code={content} language="python" maxHeight="360px" />
      </div>

      {/* Column cards */}
      {parsed?.subCols?.length > 0 && parsed?.lblCols?.length > 0 && (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <div className="rounded-xl border border-indigo-500/20 bg-slate-950/60 overflow-hidden">
            <div className="bg-indigo-500/10 px-4 py-3 border-b border-indigo-500/20">
              <span className="text-sm font-semibold text-indigo-300">submission.parquet</span>
              <span className="text-[10px] text-slate-500 ml-3">
                {t('admin.tasks.evaluator_columns_count', { count: parsed.subCols.length })}
              </span>
            </div>
            <div className="divide-y divide-white/5">
              {parsed.subCols.map((col, i) => (
                <div key={i} className="flex items-center gap-2 px-4 py-2.5 text-xs">
                  <code className="text-emerald-300 font-semibold">{col.name}</code>
                  <span className="text-slate-500 bg-slate-900/60 px-1.5 py-0.5 rounded text-[10px] font-mono">
                    {col.type}
                  </span>
                </div>
              ))}
            </div>
          </div>
          <div className="rounded-xl border border-emerald-500/20 bg-slate-950/60 overflow-hidden">
            <div className="bg-emerald-500/10 px-4 py-3 border-b border-emerald-500/20">
              <span className="text-sm font-semibold text-emerald-300">labels.parquet</span>
              <span className="text-[10px] text-slate-500 ml-3">
                {t('admin.tasks.evaluator_columns_count', { count: parsed.lblCols.length })}
              </span>
            </div>
            <div className="divide-y divide-white/5">
              {parsed.lblCols.map((col, i) => (
                <div key={i} className="flex items-center gap-2 px-4 py-2.5 text-xs">
                  <code className="text-emerald-300 font-semibold">{col.name}</code>
                  <span className="text-slate-500 bg-slate-900/60 px-1.5 py-0.5 rounded text-[10px] font-mono">
                    {col.type}
                  </span>
                </div>
              ))}
            </div>
          </div>
        </div>
      )}

      {/* Options editor */}
      {Object.keys(options).length > 0 && (
        <div className="flex flex-col gap-2 p-3 bg-slate-950/60 rounded-xl border border-white/5">
          <span className="text-[10px] text-slate-400 uppercase tracking-wider font-medium">
            {t('admin.tasks.options_label')}
          </span>
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2">
            {Object.entries(options).map(([key, val]) => (
              <div key={key} className="flex items-center gap-2">
                <span className="text-[11px] text-slate-400 font-mono w-24 shrink-0">{key}</span>
                <input
                  type={typeof val === 'number' ? 'number' : 'text'}
                  value={val}
                  onChange={(e) =>
                    handleOptionChange(
                      key,
                      typeof val === 'number' ? parseFloat(e.target.value) : e.target.value,
                    )
                  }
                  className="w-full text-xs bg-slate-900 border border-white/10 rounded-md text-slate-200 py-1 px-2 focus:outline-none focus:ring-1 focus:ring-indigo-500 placeholder-slate-600"
                />
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
