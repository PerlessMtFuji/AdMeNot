import { fold } from './fold';

// Zapytania w tabeli eksperta i trybie ręcznym. Niedokończone zapytanie nigdy nie jest błędem:
// brakująca część znika (null), a gdy nic nie zostało, pasują wszystkie aplikacje.
type App = { name: string; package: string };
type Field = 'name' | 'package' | null;
type Match = (app: App) => boolean;
type Token = { kind: 'open' | 'close' | 'or' | 'and' | 'not' } | { kind: 'text'; text: string; field: Field };

const QUOTES = '"„“”';
const WORDS: Record<string, 'or' | 'and' | 'not'> = { LUB: 'or', OR: 'or', ORAZ: 'and', AND: 'and', NIE: 'not', NOT: 'not' };
const PREFIX = /^(nazwa|name|pakiet|package):/i;

function tokenize(query: string): Token[] {
  const out: Token[] = [];
  let depth = 0;
  let i = 0;

  function phrase(field: Field) {
    let end = i + 1;
    while (end < query.length && !QUOTES.includes(query[end])) end++;
    const text = query.slice(i + 1, end);
    if (text.trim()) out.push({ kind: 'text', text: fold(text), field });
    i = end + 1;
  }

  function word() {
    let end = i;
    while (end < query.length && !/[\s()|]/.test(query[end]) && !QUOTES.includes(query[end])) end++;
    const raw = query.slice(i, end);
    i = end;
    if (Object.hasOwn(WORDS, raw)) {
      out.push({ kind: WORDS[raw] });
      return;
    }
    const prefix = PREFIX.exec(raw);
    if (!prefix) {
      out.push({ kind: 'text', text: fold(raw), field: null });
      return;
    }
    const field = /^n/i.test(prefix[1]) ? 'name' : 'package';
    const value = raw.slice(prefix[0].length);
    if (value) out.push({ kind: 'text', text: fold(value), field });
    else if (i < query.length && QUOTES.includes(query[i])) phrase(field);
  }

  while (i < query.length) {
    const c = query[i];
    if (/\s/.test(c)) i++;
    else if (c === '|') { out.push({ kind: 'or' }); i++; }
    else if (c === '(') { out.push({ kind: 'open' }); depth++; i++; }
    else if (c === ')') { if (depth > 0) { out.push({ kind: 'close' }); depth--; } i++; } // zbędny nawias pomijamy
    else if (c === '-') { if (/\S/.test(query[i + 1] ?? '')) out.push({ kind: 'not' }); i++; }
    else if (QUOTES.includes(c)) phrase(null);
    else word();
  }
  return out;
}

export function compileSearch(query: string): Match {
  const tokens = tokenize(query);
  let at = 0;
  const kind = () => tokens[at]?.kind;

  function either(): Match | null {
    const parts: Match[] = [];
    for (;;) {
      const part = all();
      if (part) parts.push(part);
      if (kind() !== 'or') break;
      at++;
    }
    return parts.length ? (app) => parts.some((p) => p(app)) : null;
  }

  function all(): Match | null {
    const parts: Match[] = [];
    while (at < tokens.length && kind() !== 'or' && kind() !== 'close') {
      if (kind() === 'and') { at++; continue; }
      const part = unary();
      if (part) parts.push(part);
    }
    return parts.length ? (app) => parts.every((p) => p(app)) : null;
  }

  function unary(): Match | null {
    const token = tokens[at];
    if (token?.kind === 'not') {
      at++;
      const inner = unary();
      return inner && ((app) => !inner(app));
    }
    if (token?.kind === 'open') {
      at++;
      const inner = either();
      if (kind() === 'close') at++;
      return inner;
    }
    if (token?.kind !== 'text') return null; // operator bez argumentu
    at++;
    const { text, field } = token;
    return (app) => (field !== 'package' && fold(app.name).includes(text))
      || (field !== 'name' && fold(app.package).includes(text));
  }

  return either() ?? (() => true);
}
