<script lang="ts">
  import { t } from '../lib/i18n/index.svelte';
  import Button from '../ui/Button.svelte';
  import Dialog from '../ui/Dialog.svelte';

  let { onpick, onclose }: { onpick: (q: string) => void; onclose: () => void } = $props();
  const EXAMPLES = ['and', 'or', 'not', 'phrase', 'group', 'package', 'name'];
</script>

<Dialog title={t('search.title')} oncancel={onclose} fit>
  <table class="w-full border-collapse text-sm">
    <thead>
      <tr class="text-left text-xs font-bold">
        <th class="border-b border-line py-2 pr-6">{t('search.col_type')}</th>
        <th class="border-b border-line py-2">{t('search.col_finds')}</th>
      </tr>
    </thead>
    <tbody>
      {#each EXAMPLES as key (key)}
        {@const query = t(`search.examples.${key}.query`)}
        <tr class="border-b border-[var(--color-surface-2)]">
          <td class="py-2 pr-6 whitespace-nowrap">
            <button type="button" onclick={() => onpick(query)}
              class="mono rounded-md bg-accent-soft px-2 py-1 font-semibold text-accent hover:underline">{query}</button>
          </td>
          <td class="py-2">{t(`search.examples.${key}.text`)}</td>
        </tr>
      {/each}
    </tbody>
  </table>
  <p class="mt-3 max-w-[56ch] text-sm">{t('search.note')}</p>
  {#snippet actions()}<Button onclick={onclose}>{t('common.close')}</Button>{/snippet}
</Dialog>
