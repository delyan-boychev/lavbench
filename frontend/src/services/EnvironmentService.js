import api from './ApiService.js';

const environmentPath = (challengeId, environmentId) =>
  `/challenges/${challengeId}/environments/${environmentId}`;

const EnvironmentService = {
  /** @type {(challengeId: string) => Promise<{ ok: boolean, status: number, data: any }>} */
  list: (challengeId) => api.get(`/challenges/${challengeId}/environments`),
  getCatalog: () => api.get('/environment/images'),
  publish: (challengeId, environmentId) =>
    api.post(`${environmentPath(challengeId, environmentId)}/publish`),
  extend: (challengeId, environmentId, body) =>
    api.post(`${environmentPath(challengeId, environmentId)}/extension`, body),
  getWorkspaces: (challengeId, environmentId) =>
    api.get(`${environmentPath(challengeId, environmentId)}/workspaces`),
  liveUrl: (challengeId) => `/api/challenges/${challengeId}/environment/live`,
  getForTask: (taskId) => api.get(`/tasks/${taskId}/environment`),
  launch: (taskId) => api.post(`/tasks/${taskId}/environment/launch`),
  getBuilds: (challengeId) => api.get(`/challenges/${challengeId}/environment-builds`),
  putCompetitionBuild: (challengeId, body) =>
    api.put(`/challenges/${challengeId}/environment-builds/competition`, body),
  putStageBuild: (challengeId, stageId, body) =>
    api.put(`/challenges/${challengeId}/stages/${stageId}/environment-build`, body),
  deleteStageBuild: (challengeId, stageId) =>
    api.delete(`/challenges/${challengeId}/stages/${stageId}/environment-build`),
  lookupPackage: (name, options) =>
    api.get(`/environment-builds/packages/${encodeURIComponent(name)}`, options),
  lookupHf: (kind, repoId, options) =>
    api.get(
      `/environment-builds/hf/${kind}/${repoId.split('/').map(encodeURIComponent).join('/')}`,
      options,
    ),
  putHfAssets: (challengeId, stageId, assets) =>
    api.put(
      stageId
        ? `/challenges/${challengeId}/stages/${stageId}/environment-build/hf-assets`
        : `/challenges/${challengeId}/environment-builds/competition/hf-assets`,
      { assets },
    ),
  downloadHf: (challengeId, stageId) =>
    api.post(
      stageId
        ? `/challenges/${challengeId}/stages/${stageId}/environment-build/hf-download`
        : `/challenges/${challengeId}/environment-builds/competition/hf-download`,
    ),
};

export default EnvironmentService;
