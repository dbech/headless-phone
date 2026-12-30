import { expect, test } from "@playwright/test";

test("renders the 3-step installer, gates experimental devices and Frigate, exports CLI config, and exercises OPFS in Chromium", async ({
  page,
}) => {
  await page.route("**/api/releases", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        repository: "dbech/headless-phone",
        fetchedAt: "2026-12-04T00:00:00Z",
        releases: [
          {
            tag: "v0.1.0",
            name: "headless-phone v0.1.0",
            prerelease: false,
            publishedAt: "2026-12-03T18:12:27Z",
            htmlUrl: "https://github.com/dbech/headless-phone/releases/tag/v0.1.0",
            targetCommitish: "master",
            checksums: {
              id: 1,
              name: "SHA256SUMS.txt",
              size: 682,
              updatedAt: "2026-12-03T18:12:27Z",
              proxyUrl: "/api/releases/v0.1.0/SHA256SUMS.txt?v=1-1",
              githubUrl: "https://github.com/dbech/headless-phone/releases/download/v0.1.0/SHA256SUMS.txt",
              digest: null,
            },
            devices: {
              raven: {
                codename: "raven",
                bootBundle: {
                  id: 2,
                  name: "headless-phone-boot-raven.tar.zst",
                  size: 34256257,
                  updatedAt: "2026-12-03T18:12:27Z",
                  proxyUrl: "/api/releases/v0.1.0/headless-phone-boot-raven.tar.zst?v=2-1",
                  githubUrl:
                    "https://github.com/dbech/headless-phone/releases/download/v0.1.0/headless-phone-boot-raven.tar.zst",
                  digest: null,
                },
                rootfsByDistro: {
                  debian: {
                    id: 3,
                    name: "userdata-raven.simg.zst",
                    size: 232103288,
                    updatedAt: "2026-12-03T18:12:27Z",
                    proxyUrl: "/api/releases/v0.1.0/userdata-raven.simg.zst?v=3-1",
                    githubUrl:
                      "https://github.com/dbech/headless-phone/releases/download/v0.1.0/userdata-raven.simg.zst",
                    digest: null,
                  },
                },
                licenseDocs: [],
                sourceArchives: [],
              },
            },
          },
        ],
      }),
    });
  });

  const consoleErrors: string[] = [];
  page.on("console", (msg) => {
    if (msg.type() === "error") consoleErrors.push(msg.text());
  });

  await page.goto("/");

  // Header navigation and footer landmark expose live Docs links.
  await expect(
    page.getByRole("navigation", { name: "External links" }).getByRole("link", { name: "Docs", exact: true })
  ).toHaveAttribute("href", "https://docs.headless-phone.funnyhat.club/");
  await expect(
    page.getByRole("contentinfo").getByRole("link", { name: "Docs", exact: true })
  ).toHaveAttribute("href", "https://docs.headless-phone.funnyhat.club/");

  // Step 1: Configure. Verified devices (raven, flame, oriole, pdx223, rango) are offered by default; experimental ones stay hidden.
  await expect(page.getByRole("heading", { name: "Configure", exact: true })).toBeVisible();
  const deviceSelect = page.getByRole("combobox", { name: "Phone", exact: true });
  await expect(deviceSelect).toHaveValue("raven");
  await expect(deviceSelect.locator("option", { hasText: "Google Pixel 6 Pro (raven)" })).toHaveCount(1);
  await expect(deviceSelect.locator("option", { hasText: "Google Pixel 4 (flame)" })).toHaveCount(1);
  await expect(deviceSelect.locator("option", { hasText: "Google Pixel 6 (oriole)" })).toHaveCount(1);
  await expect(deviceSelect.locator("option", { hasText: "Sony Xperia 1 IV (pdx223)" })).toHaveCount(1);
  await expect(deviceSelect.locator("option", { hasText: "Google Pixel 10 Pro Fold (rango)" })).toHaveCount(1);
  await expect(deviceSelect.locator("option", { hasText: "Xiaomi Redmi Pad SE (xun)" })).toHaveCount(0);

  // Experimental devices stay hidden until explicitly opted into.
  await page.getByText("Image options", { exact: true }).click();
  // Verified Boot defaults to automatic (browser-generated empty AVB0 header); custom mode requires a file.
  const vbmetaSelect = page.getByRole("combobox", { name: "Verified Boot (vbmeta)", exact: true });
  await expect(vbmetaSelect).toHaveValue("auto");
  await vbmetaSelect.selectOption("custom");
  await expect(page.getByRole("button", { name: "Continue to Connect" })).toBeDisabled();
  await vbmetaSelect.selectOption("auto");
  await expect(page.getByRole("button", { name: "Continue to Connect" })).toBeEnabled();

  await page.getByLabel("Show experimental devices").check();
  await expect(deviceSelect.locator("option", { hasText: "Xiaomi Redmi Pad SE (xun)" })).toHaveCount(1);
  await expect(deviceSelect).toHaveValue("raven");
  await page.getByLabel("Show experimental devices").uncheck();
  await expect(deviceSelect.locator("option", { hasText: "Xiaomi Redmi Pad SE (xun)" })).toHaveCount(0);
  await expect(deviceSelect.locator("option", { hasText: "Sony Xperia 1 IV (pdx223)" })).toHaveCount(1);

  // Latest release loads and is selected.
  await expect(page.getByRole("combobox", { name: "Release", exact: true })).toHaveValue("v0.1.0");
  await expect(page.getByText("headless-phone-boot-raven.tar.zst")).toBeVisible();
  await expect(page.getByText("userdata-raven.simg.zst")).toBeVisible();

  // First-boot settings + Wi-Fi client/AP mode switch + password visibility toggles + Frigate gate for v0.1.0 inside More options.
  await page.getByLabel("Hostname").fill("raven-e2e");
  await page.getByRole("switch", { name: "Wi-Fi" }).check();
  const wifiModeSelect = page.getByRole("combobox", { name: "Mode", exact: true });
  await expect(wifiModeSelect).toHaveValue("client");
  await wifiModeSelect.selectOption("ap");
  await expect(page.getByRole("combobox", { name: "Band", exact: true })).toHaveValue("2.4ghz");
  await expect(page.getByLabel("AP IPv4 address", { exact: true })).toHaveAttribute("placeholder", "10.42.0.1/24");
  await wifiModeSelect.selectOption("client");
  await expect(page.getByLabel("AP IPv4 address", { exact: true })).toHaveCount(0);
  const pskInput = page.getByLabel("Passphrase", { exact: true });
  await pskInput.fill("sample-wifi-pass");
  await expect(pskInput).toHaveAttribute("type", "password");
  await page.getByRole("button", { name: "Show Wi-Fi passphrase" }).click();
  await expect(pskInput).toHaveAttribute("type", "text");
  await expect(pskInput).toHaveValue("sample-wifi-pass");
  await page.getByRole("button", { name: "Hide Wi-Fi passphrase" }).click();
  await expect(pskInput).toHaveAttribute("type", "password");
  await expect(pskInput).toHaveValue("sample-wifi-pass");
  await pskInput.fill("");
  await page.getByRole("switch", { name: "Wi-Fi" }).uncheck();

  await page.getByText("More options", { exact: true }).click();
  const sshPassInput = page.getByLabel("Password", { exact: true });
  await sshPassInput.fill("sample-ssh-pass");
  await expect(sshPassInput).toHaveAttribute("type", "password");
  await page.getByRole("button", { name: "Show SSH password" }).click();
  await expect(sshPassInput).toHaveAttribute("type", "text");
  await expect(sshPassInput).toHaveValue("sample-ssh-pass");
  await page.getByRole("button", { name: "Hide SSH password" }).click();
  await expect(sshPassInput).toHaveAttribute("type", "password");
  await expect(sshPassInput).toHaveValue("sample-ssh-pass");
  await sshPassInput.fill("");
  await expect(page.getByText(/Unavailable on v0\.1\.0/)).toBeVisible();
  await expect(page.getByRole("switch", { name: /Set up Frigate NVR/ })).toBeDisabled();

  // Pixel 4 (flame) enables external-RTSP Frigate (with Qualcomm Venus 5.4) without internal camera lenses.
  await deviceSelect.selectOption("flame");
  const flameFrigateSwitch = page.getByRole("switch", { name: /Set up Frigate NVR/ });
  await expect(flameFrigateSwitch).toBeEnabled();
  await flameFrigateSwitch.check();
  await expect(page.getByRole("combobox", { name: "Cameras", exact: true })).toHaveValue("external-only");
  await expect(page.getByRole("combobox", { name: "Lenses", exact: true })).toHaveCount(0);
  await expect(page.getByText(/Pixel 4 \(flame\) Frigate support requires v0\.6\.0\+/)).toBeVisible();
  await flameFrigateSwitch.uncheck();
  await deviceSelect.selectOption("raven");
  await expect(page.getByRole("switch", { name: /Set up Frigate NVR/ })).toBeDisabled();

  // CLI export.
  await page.getByRole("button", { name: "Export for CLI" }).click();
  const dialog = page.getByRole("dialog", { name: "Export for CLI" });
  await expect(dialog.getByText('local-hostname: "raven-e2e"')).toBeVisible();
  await expect(dialog.getByText(/simg2img userdata-raven\.simg rootfs-raven\.ext4/)).toBeVisible();
  await dialog.getByRole("button", { name: "Close" }).click();
  await expect(dialog).toBeHidden();

  // Step 2: Connect.
  await page.getByRole("button", { name: "Continue to Connect" }).click();
  await expect(page.getByRole("heading", { name: "Connect", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Connect phone" })).toBeEnabled();
  await expect(page.getByRole("button", { name: "Continue to Install" })).toBeDisabled();

  expect(consoleErrors).toEqual([]);

  // Verify real Chromium OPFS SyncAccessHandle works inside a dedicated Web Worker
  const opfsWorkerResult = await page.evaluate(async () => {
    const workerCode = `
      self.onmessage = async () => {
        try {
          const root = await navigator.storage.getDirectory();
          const name = "headless-scratch-e2e-check.bin";
          const fh = await root.getFileHandle(name, { create: true });
          const sync = await fh.createSyncAccessHandle();
          const sample = new Uint8Array(4096);
          sample[0] = 0x53; sample[1] = 0xef; sample[4095] = 0x42;
          const wrote = sync.write(sample, { at: 0 });
          sync.flush();
          const readBack = new Uint8Array(4096);
          const got = sync.read(readBack, { at: 0 });
          sync.close();
          await root.removeEntry(name);
          self.postMessage({ ok: wrote === 4096 && got === 4096 && readBack[0] === 0x53 && readBack[4095] === 0x42 });
        } catch (err) {
          self.postMessage({ ok: false, error: String(err) });
        }
      };
    `;
    const blobUrl = URL.createObjectURL(new Blob([workerCode], { type: "application/javascript" }));
    try {
      return await new Promise<{ ok: boolean; error?: string }>((resolve) => {
        const w = new Worker(blobUrl);
        w.onmessage = (e) => {
          w.terminate();
          resolve(e.data);
        };
        w.postMessage("run");
      });
    } finally {
      URL.revokeObjectURL(blobUrl);
    }
  });

  expect(opfsWorkerResult.ok, opfsWorkerResult.error).toBe(true);
});
