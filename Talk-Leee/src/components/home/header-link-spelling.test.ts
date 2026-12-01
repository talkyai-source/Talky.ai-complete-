import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

// One spelling per address.
//
// The header writes its links without a trailing slash (navbar.tsx) and the proxy redirects each to its final
// address (proxy.ts, trailingSlashRedirectPath). The router opens a link from a route shape it has already learned
// without asking the server (optimistic routing, on by default: next/dist/client/components/segment-cache/
// optimistic-routes.js), and it learns a shape from any link it prefetched. So a single link to "/contact/" on the
// pricing page made the header's "/contact" open with no request for its route: the redirect never happened and the
// address bar kept "/contact", an address that answers 308.
//
// The behaviour is proven in the browser by tests/public-conversion-flow.spec.ts (W9a-T4 at phone width). A rendered
// unit test cannot see the difference, because next/link drops the trailing slash when it renders outside a build.
// This file is the guard on the source text.

const here = path.dirname(fileURLToPath(import.meta.url));
const srcRoot = path.resolve(here, "..", "..");

function sourceFiles(dir: string): string[] {
    const found: string[] = [];
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
        const full = path.join(dir, entry.name);
        if (entry.isDirectory()) {
            found.push(...sourceFiles(full));
        } else if (/\.tsx?$/.test(entry.name) && !/\.test\.tsx?$/.test(entry.name) && !entry.name.endsWith(".d.ts")) {
            found.push(full);
        }
    }
    return found;
}

function escapeForPattern(text: string): string {
    return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

test("an address the header links to is not written with a trailing slash anywhere in the source", () => {
    const navbarSource = readFileSync(path.join(here, "navbar.tsx"), "utf8");
    const headerAddresses = [...new Set([...navbarSource.matchAll(/href(?:: |=)"(\/[^"#?]+)"/g)].map((match) => match[1]))]
        .filter((address) => address !== "/");
    // The reading above found the header's own links: without these two the check below would check nothing.
    assert.ok(headerAddresses.includes("/contact"), `the header's contact link was not found: ${headerAddresses.join(", ")}`);
    assert.ok(headerAddresses.includes("/pricing"), `the header's pricing link was not found: ${headerAddresses.join(", ")}`);
    for (const address of headerAddresses) {
        assert.ok(!address.endsWith("/"), `the header writes ${address} with a trailing slash; every other link to it must match`);
    }

    const offenders: string[] = [];
    for (const file of sourceFiles(srcRoot)) {
        const lines = readFileSync(file, "utf8").split("\n");
        lines.forEach((line, index) => {
            for (const address of headerAddresses) {
                // href="/contact/"  href={"/contact/"}  href: "/contact/"  and the same with a #hash or ?query after the slash.
                const slashed = new RegExp(`href(?:=\\{?|: )["'\`]${escapeForPattern(address)}/(?:[#?][^"'\`]*)?["'\`]`);
                if (slashed.test(line)) offenders.push(`${path.relative(srcRoot, file).replace(/\\/g, "/")}:${index + 1} writes ${address}/`);
            }
        });
    }
    assert.deepEqual(offenders, [], "write these links exactly as the header does (no trailing slash)");
});
