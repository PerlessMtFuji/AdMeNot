import { fireEvent, render, screen, within } from '@testing-library/svelte';
import { tick } from 'svelte';
import { describe, expect, test, vi } from 'vitest';
import App from '../App.svelte';
import { setupCtl } from '../test-utils';

async function app(scenario: string) {
  const env = await setupCtl(scenario);
  render(App, { props: { ctl: env.ctl } });
  return env;
}

async function scanned(scenario = 'adware') {
  const env = await app(scenario);
  await env.ctl.startScan();
  await vi.waitFor(() => expect(env.s.job).toBeNull());
  await tick();
  return env;
}

describe('plan and execution', () => {
  test('report button opens the PDF, then shows the PDF error', async () => {
    const { s, bridge } = await scanned('report');
    await fireEvent.click(screen.getByRole('button', { name: /Podsumowanie/ }));
    await fireEvent.click(await screen.findByRole('button', { name: /^Wykonaj/ }));
    await vi.waitFor(() => expect(s.phase).toBe('done'));
    await tick();
    const rail = screen.getByRole('list', { name: 'Etapy' });
    expect(rail.children[4].getAttribute('aria-current')).toBe('step');
    const button = screen.getByRole('button', { name: 'Protokół PDF' });
    await fireEvent.click(button);
    expect(await screen.findByText(/Otwarto protokół/)).toBeTruthy();
    expect(bridge.calls.filter((c) => c.method === 'report')).toEqual([
      { method: 'report', args: [s.result!.order] }]);
    expect(rail.children[4].getAttribute('aria-current')).toBeNull(); // etap 5 zrobiony
    await fireEvent.click(button);
    expect(await screen.findByText(/otwarty w innym programie/)).toBeTruthy();
  });

  test('preview, run, results, new scan', async () => {
    const { s } = await scanned();
    await fireEvent.click(screen.getByRole('button', { name: /Podsumowanie/ }));
    const confirm = await screen.findByRole('region', { name: 'Plan naprawy' });
    expect(confirm.textContent).toContain('wyłączenie aplikacji');
    expect(screen.getByRole('main').hasAttribute('inert')).toBe(true);
    await fireEvent.click(screen.getByRole('button', { name: /^Wykonaj/ }));
    await vi.waitFor(() => expect(s.phase).toBe('done'));
    await tick();
    expect(screen.getByRole('heading', { name: 'Telefon naprawiony' })).toBeTruthy();
    expect(screen.getAllByText(/· sprawdzone$/)).toHaveLength(s.result!.apps.length);
    await fireEvent.click(screen.getByRole('button', { name: 'Nowe skanowanie' }));
    expect(s.phase).toBe('connect');
  });

  test('back to repair: same results, done apps marked, a removed app cannot be picked again', async () => {
    const { s } = await scanned();
    await fireEvent.click(screen.getByRole('button', { name: /Podsumowanie/ }));
    await fireEvent.click(await screen.findByRole('button', { name: /^Wykonaj/ }));
    await vi.waitFor(() => expect(s.phase).toBe('done'));
    await tick();
    await fireEvent.click(screen.getByRole('button', { name: 'Wróć do naprawy' }));
    await tick();
    expect(s.phase).toBe('results');
    const boost = s.scan!.apps.find((a) => a.package === 'com.clean.pro.boost')!;
    const card = screen.getByRole('article', { name: boost.name });
    expect(card.textContent).toContain('usunięta');
    expect((card.querySelector('input[type="checkbox"]') as HTMLInputElement).disabled).toBe(true);
  });

  test('back to repair, then undo one app right from its card', async () => {
    const { s } = await scanned();
    await fireEvent.click(screen.getByRole('button', { name: /Podsumowanie/ }));
    await fireEvent.click(await screen.findByRole('button', { name: /^Wykonaj/ }));
    await vi.waitFor(() => expect(s.phase).toBe('done'));
    await tick();
    await fireEvent.click(screen.getByRole('button', { name: 'Wróć do naprawy' }));
    await vi.waitFor(() => expect(s.job).toBeNull());
    await tick();
    const boost = s.scan!.apps.find((a) => a.package === 'com.clean.pro.boost')!;
    const card = screen.getByRole('article', { name: boost.name });
    await fireEvent.click(within(card).getByRole('button', { name: `Cofnij: ${boost.name}` }));
    await vi.waitFor(() => expect(s.job).toBeNull());
    await tick();
    expect(s.phase).toBe('results');
    expect(card.textContent).not.toContain('usunięta');
    expect((card.querySelector('input[type="checkbox"]') as HTMLInputElement).disabled).toBe(false);
  });

  test('undo from the result goes to history', async () => {
    const { s } = await scanned();
    await fireEvent.click(screen.getByRole('button', { name: /Podsumowanie/ }));
    await fireEvent.click(await screen.findByRole('button', { name: /^Wykonaj/ }));
    await vi.waitFor(() => expect(s.phase).toBe('done'));
    await tick();
    await fireEvent.click(screen.getByRole('button', { name: 'Cofnij całe zlecenie' }));
    await vi.waitFor(() => expect(s.undoResult?.status).toBe('undone'));
    expect(s.screen).toBe('history');
  });

  test('blocked app can be unlocked in expert mode', async () => {
    const { s, ctl, bridge } = await scanned();
    await ctl.setMode('expert');
    s.plan = {
      runnable: 0, code: 'K7F3',
      apps: [{ package: 'com.sec.android.app.launcher', name: 'Launcher', level: 'disable',
        level_label: 'WYŁĄCZ', blocked: true, reason: 'protected',
        reason_text: 'aplikacja chroniona', steps: [], warnings: [] }],
    };
    await tick();
    expect(screen.getByText(/Nic do wykonania/)).toBeTruthy();
    expect((screen.getByRole('button', { name: /^Wykonaj/ }) as HTMLButtonElement).disabled).toBe(true);
    await fireEvent.click(screen.getByRole('button', { name: 'Odblokuj' }));
    // QA-01: jedno kliknięcie nie wystarcza — trzeba przepisać nazwę pakietu.
    const confirm = screen.getByRole('button', { name: 'Odblokuj' }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);
    const input = screen.getByRole('textbox', { name: 'Nazwa pakietu do odblokowania' });
    await fireEvent.input(input, { target: { value: 'com.sec.android' } });
    expect(confirm.disabled).toBe(true);
    expect(bridge.calls.at(-1)?.method).not.toBe('preview_plan');
    await fireEvent.input(input, { target: { value: 'com.sec.android.app.launcher' } });
    await fireEvent.click(confirm);
    expect(bridge.calls.at(-1)).toMatchObject({ method: 'preview_plan', args: [expect.anything(),
      ['com.sec.android.app.launcher'], []] });
  });

  test('the summary groups apps by action: apps with icons, then steps in execution order', async () => {
    const { s } = await scanned();
    const app = (name: string, level: 'silence' | 'remove', steps: string[], pkg = `p.${name}`) => ({ package: pkg, name,
      level, level_label: '', blocked: false, reason: null, reason_text: null, steps, warnings: [] });
    const withIcon = s.scan!.apps[0];
    withIcon.icon = 'data:image/png;base64,iVBORw0KGgo=';
    s.plan = { runnable: 3, code: 'K7F3', apps: [
      app('Zegar', 'silence', ['blokada okien nad innymi aplikacjami'], withIcon.package),
      app('Cleaner', 'remove', ['zatrzymanie aplikacji', 'odinstalowanie (użytkownik 0)']),
      app('Bateria', 'silence', ['odebranie zgody na powiadomienia', 'blokada okien nad innymi aplikacjami']),
    ] };
    await tick();
    const region = screen.getByRole('region', { name: 'Plan naprawy' });
    expect(within(region).getAllByRole('heading', { level: 3 }).map((h) => h.textContent?.trim()))
      .toEqual(['Do usunięcia (1)', 'Do wyciszenia (2)']);
    const silence = within(region).getByRole('list', { name: 'Do wyciszenia (2)' });
    const rows = [...silence.children];
    expect(rows.map((li) => li.querySelector('b')?.textContent)).toEqual(['Bateria', 'Zegar']);
    expect(rows[0].querySelector('[data-app-icon]')).toBeNull(); // bez ikony: inicjał
    expect(rows[0].textContent).toContain('B');
    expect(rows[1].querySelector('[data-app-icon]')?.getAttribute('src')).toBe(withIcon.icon);
    const steps = within(region).getByRole('list', { name: 'Kroki: Do wyciszenia (2)' });
    expect(within(steps).getAllByRole('listitem').map((li) => li.textContent?.replace(/\s+/g, ' ').trim())).toEqual([
      'odebranie zgody na powiadomienia — tylko: Bateria', 'blokada okien nad innymi aplikacjami']);
  });

  test('back from the confirmation returns to the plan panel', async () => {
    const { s } = await scanned();
    await fireEvent.click(screen.getByRole('button', { name: /Podsumowanie/ }));
    await screen.findByRole('region', { name: 'Plan naprawy' });
    await fireEvent.click(screen.getByRole('button', { name: 'Wróć' }));
    expect(s.plan).toBeNull();
    expect(screen.getByRole('button', { name: /Podsumowanie/ })).toBeTruthy();
    expect(screen.getByRole('main').hasAttribute('inert')).toBe(false);
  });

  test('admin prompt, question dialog and pause', async () => {
    const { s, bridge } = await app('empty');
    s.phase = 'executing';
    s.order = 'ZS/2026/0926/01';
    s.job = { id: 'job-4', kind: 'exec' };
    bridge.emit('exec:step', { action_id: 1, package: 'p', name: 'Cleaner', kind: 'enabled',
      label: 'wyłączenie aplikacji', status: 'running', error: null });
    bridge.emit('exec:user_wait', { package: 'p', name: 'Cleaner', kind: 'admin', timeout: 180, action_id: 1 });
    await tick();
    expect(screen.getByText('Potrzebny jeden ruch na telefonie')).toBeTruthy();
    expect(screen.getByText(/Stuknij „Dezaktywuj” przy Cleaner/)).toBeTruthy();
    expect(screen.getByText(/Czekam jeszcze 3:00|Czekam jeszcze 2:5\d/)).toBeTruthy();
    expect(screen.getByText('Dezaktywuj')).toBeTruthy();
    bridge.emit('exec:question', { job_id: 'job-4', kind: 'user_timeout', package: 'p', name: 'Cleaner' });
    await tick();
    await fireEvent.click(screen.getByRole('button', { name: 'Pomiń' }));
    expect(bridge.calls.at(-1)).toEqual({ method: 'answer', args: ['job-4', 'skip'] });
    await fireEvent.click(screen.getByRole('button', { name: 'Wstrzymaj' }));
    expect(bridge.calls.at(-1)).toEqual({ method: 'stop', args: ['job-4'] });
    await tick();
    expect(screen.getByRole('button', { name: /Wstrzymuję/ })).toBeTruthy();
  });

  const doneWith = (reminder: boolean | undefined) => ({ order: 'ZS/2026/0926/07', status: 'done',
    status_label: 'wykonane', stopped: false, donate_reminder: reminder,
    apps: [{ package: 'a', name: 'Pierwsza', outcome: 'ok' as const, errors: [], kinds: [] }] });
  const SUPPORT = /AdMeNot jest darmowy i rozwija go jedna osoba/;

  test('baner wsparcia: „Wesprzyj projekt” otwiera stronę i chowa baner', async () => {
    const { bridge } = await app('empty');
    bridge.emit('exec:done', doneWith(true));
    await tick();
    expect(screen.getByText(SUPPORT)).toBeTruthy();
    const banner = screen.getByText(SUPPORT).closest('[role="status"]') as HTMLElement;
    await fireEvent.click(within(banner).getByRole('button', { name: 'Wesprzyj projekt' }));
    await vi.waitFor(() => expect(bridge.calls.some((c) => c.method === 'open_donate')).toBe(true));
    expect(screen.queryByText(SUPPORT)).toBeNull();
  });

  test('baner wsparcia: „Już wspieram” wyłącza przypomnienia, krzyżyk tylko zamyka', async () => {
    const { bridge, s } = await app('empty');
    bridge.emit('exec:done', doneWith(true));
    await tick();
    await fireEvent.click(screen.getByRole('button', { name: 'Zamknij przypomnienie' }));
    expect(screen.queryByText(SUPPORT)).toBeNull();
    expect(bridge.calls.some((c) => c.method === 'set_donate_reminders' || c.method === 'open_donate')).toBe(false);
    bridge.emit('exec:done', doneWith(true));
    await tick();
    await fireEvent.click(screen.getByRole('button', { name: 'Już wspieram, nie pokazuj więcej' }));
    await vi.waitFor(() => expect(bridge.calls.at(-1)).toEqual({ method: 'set_donate_reminders', args: [false] }));
    await vi.waitFor(() => expect(s.settings.donate_reminders).toBe(false));
    expect(screen.queryByText(SUPPORT)).toBeNull();
  });

  test('baner wsparcia: brak bez flagi, znika przy nowym zleceniu', async () => {
    const { bridge } = await app('empty');
    bridge.emit('exec:done', doneWith(undefined));  // starsze nagrania scenariuszy nie mają pola
    await tick();
    expect(screen.queryByText(SUPPORT)).toBeNull();
    bridge.emit('exec:done', doneWith(true));
    await tick();
    expect(screen.getByText(SUPPORT)).toBeTruthy();
    bridge.emit('exec:order', { order: 'ZS/2026/0926/08', plan: null });
    await tick();
    expect(screen.queryByText(SUPPORT)).toBeNull();
  });

  test('the result says once what the cleanup removed, and nothing when there was nothing', async () => {
    const { bridge } = await app('empty');
    const MB = 1024 ** 2;
    const done = async (cleanup: { backups: number; backups_bytes: number; cache_bytes: number } | null | undefined) => {
      bridge.emit('exec:done', { ...doneWith(false), cleanup });
      await tick();
      return screen.queryByText(/^Usunięto/)?.textContent?.trim() ?? null;
    };
    expect(await done({ backups: 8, backups_bytes: 640 * MB, cache_bytes: 0 })).toBe('Usunięto kopie aplikacji: 8 (640 MB).');
    expect(await done({ backups: 0, backups_bytes: 0, cache_bytes: 1.2 * 1024 * MB })).toBe('Usunięto pliki analizy (1,2 GB).');
    expect(await done({ backups: 1, backups_bytes: 5 * MB, cache_bytes: 20 * MB }))
      .toBe('Usunięto kopie aplikacji: 1 (5 MB). Usunięto pliki analizy (20 MB).');
    expect(await done(null)).toBeNull();
    expect(await done(undefined)).toBeNull(); // starsze nagrania scenariuszy
  });

  test('after a pause the apps never started stay listed in the result', async () => {
    const { s, bridge } = await app('empty');
    const plan = (pkg: string, name: string) => ({ package: pkg, name, level: 'disable' as const,
      level_label: 'WYŁĄCZ', blocked: false, reason: null, reason_text: null, steps: [], warnings: [] });
    bridge.emit('exec:order', { order: 'ZS/2026/0926/05', plan: { runnable: 2, code: 'K7F3',
      apps: [plan('a', 'Pierwsza'), plan('b', 'Druga')] } });
    bridge.emit('exec:step', { action_id: 1, package: 'a', name: 'Pierwsza', kind: 'enabled',
      label: 'wyłączenie aplikacji', status: 'done', error: null });
    await tick();
    expect(screen.getByText(/Czeka w kolejce/)).toBeTruthy();
    bridge.emit('exec:done', { order: 'ZS/2026/0926/05', status: 'running', status_label: 'w toku',
      stopped: true, apps: [
        { package: 'a', name: 'Pierwsza', outcome: 'stopped', errors: [], kinds: [] },
        { package: 'b', name: 'Druga', outcome: 'stopped', errors: [], kinds: [] }] });
    await tick();
    expect(s.phase).toBe('done');
    expect(screen.queryByText(/Czeka w kolejce/)).toBeNull();
    const card = screen.getByRole('article', { name: 'Druga' });
    expect(card.textContent).toContain('Wstrzymana');
    expect(card.textContent).toContain('Wyłącz');
    expect(screen.getAllByText('Wstrzymana')).toHaveLength(2);
  });

  test('stopped order offers to finish it', async () => {
    const { s, bridge } = await app('empty');
    s.phase = 'executing';
    bridge.emit('exec:done', { order: 'ZS/2026/0926/02', status: 'running', status_label: 'w toku',
      stopped: true, apps: [{ package: 'p', name: 'P', outcome: 'stopped', errors: [], kinds: [] }] });
    await tick();
    expect(screen.getByRole('heading', { name: 'Zlecenie wstrzymane' })).toBeTruthy();
    expect(screen.getByText('Wstrzymana')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Dokończ' }));
    expect(bridge.calls.at(-1)).toEqual({ method: 'resume', args: ['ZS/2026/0926/02'] });
  });

  test('a browser with site fixes and its own level is one row with the app level', async () => {
    const { bridge } = await app('empty');
    const row = (level: 'fix' | 'silence', steps: string[]) => ({ package: 'com.android.chrome', name: 'Chrome', level,
      level_label: '', blocked: false, reason: null, reason_text: null, steps, warnings: [] });
    const other = { ...row('silence', ['n']), package: 'b', name: 'Druga' };
    bridge.emit('exec:order', { order: 'ZS/2026/0926/07', plan: { runnable: 3, code: 'K7F3',
      apps: [row('fix', ['Wyłączenie powiadomień: a.pl (Chrome)']), row('silence', ['odebranie zgody']), other] } });
    await tick();
    // Bez scalenia: dwa wiersze z tym samym kluczem `package` (each_key_duplicate) i pigułka „Ustawienia witryn”.
    const waiting = screen.getAllByRole('article', { name: 'Chrome' });
    expect(waiting).toHaveLength(1);
    expect(waiting[0].textContent).toContain('Wycisz');
    expect(waiting[0].textContent).not.toContain('Ustawienia witryn');
    expect(screen.getByText('krok 1 z 3')).toBeTruthy();
    bridge.emit('exec:step', { action_id: 1, package: 'com.android.chrome', name: 'Chrome', kind: 'channel',
      label: 'Wyłączenie powiadomień: a.pl (Chrome)', status: 'done', error: null });
    bridge.emit('exec:done', { order: 'ZS/2026/0926/07', status: 'done', status_label: 'wykonane', stopped: false,
      apps: [{ package: 'com.android.chrome', name: 'Chrome', outcome: 'ok', errors: [], kinds: [] },
        { package: 'b', name: 'Druga', outcome: 'ok', errors: [], kinds: [] }] });
    await tick();
    const card = screen.getByRole('article', { name: 'Chrome' });
    expect(card.textContent).toContain('wyciszona · sprawdzone');
    expect(within(screen.getByRole('complementary')).getAllByText('Chrome')).toHaveLength(1);
    // przeglądarka bez ikony ze skanu: wbudowane logo zamiast inicjału
    expect(card.querySelector('img')?.getAttribute('src')).toContain('chrome');
  });

  test('progress counts finished steps of the plan', async () => {
    const { bridge } = await app('empty');
    const plan = { package: 'a', name: 'Pierwsza', level: 'disable' as const, level_label: 'WYŁĄCZ', blocked: false,
      reason: null, reason_text: null, steps: ['x', 'y', 'z', 'w'], warnings: [] };
    bridge.emit('exec:order', { order: 'ZS/2026/0926/06', plan: { runnable: 1, code: 'K7F3', apps: [plan] } });
    bridge.emit('exec:step', { action_id: 1, package: 'a', name: 'Pierwsza', kind: 'x', label: 'x', status: 'done', error: null });
    bridge.emit('exec:step', { action_id: 2, package: 'a', name: 'Pierwsza', kind: 'y', label: 'y', status: 'running', error: null });
    await tick();
    expect(screen.getByRole('heading', { name: 'Naprawiam telefon…' })).toBeTruthy();
    expect(screen.getByText('krok 2 z 4')).toBeTruthy();
    expect(screen.getByRole('progressbar').getAttribute('aria-valuenow')).toBe('25');
  });
});

describe('waiting for the user on the phone', () => {
  async function executing() {
    const env = await app('empty');
    env.s.phase = 'executing';
    env.s.order = 'ZS/2026/0926/01';
    env.s.job = { id: 'job-4', kind: 'exec' };
    return env;
  }

  test('a channel step names the site and the browser', async () => {
    const { bridge } = await executing();
    bridge.emit('exec:user_wait', { package: 'com.android.chrome', name: 'Chrome', kind: 'channel',
      site: 'tanie-bilety.example', browser: 'Chrome', timeout: 180, action_id: 1 });
    await tick();
    expect(screen.getByText('Na telefonie wyłącz przełącznik powiadomień dla tanie-bilety.example (Chrome)')).toBeTruthy();
    expect(screen.queryByText('Dezaktywuj')).toBeNull();
    expect(screen.queryByText(/Stuknij „Dezaktywuj”/)).toBeNull();
  });

  test('the waiting screen can be opened on the phone again', async () => {
    const { bridge } = await executing();
    bridge.emit('exec:user_wait', { package: 'com.android.chrome', name: 'Chrome', kind: 'channel',
      site: 'tanie-bilety.example', browser: 'Chrome', timeout: 180, action_id: 1 });
    await tick();
    await fireEvent.click(screen.getByRole('button', { name: 'Otwórz ponownie na telefonie' }));
    expect(bridge.calls.filter((c) => c.method === 'reopen_screen')).toHaveLength(1);
  });

  test('a shared channel has no single site: the browser alone is named', async () => {
    const { bridge } = await executing();
    bridge.emit('exec:user_wait', { package: 'com.sec.android.app.sbrowser', name: 'Samsung Internet', kind: 'channel',
      browser: 'Samsung Internet', timeout: 180, action_id: 1 });
    await tick();
    expect(screen.getByText('Na telefonie wyłącz przełącznik powiadomień wszystkich witryn (Samsung Internet)')).toBeTruthy();
  });

  test('after a timeout on a channel step the question is about the switch, not about an administrator', async () => {
    const { bridge } = await executing();
    bridge.emit('exec:user_wait', { package: 'com.android.chrome', name: 'Chrome', kind: 'channel',
      site: 'tanie-bilety.example', browser: 'Chrome', timeout: 180, action_id: 1 });
    bridge.emit('exec:question', { job_id: 'job-4', kind: 'user_timeout', package: 'com.android.chrome', name: 'Chrome' });
    await tick();
    expect(screen.getByText(/Przełącznik powiadomień dla tanie-bilety\.example \(Chrome\)/)).toBeTruthy();
    expect(screen.queryByText(/administratorem urządzenia/)).toBeNull();
    await fireEvent.click(screen.getByRole('button', { name: 'Pomiń' }));
    expect(bridge.calls.at(-1)).toEqual({ method: 'answer', args: ['job-4', 'skip'] });
  });

  test('a channel wait during an undo does not show the turn-off prompt', async () => {
    const { s, bridge } = await executing();
    s.job = { id: 'job-5', kind: 'undo' };
    bridge.emit('exec:user_wait', { package: 'com.android.chrome', name: 'Chrome', kind: 'channel',
      site: 'tanie-bilety.example', browser: 'Chrome', timeout: 180, action_id: 1 });
    await tick();
    expect(screen.queryByText(/Na telefonie wyłącz przełącznik powiadomień/)).toBeNull();
    expect(screen.queryByText('Potrzebny jeden ruch na telefonie')).toBeNull();
  });

  test('after a Firefox fix the done screen reminds to turn remote debugging off', async () => {
    const { bridge } = await executing();
    const result = { order: 'ZS/2026/0926/01', status: 'done', status_label: 'wykonane', stopped: false,
      apps: [{ package: 'org.mozilla.firefox', name: 'Firefox', outcome: 'ok' as const, errors: [], kinds: [] }] };
    bridge.emit('exec:done', { ...result, firefox_debugging: false });
    await tick();
    expect(screen.queryByText('Wyłącz w Firefoxie zdalne debugowanie przez USB')).toBeNull();
    bridge.emit('exec:done', { ...result, firefox_debugging: true });
    await tick();
    expect(screen.getByText('Wyłącz w Firefoxie zdalne debugowanie przez USB')).toBeTruthy();
  });
});
