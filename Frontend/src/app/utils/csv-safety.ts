import { utils } from 'xlsx';

export function spreadsheetSafeCell(value: unknown): unknown {
  if (typeof value !== 'string') return value;

  const firstNonWhitespace = value.replace(/^[\s\uFEFF]+/, '');
  if (/^[\t\r\n]/.test(value) || /^[=+\-@]/.test(firstNonWhitespace)) {
    return `'${value}`;
  }
  return value;
}

export function csvEscapeCell(value: unknown): string {
  const safeValue = spreadsheetSafeCell(value);
  const text = safeValue === null || safeValue === undefined
    ? ''
    : typeof safeValue === 'object'
      ? JSON.stringify(safeValue)
      : String(safeValue);
  return `"${text.replace(/"/g, '""')}"`;
}

export function toSpreadsheetSafeCsv(
  rows: readonly Record<string, unknown>[],
  headers?: readonly string[]
): string {
  if (rows.length === 0) return '';

  const columns = headers
    ? [...headers]
    : Array.from(new Set(rows.flatMap((row) => Object.keys(row))));
  const data = [
    columns.map(spreadsheetSafeCell),
    ...rows.map((row) => columns.map((column) => spreadsheetSafeCell(row[column])))
  ];

  return utils.sheet_to_csv(utils.aoa_to_sheet(data));
}
