import js from '@eslint/js';
import globals from 'globals';
import reactHooks from 'eslint-plugin-react-hooks';
import reactRefresh from 'eslint-plugin-react-refresh';
import { defineConfig, globalIgnores } from 'eslint/config';

// A tinted, bordered, padded box or pill is ui/Notice's or ui/Badge's job; \x2F stands for "/"
const HAND_MADE_MESSAGE =
  '/^(?!.*hover:)(?=.*rounded)(?=.*(^|\\s)p[xy]?-)(?=.*(^|\\s)border(\\s|$))' +
  '(?=.*(^|\\s)bg-(red|rose|amber|yellow|orange|emerald|green|sky|indigo|blue|purple|cyan)-[59]00\\x2F)/';
const USE_NOTICE_OR_BADGE =
  'Render inline messages with ui/Notice and status labels with ui/Badge (add a tone or status there)';

export default defineConfig([
  globalIgnores(['dist', 'coverage']),
  {
    files: ['**/*.{js,jsx}'],
    extends: [
      js.configs.recommended,
      reactHooks.configs.flat.recommended,
      reactRefresh.configs.vite,
    ],
    languageOptions: {
      globals: {
        ...globals.browser,
        ...globals.node,
      },
      parserOptions: { ecmaFeatures: { jsx: true } },
    },
    rules: {
      'no-unused-vars': ['error', { varsIgnorePattern: '^React$', argsIgnorePattern: '^_' }],
      'react-hooks/set-state-in-effect': 'warn',
      'react-refresh/only-export-components': 'warn',
    },
  },
  {
    files: ['src/**/*.{js,jsx}'],
    ignores: ['src/components/ui/Notice.jsx', 'src/components/ui/Badge.jsx'],
    rules: {
      'no-restricted-syntax': [
        'error',
        { selector: `Literal[value=${HAND_MADE_MESSAGE}]`, message: USE_NOTICE_OR_BADGE },
        {
          selector: `TemplateElement[value.raw=${HAND_MADE_MESSAGE}]`,
          message: USE_NOTICE_OR_BADGE,
        },
      ],
    },
  },
]);
