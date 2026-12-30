import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';
import starlightLinksValidator from 'starlight-links-validator';

export default defineConfig({
  site: 'https://docs.headless-phone.funnyhat.club',
  integrations: [
    starlight({
      title: 'headless-phone',
      description:
        'Bare-metal Debian 13 (trixie) arm64 + Docker directly on repurposed smartphones — installation, on-device OTA updates, brownout protection, hardware acceleration CLIs, recipes, and device porting.',
      logo: {
        src: './src/assets/icon.svg',
        alt: 'headless-phone',
      },
      favicon: '/favicon.svg',
      social: [
        {
          icon: 'github',
          label: 'GitHub',
          href: 'https://github.com/dbech/headless-phone',
        },
        {
          icon: 'laptop',
          label: 'WebUSB Installer',
          href: 'https://headless-phone.funnyhat.club',
        },
      ],
      editLink: {
        baseUrl: 'https://github.com/dbech/headless-phone/edit/master/docs-site/',
      },
      customCss: ['./src/styles/custom.css'],
      expressiveCode: {
        themes: ['github-dark-default', 'github-light-default'],
        styleOverrides: {
          borderRadius: '0.45rem',
        },
      },
      plugins: [starlightLinksValidator()],
      sidebar: [
        {
          label: 'Getting Started',
          items: [
            { label: 'Overview & Supported Devices', slug: 'getting-started/overview' },
            { label: 'WebUSB Browser Installer', slug: 'getting-started/web-installer' },
            { label: 'Offline CLI Flashing', slug: 'getting-started/cli-flashing' },
            { label: 'First Boot, Cloud-Init & Recovery', slug: 'getting-started/first-boot' },
          ],
        },
        {
          label: 'Operations & Maintenance',
          items: [
            {
              label: 'On-Device OTA Updates',
              slug: 'operations/ota-updates',
              badge: { text: 'New', variant: 'tip' },
            },
            {
              label: 'Power, Charging & Brownout Guard',
              slug: 'operations/power-and-brownout',
              badge: { text: 'New', variant: 'tip' },
            },
            { label: 'Firmware, Watchdog & A/B Safety', slug: 'operations/firmware-and-ab' },
            { label: 'System Services & Customization', slug: 'operations/system-services' },
          ],
        },
        {
          label: 'Hardware & Peripherals',
          items: [
            { label: 'Hardware Overview & Zero-Blob Model', slug: 'hardware/overview' },
            { label: 'Camera ISP & Multi-Lens Capture', slug: 'hardware/camera' },
            { label: 'Hardware Video (MFC) & JPEG Codecs', slug: 'hardware/video-and-jpeg' },
            { label: 'Tensor Edge TPU & Mali-G78 GPU', slug: 'hardware/tpu-and-gpu' },
            { label: 'Audio, Haptics, Sensors & Optics', slug: 'hardware/audio-haptics-sensors' },
            { label: 'GNSS, Bluetooth, NFC & UWB Radios', slug: 'hardware/radios-and-gnss' },
          ],
        },
        {
          label: 'Recipes',
          items: [
            { label: 't3os Agent Host (Unofficial arm64)', slug: 'recipes/t3os-agent-host' },
            { label: 'All-in-One Frigate AI NVR', slug: 'recipes/frigate-nvr' },
            { label: 'Kismet RF Observer & WIDS', slug: 'recipes/kismet-wids' },
            { label: 'KDE Plasma Desktop (Arch)', slug: 'recipes/kde-desktop' },
            { label: 'Docker & Headless Hardening', slug: 'recipes/docker-and-hardening' },
          ],
        },
        {
          label: 'Porting & Development',
          items: [
            { label: 'Building from Source', slug: 'porting/building-from-source' },
            { label: 'Adding & Porting New Devices', slug: 'porting/adding-new-devices' },
          ],
        },
      ],
    }),
  ],
});
