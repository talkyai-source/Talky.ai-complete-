// Decimals per currency, as the server credits them (billing_catalog.py _EXPONENTS).
const WHOLE = ['JPY', 'KRW', 'VND', 'CLP', 'BIF', 'DJF', 'GNF', 'KMF', 'MGA', 'PYG', 'RWF', 'VUV', 'XAF', 'XOF', 'XPF'];
const THREE = ['BHD', 'JOD', 'KWD', 'OMR', 'TND'];
export const currencyExponent = (currency: string) => WHOLE.includes(currency.toUpperCase()) ? 0 : THREE.includes(currency.toUpperCase()) ? 3 : 2;

/** "12.50" typed by a person, as the server's minor units; null when it is not a price above zero. */
export function toMinorUnits(text: string, currency: string): number | null {
    const exponent = currencyExponent(currency);
    const match = /^(\d+)(?:\.(\d+))?$/.exec(text.trim());
    if (!match || (match[2]?.length ?? 0) > exponent) return null;
    const value = Number(match[1]) * 10 ** exponent + Number((match[2] ?? '').padEnd(exponent, '0') || 0);
    return value > 0 && value <= 10_000_000 ? value : null;
}
