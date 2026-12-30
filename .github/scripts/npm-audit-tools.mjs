// Reads `npm audit --json` on standard input. Fails on a high or critical advisory in a development tool
// that is not listed for this folder, by its own number and with a reason. Arguments: known file, folder.
// What ships to customers is checked by the step before this one, without any list.
import { readFileSync } from 'node:fs';

export function judge(report, known) {
    const found = new Map();
    if (!report?.vulnerabilities || typeof report.vulnerabilities !== 'object') return { errors: ['The audit gave no answer.'], notes: [] };
    for (const entry of Object.values(report.vulnerabilities)) {
        for (const via of entry.via) {
            if (typeof via === 'object' && ['high', 'critical'].includes(via.severity)) found.set(via.url.split('/').pop(), `${via.name}: ${via.title}`);
        }
    }
    const errors = [], notes = [];
    for (const [id, text] of found) if (!known[id]) errors.push(`New: ${id} ${text}`);
    for (const [id, reason] of Object.entries(known)) {
        if (typeof reason !== 'string' || reason.length < 20) errors.push(`${id} needs a reason.`);
        else if (found.has(id)) notes.push(`Known: ${id} ${found.get(id)} (${reason})`);
        else notes.push(`No longer reported, remove it from the list: ${id}`);
    }
    return { errors, notes };
}

if (process.argv[2]) {
    let report;
    try { report = JSON.parse(readFileSync(0, 'utf8')); } catch { report = null; }
    const known = JSON.parse(readFileSync(process.argv[2], 'utf8'))[process.argv[3]];
    const { errors, notes } = known ? judge(report, known) : { errors: [`No list for ${process.argv[3]}.`], notes: [] };
    for (const line of notes) console.log(line);
    for (const line of errors) console.error(`::error::${line}`);
    process.exit(errors.length ? 1 : 0);
}
