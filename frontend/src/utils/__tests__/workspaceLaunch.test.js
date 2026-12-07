import { describe, it, expect, vi, afterEach } from 'vitest';
import {
  openWorkspaceWindow,
  postLaunchForm,
  rememberHubLogout,
  takeHubLogoutUrl,
} from '../workspaceLaunch';

function blankTab() {
  return {
    document: document.implementation.createHTMLDocument(''),
    focus: vi.fn(),
    opener: window,
  };
}

describe('openWorkspaceWindow', () => {
  afterEach(() => vi.restoreAllMocks());

  it('opens a new blank tab, cuts its opener and writes the waiting message', () => {
    const win = blankTab();
    const open = vi.spyOn(window, 'open').mockReturnValue(/** @type {any} */ (win));
    expect(openWorkspaceWindow('Opening your workspace...')).toBe(win);
    expect(open).toHaveBeenCalledWith('', '_blank');
    expect(win.opener).toBeNull();
    expect(win.document.title).toBe('Opening your workspace...');
    expect(win.document.body.textContent).toBe('Opening your workspace...');
    expect(win.focus).toHaveBeenCalled();
  });

  it('reports a blocked pop-up', () => {
    vi.spyOn(window, 'open').mockReturnValue(null);
    expect(openWorkspaceWindow('Opening')).toBeNull();
  });
});

describe('postLaunchForm', () => {
  afterEach(() => vi.restoreAllMocks());

  it('POSTs the token from inside the new tab, with no target and the Origin kept', () => {
    const forms = [];
    vi.spyOn(HTMLFormElement.prototype, 'submit').mockImplementation(function submit() {
      forms.push(this);
    });
    const win = blankTab();
    postLaunchForm(/** @type {any} */ (win), {
      launch_url: 'https://hub.example/hub/launch',
      launch_token: 'tok',
    });
    expect(forms).toHaveLength(1);
    const form = forms[0];
    expect(form.ownerDocument).toBe(win.document);
    expect(form.method.toLowerCase()).toBe('post');
    expect(form.action).toBe('https://hub.example/hub/launch');
    expect(form.target).toBe('');
    expect(form.getAttribute('rel')).toBeNull();
    const input = form.querySelector('input[name=launch_token]');
    expect(input.type).toBe('hidden');
    expect(input.value).toBe('tok');
    expect(document.querySelector('form')).toBeNull();
  });
});

describe('Hub logout', () => {
  afterEach(() => vi.restoreAllMocks());

  /** Keep localStorage in a Map for one test. */
  function memoryStorage() {
    const stored = new Map();
    vi.mocked(localStorage.setItem).mockImplementation((key, value) => stored.set(key, value));
    vi.mocked(localStorage.getItem).mockImplementation((key) => stored.get(key) ?? null);
    vi.mocked(localStorage.removeItem).mockImplementation((key) => stored.delete(key));
    return stored;
  }

  it.each(['https://hub.example/base/hub/launch', 'https://hub.example/base/hub/launch/'])(
    'remembers the Hub logout of %s, for one logout',
    (launchUrl) => {
      memoryStorage();
      vi.spyOn(HTMLFormElement.prototype, 'submit').mockImplementation(() => {});
      expect(takeHubLogoutUrl()).toBeNull();
      postLaunchForm(/** @type {any} */ (blankTab()), {
        launch_url: launchUrl,
        launch_token: 'tok',
      });
      expect(takeHubLogoutUrl()).toBe('https://hub.example/base/hub/logout');
      expect(takeHubLogoutUrl()).toBeNull();
    },
  );

  it('never follows a stored URL that is not http(s)', () => {
    const stored = memoryStorage();
    rememberHubLogout('javascript:alert(1)');
    expect(stored.size).toBe(0);
    stored.set('lavbench.hubLogoutUrl', 'javascript:alert(1)');
    expect(takeHubLogoutUrl()).toBeNull();
    expect(stored.size).toBe(0);
  });
});
