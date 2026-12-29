<script lang="ts">
  import { t } from '../lib/i18n/index.svelte';
  import Icon from '../ui/Icon.svelte';
  import Tooltip from '../ui/Tooltip.svelte';
  import SearchHelp from './SearchHelp.svelte';

  type Props = { value: string; label: string; placeholder: string; autofocus?: boolean };
  let { value = $bindable(), label, placeholder, autofocus = false }: Props = $props();
  let help = $state(false);
</script>

<!-- Przycisk stoi obok <label>, nie w nim: kliknięcie nie może przenosić fokusu do pola. -->
<div class="field flex flex-1 items-center gap-2 rounded-xl pr-2.5 text-soft">
  <label class="flex min-w-0 flex-1 items-center gap-2.5 py-2 pl-3.5">
    <Icon name="search" />
    <!-- svelte-ignore a11y_autofocus -->
    <input type="search" {autofocus} class="min-w-0 flex-1 bg-transparent text-ink outline-none" bind:value
      {placeholder} aria-label={label} />
  </label>
  <Tooltip text={t('search.hint')} class="flex-none">
    <button type="button" aria-label={t('search.help')} aria-haspopup="dialog" onclick={() => (help = true)}
      class="grid rounded-full p-1 text-soft outline-none hover:text-ink focus-visible:ring-2 focus-visible:ring-[var(--color-accent)]">
      <Icon name="info" />
    </button>
  </Tooltip>
</div>
{#if help}
  <SearchHelp onpick={(q) => { value = q; help = false; }} onclose={() => (help = false)} />
{/if}
