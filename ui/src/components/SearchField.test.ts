import { fireEvent, render, screen, within } from '@testing-library/svelte';
import { expect, test, vi } from 'vitest';
import en from '../lib/i18n/en.json';
import pl from '../lib/i18n/pl.json';
import { compileSearch } from '../lib/search';
import SearchField from './SearchField.svelte';

const setup = () => {
  render(SearchField, { props: { value: 'start', label: 'Szukaj', placeholder: 'Szukaj w 3…' } });
  return {
    input: screen.getByRole('searchbox', { name: 'Szukaj' }) as HTMLInputElement,
    info: screen.getByRole('button', { name: 'Instrukcja wyszukiwania' }),
  };
};
const open = async () => {
  const env = setup();
  await fireEvent.click(env.info);
  return { ...env, dialog: screen.getByRole('dialog', { name: 'Jak szukać aplikacji' }) };
};
const EXAMPLES = ['pdf reader', 'pdf LUB skaner', 'cleaner -avast', '"phone cleaner"', '(pdf LUB qr) -adobe',
  'pakiet:com.miui', 'nazwa:radio'];

test('the info button says what it opens and does not steal the click for the field', async () => {
  vi.useFakeTimers();
  try {
    const { info } = setup();
    expect(info.closest('label')).toBeNull();
    await fireEvent.mouseEnter(info.closest('[data-tooltip-host]')!);
    await vi.advanceTimersByTimeAsync(400);
    expect(screen.getByRole('tooltip').textContent).toBe('Kliknij, aby zobaczyć instrukcję wyszukiwania');
  } finally {
    vi.useRealTimers();
  }
});

test('the dialog lists the examples in order', async () => {
  const { dialog } = await open();
  const cells = within(dialog).getAllByRole('row').slice(1).map((r) => within(r).getByRole('button').textContent!.trim());
  expect(cells).toEqual(EXAMPLES);
  expect(dialog.textContent).toContain('Wielkość liter i polskie znaki nie mają znaczenia. LUB i NIE pisz wielkimi literami.');
});

test('an example goes to the field and closes the dialog', async () => {
  const { input, dialog } = await open();
  await fireEvent.click(within(dialog).getByRole('button', { name: 'pdf LUB skaner' }));
  expect(input.value).toBe('pdf LUB skaner');
  await vi.waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
});

test('Escape closes the dialog and keeps the text', async () => {
  const { input, dialog } = await open();
  await fireEvent.keyDown(dialog, { key: 'Escape' });
  await vi.waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  expect(input.value).toBe('start');
});

test.each([['pl', pl], ['en', en]] as const)('every %s example is a working query', (_lang, dict) => {
  const queries = Object.values(dict.search.examples).map((e) => e.query);
  expect(queries).toHaveLength(7);
  for (const q of queries) expect(compileSearch(q)({ name: 'zzz', package: 'zzz' }), q).toBe(false);
});
