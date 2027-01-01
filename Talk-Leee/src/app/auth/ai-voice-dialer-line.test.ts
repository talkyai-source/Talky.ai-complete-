/**
 * The "AI Voice Dialer" line under the logo on the sign-in, sign-up and
 * forgot-password pages uses the muted text colour in light mode. The pale tan
 * it had (#D2B48C on white) is too faint to read. This is a guard on the class;
 * the contrast itself is measured in the browser.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { test } from "node:test";

const PAGES = ["login/login-client.tsx", "register/register-client.tsx", "forgot-password/page.tsx"];

for (const page of PAGES) {
    test(`the AI Voice Dialer line on ${page} uses the muted text colour`, () => {
        const source = fs.readFileSync(path.join(process.cwd(), "src/app/auth", page), "utf8");
        const at = source.indexOf("AI Voice Dialer");
        assert.equal(at > 0, true);
        const opening = source.slice(source.lastIndexOf("<p", at), at);
        assert.equal(opening.includes("text-muted-foreground"), true, opening);
        assert.equal(opening.includes("#D2B48C"), false, opening);
    });
}
