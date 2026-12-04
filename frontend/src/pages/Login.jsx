import React, { useState, useEffect, useRef } from 'react';
import { useLocation, useNavigate } from 'react-router';
import { useAuth } from '../AuthContext';
import { useApp } from '../context/AppContext';
import { useTranslation } from 'react-i18next';
import InputField from '../components/ui/InputField';
import Button from '../components/ui/Button';
import Logo from '../components/ui/Logo';
import { Sun, Moon, Eye, EyeOff } from 'lucide-react';
import { resolveLoginRedirect } from '../utils/loginRedirect';
import Notice from '../components/ui/Notice';
import { firstField } from '../utils/reveal';
import { useApiErrorText } from '../hooks/useApiError';
import { useRetryAfter } from '../hooks/useRetryAfter';
import { formatCountdown } from '../utils/countdown';

// Credentials are Latin; Cyrillic letters mean the keyboard is set to Bulgarian
const CYRILLIC = /[\u0400-\u04FF]/;

function SunIcon() {
  return <Sun size={15} />;
}

function MoonIcon() {
  return <Moon size={15} />;
}

export default function Login() {
  const { currentUser, login, authError, setAuthError } = useAuth();
  const { theme, toggleTheme } = useApp();
  const navigate = useNavigate();
  const location = useLocation();
  const redirectTo = resolveLoginRedirect(location.state?.from);
  const { t, i18n } = useTranslation();
  const formatApiError = useApiErrorText();
  const formRef = useRef(null);

  // The page is only a form, so typing can start at once
  useEffect(() => {
    firstField(formRef.current)?.focus();
  }, []);

  const [authEmail, setAuthEmail] = useState('');
  const [authPassword, setAuthPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [loading, setLoading] = useState(false);
  // The server's lock lasts up to ten minutes, so the wait is not capped
  const lockout = useRetryAfter({ maxSeconds: Infinity });
  const cyrillicTyped = CYRILLIC.test(authEmail) || CYRILLIC.test(authPassword);

  // Typing again clears the last error; a running lockout stays on screen
  const edit = (setter) => (e) => {
    setter(e.target.value);
    if (authError) setAuthError('');
  };

  useEffect(() => {
    // If already authenticated, redirect to home
    if (currentUser) {
      navigate(redirectTo, { replace: true });
    }
  }, [currentUser, navigate, redirectTo]);

  const handleAuth = async (e) => {
    e.preventDefault();
    setLoading(true);
    const result = await login(authEmail, authPassword);
    setLoading(false);
    if (result.success) {
      setAuthPassword('');
      navigate(redirectTo, { replace: true });
    } else {
      lockout.wait(result);
    }
  };

  return (
    <div className="relative flex items-center justify-center min-h-screen p-6 bg-slate-950">
      {/* Top right language and theme selectors */}
      <div className="absolute top-6 right-6 flex items-center gap-2.5 z-50">
        <button
          onClick={() => i18n.changeLanguage(i18n.language.startsWith('bg') ? 'en' : 'bg')}
          title={i18n.language.startsWith('bg') ? 'Switch to English' : 'Премини на български'}
          style={{
            background: 'var(--bg-elevated)',
            border: '1px solid var(--border)',
            borderRadius: 'var(--radius-sm)',
            color: 'var(--text-secondary)',
            fontSize: '0.72rem',
            fontWeight: 700,
            width: 32,
            height: 32,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            cursor: 'pointer',
            transition: 'all 0.15s ease',
            userSelect: 'none',
          }}
          onMouseEnter={(e) => {
            e.currentTarget.style.color = 'var(--text-primary)';
            e.currentTarget.style.borderColor = 'var(--border-hover)';
          }}
          onMouseLeave={(e) => {
            e.currentTarget.style.color = 'var(--text-secondary)';
            e.currentTarget.style.borderColor = 'var(--border)';
          }}
        >
          {i18n.language.startsWith('bg') ? 'EN' : 'BG'}
        </button>

        <button
          onClick={toggleTheme}
          title={theme === 'dark' ? t('nav.switch_light') : t('nav.switch_dark')}
          style={{
            background: 'var(--bg-elevated)',
            border: '1px solid var(--border)',
            borderRadius: 'var(--radius-sm)',
            color: 'var(--text-secondary)',
            width: 32,
            height: 32,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            cursor: 'pointer',
            transition: 'all 0.15s ease',
          }}
          onMouseEnter={(e) => {
            e.currentTarget.style.color = 'var(--text-primary)';
            e.currentTarget.style.borderColor = 'var(--border-hover)';
          }}
          onMouseLeave={(e) => {
            e.currentTarget.style.color = 'var(--text-secondary)';
            e.currentTarget.style.borderColor = 'var(--border)';
          }}
        >
          {theme === 'dark' ? <SunIcon /> : <MoonIcon />}
        </button>
      </div>

      <div className="bg-slate-900 border border-slate-800/80 p-8 max-w-[440px] w-full rounded-xl shadow-xl">
        <div className="text-center mb-8">
          <div className="flex justify-center mb-5">
            <Logo size="xl" />
          </div>
        </div>

        {lockout.waiting ? (
          <Notice tone="error" role="alert" className="mb-6">
            {t('auth.locked_out')}{' '}
            {/* The ticking part stays out of the alert, so it is announced once */}
            <span aria-hidden="true" data-testid="lockout-countdown">
              {t('auth.try_again_in', { time: formatCountdown(lockout.secondsLeft * 1000, t) })}
            </span>
          </Notice>
        ) : (
          authError && (
            <Notice tone="error" role="alert" className="mb-6">
              {
                /** @type {React.ReactNode} */ (
                  typeof authError === 'object' ? formatApiError(authError) : t(authError)
                )
              }
            </Notice>
          )
        )}

        <form ref={formRef} onSubmit={handleAuth} className="flex flex-col gap-4">
          <InputField
            label={t('auth.email_username')}
            value={authEmail}
            onChange={edit(setAuthEmail)}
            placeholder={t('auth.username_placeholder')}
            autoComplete="username"
            required
            disabled={loading}
          />

          <InputField
            label={t('auth.password')}
            type={showPassword ? 'text' : 'password'}
            value={authPassword}
            onChange={edit(setAuthPassword)}
            placeholder="••••••••"
            autoComplete="current-password"
            required
            disabled={loading}
            hint={cyrillicTyped ? t('auth.cyrillic_hint') : ''}
            endAdornment={
              <button
                type="button"
                onClick={() => setShowPassword((shown) => !shown)}
                aria-pressed={showPassword}
                aria-label={showPassword ? t('auth.hide_password') : t('auth.show_password')}
                title={showPassword ? t('auth.hide_password') : t('auth.show_password')}
                className="inline-flex items-center justify-center w-9 h-9 rounded text-slate-400 hover:text-slate-200 cursor-pointer"
              >
                {showPassword ? <EyeOff size={16} /> : <Eye size={16} />}
              </button>
            }
          />

          <Button
            type="submit"
            variant="primary"
            className="w-full mt-2"
            disabled={loading || lockout.waiting}
          >
            {loading ? t('auth.signing_in') : t('auth.sign_in')}
          </Button>
        </form>
      </div>
    </div>
  );
}
