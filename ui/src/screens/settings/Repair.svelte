<script lang="ts">
  import { getContext, onMount } from 'svelte';
  import PathPicker from '../../components/settings/PathPicker.svelte';
  import SettingGroup from '../../components/settings/SettingGroup.svelte';
  import SettingRow from '../../components/settings/SettingRow.svelte';
  import type { Controller } from '../../lib/controller';
  import { formatBytes } from '../../lib/explorer/logic';
  import { i18n, t, tp } from '../../lib/i18n/index.svelte';
  import { formatGb, LEVEL_TONE } from '../../lib/logic';
  import type { ApkModeDefault, BackupsCleared, BackupUsage, CacheCleared, CacheUsage, Level } from '../../lib/types';
  import Banner from '../../ui/Banner.svelte';
  import Button from '../../ui/Button.svelte';
  import Dialog from '../../ui/Dialog.svelte';
  import Progress from '../../ui/Progress.svelte';
  import Segmented from '../../ui/Segmented.svelte';
  import Toggle from '../../ui/Toggle.svelte';

  const ctl = getContext<Controller>('ctl');
  const s = ctl.state;

  const levels = $derived((['silence', 'disable', 'remove'] as Level[])
    .map((value) => ({ value, label: t(`choice.${value}`), tone: LEVEL_TONE[value] })));
  const apkModes = $derived((['ask', 'full', 'manual'] as ApkModeDefault[])
    .map((value) => ({ value, label: t(`settings.apk_mode_${value}`) })));

  const GB = 1024 ** 3;
  const STEPS = [1, 2, 3, 5, 10, 15, 20, 30, 50, 75, 100, 150, 200, 300, 500, 1000, 2000];

  let cache = $state<CacheUsage | null>(null);
  let cleared = $state<CacheCleared | null>(null);
  let limitBad = $state(false);
  const gb = (b: number) => formatGb(b, i18n.lang);
  const gbWhole = (b: number) => String(Math.round(b / GB));

  // Lista limitów: od 1 GB do pojemności dysku (po wczytaniu pamięci podręcznej) oraz zapisany limit.
  const limits = $derived.by(() => {
    const max = cache ? Math.floor(cache.disk_bytes / GB) : 0;
    const all = new Set([...STEPS.filter((n) => n <= max), s.settings.apk_cache_limit_gb]);
    return [...all].sort((a, b) => a - b);
  });
  const usage = $derived(cache && cache.limit_bytes > 0 ? cache.size_bytes / cache.limit_bytes : 0);

  onMount(async () => { cache = await ctl.loadApkCache(); });

  let backups = $state<BackupUsage | null>(null);
  let removed = $state<BackupsCleared | null>(null);
  let confirming = $state(false);
  const size = (b: number) => formatBytes(b, i18n.lang);
  const KEEP = [null, 7, 30, 0];
  const keepLabel = (days: number | null) => (days === null ? t('settings.backup_keep_order')
    : days === 0 ? t('settings.backup_keep_now') : t('settings.backup_keep_days', { days }));

  onMount(async () => { backups = await ctl.loadBackupUsage(); });

  async function saveKeep(select: HTMLSelectElement): Promise<void> {
    const r = await ctl.saveSettings({ backup_keep_days: select.value ? Number(select.value) : null });
    if (!r) select.value = String(s.settings.backup_keep_days ?? '');
  }

  async function clearBackups(): Promise<void> {
    confirming = false;
    const r = await ctl.clearBackups();
    if (r) { removed = r; backups = await ctl.loadBackupUsage(); }
  }

  async function saveLimit(select: HTMLSelectElement): Promise<void> {
    limitBad = false;
    const r = await ctl.saveSettings({ apk_cache_limit_gb: Number(select.value) });
    // Błąd walidacji limitu pokazuje komunikat przy wierszu; inne błędy zostają na ogólnej karcie błędu.
    limitBad = r === null && s.error?.key === 'bad_request';
    if (limitBad) s.error = null;
    if (r) cache = await ctl.loadApkCache();
    else select.value = String(s.settings.apk_cache_limit_gb);
  }

  async function clearNow(): Promise<void> {
    const r = await ctl.clearApkCache();
    if (r) { cleared = r; cache = await ctl.loadApkCache(); }
  }

  const pickBackups = async () => (await ctl.pickFolder())?.path ?? null;
  const saveBackups = (v: string | null) => ctl.saveSettings({ backups_dir: v });
</script>

<SettingGroup title={t('settings.group_scan')}>
  <SettingRow id="apk_mode_default" label={t('settings.apk_mode_default')} hint={t('settings.apk_mode_hint')} keywords="apk">
    <Segmented label={t('settings.apk_mode_default')} value={s.settings.apk_mode_default} options={apkModes}
      onchange={(v) => ctl.saveSettings({ apk_mode_default: v })} />
  </SettingRow>
  <SettingRow id="select_level" label={t('settings.select_level')} hint={t('settings.select_level_hint')}>
    <Segmented label={t('settings.select_level')} value={s.settings.select_level} options={levels}
      onchange={(v) => ctl.saveSettings({ select_level: v })} />
  </SettingRow>
  <SettingRow id="mirror_auto" label={t('settings.mirror_auto')} hint={t('settings.mirror_auto_hint')}>
    <Toggle checked={s.settings.mirror_auto} label={t('settings.mirror_auto')}
      onchange={async (v) => (await ctl.saveSettings({ mirror_auto: v })) !== null} />
  </SettingRow>
