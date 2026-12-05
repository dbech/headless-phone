import { DEVICE_CATALOG, DOCS_URL } from "../types/devices";

export function Footer() {
  const links: Array<[string, string]> = [
    ["Docs", DOCS_URL],
    ["GitHub", DEVICE_CATALOG.repoUrl],
    ["Releases", `${DEVICE_CATALOG.repoUrl}/releases`],
    ["WASM licenses", "/licenses/WASM-SOURCES-AND-LICENSES.txt"],
  ];
  return (
    <footer className="mt-16 border-t border-line pt-5 pb-8 text-[13px] text-faint">
      <ul className="flex flex-wrap gap-x-4 gap-y-1">
        <li>AGPL-3.0-only</li>
        {links.map(([label, href]) => (
          <li key={label}>
            <a href={href} target="_blank" rel="noreferrer" className="text-muted no-underline hover:text-fg hover:underline">
              {label}
            </a>
          </li>
        ))}
      </ul>
      <p className="mt-2">Runs locally in your browser. Zero proprietary Android blobs redistributed.</p>
    </footer>
  );
}
