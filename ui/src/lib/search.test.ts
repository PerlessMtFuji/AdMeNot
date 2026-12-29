import { expect, test } from 'vitest';
import { compileSearch } from './search';

const APPS = [
  { name: 'PDF Reader', package: 'com.pdf.reader' }, { name: 'Skaner QR', package: 'com.scan.qr' },
  { name: 'Phone Cleaner', package: 'com.clean.phone' }, { name: 'Avast Cleaner', package: 'com.avast.cleaner' },
  { name: 'Żółta Łódź', package: 'pl.lodz' }, { name: 'X-plore (beta)', package: 'com.lonelycat' },
  { name: 'Pogoda', package: 'com.miui.weather2' }];
const found = (q: string) => APPS.filter(compileSearch(q)).map((a) => a.name);
test.each([
  ['', APPS.map((a) => a.name)], ['reader pdf', ['PDF Reader']],
  ['pdf LUB skaner', ['PDF Reader', 'Skaner QR']], ['pdf OR skaner', ['PDF Reader', 'Skaner QR']],
  ['pdf|skaner', ['PDF Reader', 'Skaner QR']], ['pdf lub skaner', []],
  ['cleaner -avast', ['Phone Cleaner']], ['cleaner NIE avast', ['Phone Cleaner']], ['cleaner NOT avast', ['Phone Cleaner']],
  ['pdf ORAZ reader', ['PDF Reader']], ['pdf AND reader', ['PDF Reader']],
  ['"phone cleaner"', ['Phone Cleaner']], ['"cleaner phone"', []],
  ['(pdf LUB cleaner) -avast', ['PDF Reader', 'Phone Cleaner']], ['pdf LUB cleaner -avast', ['PDF Reader', 'Phone Cleaner']],
  ['-(pdf LUB cleaner) com', ['Skaner QR', 'X-plore (beta)', 'Pogoda']],
  ['pakiet:com.miui', ['Pogoda']], ['Package:miui', ['Pogoda']], ['nazwa:miui', []], ['name:"phone c"', ['Phone Cleaner']],
  ['zolta lodz', ['Żółta Łódź']], ['X-plore (beta)', ['X-plore (beta)']], ['foo:bar', []],
])('%s', (q, names) => expect(found(q)).toEqual(names));
test.each(['(', ')', '()', '"', '-', 'LUB', 'NIE', 'pakiet:', '- (', 'LUB LUB'])('unfinished %s matches everything', (q) =>
  expect(found(q)).toHaveLength(APPS.length));
test.each([['"phone cl', ['Phone Cleaner']], ['(pdf LUB skaner', ['PDF Reader', 'Skaner QR']], ['pdf LUB', ['PDF Reader']],
  ['pdf)', ['PDF Reader']], ['pdf -', ['PDF Reader']]])('unfinished %s', (q, names) => expect(found(q)).toEqual(names));
// Nazwy wpisane wprost: myślnik, nawias i cudzysłów z nazwy nie mogą jej zgubić.
test.each([['X-plore (be', ['X-plore (beta)']], ['X - plore', ['X-plore (beta)']], ['„phone cleaner”', ['Phone Cleaner']],
  ['cleaner -"phone cl"', ['Avast Cleaner']], ['-pakiet:com', ['Żółta Łódź']], ['LUB pdf', ['PDF Reader']],
  ['-() pdf', ['PDF Reader']]])('literal or odd %s', (q, names) => expect(found(q)).toEqual(names));