</SettingGroup>

<SettingGroup title={t('settings.cache_title')}>
  <SettingRow id="cache_limit" label={cache ? t('settings.cache_usage', { size: gb(cache.size_bytes), limit: gbWhole(cache.limit_bytes) }) : t('settings.cache_limit')}
    hint={cache ? t('settings.cache_status', { size: gb(cache.size_bytes), limit: gbWhole(cache.limit_bytes) })
      + (cache.effective_bytes < cache.limit_bytes ? t('settings.cache_status_effective', { effective: gb(cache.effective_bytes), free: gb(cache.free_bytes) }) : '') : undefined}
    keywords={`${t('settings.cache_limit')} ${t('settings.cache_title')}`} error={limitBad ? t('settings.cache_limit_bad') : null}>
    {#if cache}<div class="w-24 flex-none"><Progress value={usage} label={t('settings.cache_title')} /></div>{/if}
    <select aria-label={t('settings.cache_limit')} class="field rounded-[10px] px-2.5 py-1.5 text-sm" value={String(s.settings.apk_cache_limit_gb)}
      onchange={(e) => saveLimit(e.currentTarget)}>
      {#each limits as n (n)}<option value={String(n)}>{t('settings.gb', { n })}</option>{/each}
    </select>
    <Button size="sm" onclick={clearNow} disabled={s.apk.running}>{t('settings.cache_clear_now')}</Button>
  </SettingRow>
  <SettingRow id="clear_after" label={t('settings.cache_clear_after')} hint={t('settings.cache_clear_after_hint')}>
    <Toggle checked={s.settings.apk_cache_clear_after_repair} label={t('settings.cache_clear_after')}
      onchange={async (v) => (await ctl.saveSettings({ apk_cache_clear_after_repair: v })) !== null} />
  </SettingRow>
  {#if cleared !== null}
    <div class="flex flex-col gap-2 border-t border-line px-4 py-2.5">
      <Banner tone="ok" icon="check">{t('settings.cache_cleared', { gb: gb(cleared.freed_bytes) })}</Banner>
      {#if cleared.left_bytes > 0}
        <Banner tone="info" icon="info">{t('settings.cache_left', { gb: gb(cleared.left_bytes) })}</Banner>
      {/if}
    </div>
  {/if}
</SettingGroup>

<SettingGroup title={t('settings.group_backups')}>
  <SettingRow id="backups_dir" label={t('settings.backups')} hint={t('settings.backups_hint')} keywords="apk">
    <PathPicker value={s.settings.backups_dir} placeholder={t('settings.backups_default')} pick={pickBackups}
      onchange={saveBackups} clearable />
  </SettingRow>
  <SettingRow id="backup_usage" label={backups ? tp('settings.backup_usage', backups.count, { size: size(backups.size_bytes) }) : t('settings.backup_usage_unknown')}
    keywords={`apk ${t('settings.backup_usage_unknown')} ${t('settings.backup_clear_now')}`}>
    <Button size="sm" onclick={() => (confirming = true)} disabled={!backups?.removable}>{t('settings.backup_clear_now')}</Button>
  </SettingRow>
  <SettingRow id="backup_keep" label={t('settings.backup_keep')} hint={t('settings.backup_keep_hint')} keywords="apk">
    <select aria-label={t('settings.backup_keep')} class="field rounded-[10px] px-2.5 py-1.5 text-sm" value={String(s.settings.backup_keep_days ?? '')}
      onchange={(e) => saveKeep(e.currentTarget)}>
      {#each KEEP as days (days)}<option value={String(days ?? '')}>{keepLabel(days)}</option>{/each}
    </select>
  </SettingRow>
  {#if removed && (removed.deleted || removed.kept)}
    <div class="flex flex-col gap-2 border-t border-line px-4 py-2.5">
      {#if removed.deleted}
        <Banner tone="ok" icon="check">{t('exec.removed_backups', { count: removed.deleted, size: size(removed.freed_bytes) })}</Banner>
      {/if}
      {#if removed.kept}<Banner tone="info" icon="info">{t('settings.backup_kept', { count: removed.kept })}</Banner>{/if}
    </div>
  {/if}
</SettingGroup>
{#if confirming && backups}
  <Dialog title={tp('settings.backup_confirm_title', backups.removable)} oncancel={() => (confirming = false)}>
    {t('settings.backup_confirm_text', { size: size(backups.removable_bytes) })}
    {#snippet actions()}
      <Button onclick={() => (confirming = false)}>{t('common.cancel')}</Button>
      <Button variant="danger" onclick={clearBackups}>{t('settings.backup_confirm')}</Button>
    {/snippet}
  </Dialog>
{/if}
