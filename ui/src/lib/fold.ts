/** Bez diakrytyków i wielkości liter; `ł` nie rozkłada się w NFD, więc osobno. */
export function fold(s: string): string {
  return s.normalize('NFD').replace(/[\u0300-\u036f]/g, '').replace(/ł/gi, 'l').toLowerCase();
}
