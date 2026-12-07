/**
 * Open a new tab for the workspace; call it before any await so pop-up blockers allow it.
 * @param {string} [message] Shown in the blank tab while the launch request runs
 * @returns {Window | null} null when the browser blocked the tab
 */
export function openWorkspaceWindow(message = '') {
  const win = window.open('', '_blank');
  if (!win) return null;
  // The Hub page must not reach back into LavBench
  win.opener = null;
  if (message) {
    win.document.title = message;
    win.document.body.textContent = message;
  }
  win.focus();
  return win;
}

/**
 * Hand the single-use launch token to the Hub with a form POST submitted inside the new tab.
 * Browsers cannot find a tab by name once its opener is cut, so the form never targets one.
 * @param {Window} win The tab from openWorkspaceWindow, still on about:blank
 * @param {{ launch_url: string, launch_token: string }} launch
 */
export function postLaunchForm(win, launch) {
  rememberHubLogout(launch.launch_url);
  const doc = win.document;
  const form = doc.createElement('form');
  form.method = 'POST';
  form.action = launch.launch_url;
  // No rel="noreferrer": the Hub refuses a launch whose Origin is null
  const token = doc.createElement('input');
  token.type = 'hidden';
  token.name = 'launch_token';
  token.value = launch.launch_token;
  form.appendChild(token);
  doc.body.appendChild(form);
  form.submit();
}

// The Hub this browser signed in to, so LavBench's logout can end that session too
const HUB_LOGOUT_KEY = 'lavbench.hubLogoutUrl';

/**
 * The URL when it is http(s), so nothing else is ever navigated to.
 * @param {string | null} value
 * @returns {URL | null}
 */
function httpUrl(value) {
  try {
    const url = new URL(value ?? '');
    return url.protocol === 'https:' || url.protocol === 'http:' ? url : null;
  } catch {
    return null;
  }
}

/**
 * Keep JupyterHub's standard logout URL, `<hub>/hub/logout`, from the launch endpoint
 * `<hub>/hub/launch`, with or without a trailing slash.
 * @param {string} launchUrl
 */
export function rememberHubLogout(launchUrl) {
  const url = httpUrl(launchUrl);
  if (!url) return;
  url.pathname = url.pathname.replace(/\/+$/, '').replace(/[^/]*$/, 'logout');
  url.search = '';
  url.hash = '';
  try {
    localStorage.setItem(HUB_LOGOUT_KEY, url.href);
  } catch {
    /* without storage the Hub session ends only with the browser */
  }
}

/**
 * The Hub logout URL this browser kept, removed so it is followed once; null when none.
 * @returns {string | null}
 */
export function takeHubLogoutUrl() {
  try {
    const stored = localStorage.getItem(HUB_LOGOUT_KEY);
    localStorage.removeItem(HUB_LOGOUT_KEY);
    return httpUrl(stored)?.href ?? null;
  } catch {
    return null;
  }
}
