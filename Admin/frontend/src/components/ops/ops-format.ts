export const when = (value: string | null | undefined) => {
    if (!value) return '-';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
};
/** "velocity_spike" reads as "Velocity spike". */
export const words = (value: string) => {
    const text = value.replace(/[_.]+/g, ' ').trim().toLowerCase();
    return text ? text[0].toUpperCase() + text.slice(1) : '-';
};
/** A date picked on screen, as the start or end of that local day with a time zone. Half-typed dates count as empty. */
export const dayBound = (day: string, end = false) => {
    const date = new Date(`${day}T${end ? '23:59:59.999' : '00:00:00'}`);
    return day && !Number.isNaN(date.getTime()) ? date.toISOString() : undefined;
};

export function saveFile(blob: Blob, name: string) {
    const url = URL.createObjectURL(blob), link = window.document.createElement('a');
    link.href = url;
    link.download = name;
    link.click();
    URL.revokeObjectURL(url);
}
