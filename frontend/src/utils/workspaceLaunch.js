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
