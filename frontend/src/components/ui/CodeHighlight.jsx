import React, { useMemo } from 'react';
import Prism from 'prismjs';
import 'prismjs/themes/prism-tomorrow.css';
import 'prismjs/components/prism-python';

// React renders the token text, so the code never becomes markup
function renderTokens(tokens) {
  return tokens.map((token, index) => {
    if (typeof token === 'string') return token;
    const aliases = [].concat(token.alias || []);
    return (
      <span key={index} className={['token', token.type, ...aliases].join(' ')}>
        {renderTokens([].concat(token.content))}
      </span>
    );
  });
}

export default function CodeHighlight({
  code = '',
  language = 'python',
  maxHeight = 'none',
  wrap = true,
  style = {},
}) {
  const highlighted = useMemo(() => {
    try {
      const lang = Prism.languages[language] || Prism.languages.python;
      return renderTokens(Prism.tokenize(code, lang));
    } catch (e) {
      console.error('Prism highlighting error:', e);
      return null;
    }
  }, [code, language]);

  const preStyle = {
    padding: '10px 14px',
    fontSize: '0.72rem',
    borderRadius: 'var(--radius-sm)',
    background: '#050608',
    margin: 0,
    overflowX: 'auto',
    ...(maxHeight ? { maxHeight, overflowY: 'auto' } : {}),
    ...(wrap ? { whiteSpace: 'pre-wrap', wordBreak: 'break-all' } : {}),
    ...style,
  };

  if (!highlighted) {
    return (
      <pre className="code-panel" style={/** @type {React.CSSProperties} */ (preStyle)}>
        {code}
      </pre>
    );
  }

  const codeStyle = wrap ? { whiteSpace: 'pre-wrap', wordBreak: 'break-all' } : {};

  return (
    <pre className="code-panel" style={/** @type {React.CSSProperties} */ (preStyle)}>
      <code
        className={`language-${language}`}
        style={/** @type {React.CSSProperties} */ (codeStyle)}
      >
        {highlighted}
      </code>
    </pre>
  );
}
