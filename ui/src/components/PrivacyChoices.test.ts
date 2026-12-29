import { render, screen } from '@testing-library/svelte';
import { expect, test, vi } from 'vitest';
import { t } from '../lib/i18n/index.svelte';
import PrivacyChoices from './PrivacyChoices.svelte';

test('"what we send" describes every event type, package names after them', () => {
  const ctl = { telemetrySample: vi.fn(async () => null) };
  render(PrivacyChoices, { props: { telemetry: true, packages: false, onchange: () => {} }, context: new Map([['ctl', ctl]]) });
  const shown = screen.getAllByRole('listitem', { hidden: true }).map((li) => li.textContent);
  expect(shown).toEqual(['common', 'start', 'scan', 'repair', 'undo', 'transfer_backup', 'transfer_restore', 'transfer_apps',
    'transfer_report', 'explorer', 'packages', 'never'].map((key) => t(`privacy.what.${key}`)));
});
