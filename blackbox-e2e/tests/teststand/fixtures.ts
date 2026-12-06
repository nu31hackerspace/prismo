/**
 * Playwright fixture that provides a page signed in as the test user. The
 * user is seeded straight into the stack's database and the session cookie
 * minted locally (see lib/session.ts), as if they had signed up with Google
 * earlier — the suite never talks to Google.
 */
import { test as base, expect, type Page } from "@playwright/test";
import { signIn } from "./lib/session";
import { config } from "./lib/env";
import { run } from "./lib/exec";

const READ_HEALTH_LOG = [
  "import os",
  "for n in ('health.log.1', 'health.log'):",
  "    if n in os.listdir():",
  "        print(open(n).read(), end='')",
].join("\n");

export const test = base.extend<{ page: Page }>({
  page: async ({ page }, use, testInfo) => {
    await signIn(page.context());
    await page.goto("/devices");
    await expect(page.locator("h1", { hasText: "My Devices" })).toBeVisible({
      timeout: 15_000,
    });
    await use(page);
    // The job only reads the device log once every spec has run, by which
    // time later specs have rotated a failure's evidence away.
    if (testInfo.status !== testInfo.expectedStatus) {
      const { stdout } = await run(
        config.mpremoteBin,
        ["connect", config.serialPort, "exec", READ_HEALTH_LOG],
        { check: false, timeoutMs: 60_000 },
      );
      await testInfo.attach("device-health.log", {
        body: stdout,
        contentType: "text/plain",
      });
    }
  },
});

export { expect };
