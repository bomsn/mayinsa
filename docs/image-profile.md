# Mayinsa design system

Mayinsa uses neutral dark surfaces, restrained controls, Inter Variable for the interface,
and serif display typography for authentication headlines.
The mark (`mark.svg`, with dark/light/monochrome variants in `docs/brand/`) is a
geometric M constructed from crisp folded ribbons (`#ededee` front pillars and V-ribbon,
`#61636c` recessed 45-degree fold triangles, and `#8dd3ff` apex beacon on dark surfaces).
Page titles and the wordmark beside the mark are supplied by `names.py`.

## Shared tokens

The authoritative values live in `src/mayinsa/interfaces/web/style.css`.
Use these tokens instead of adding a second palette or cascading color overrides.

| Role | Value |
| --- | --- |
| Workspace | `#101113` |
| Navigation | `#0b0c0e` |
| Reading surface | `#161719` |
| Raised control | `#1d1e21` |
| Hover | `#242529` |
| Selected | `#27292d` |
| Text / primary action | `#ededee` |
| Secondary text | `#a2a3ad` |
| Quiet text | `#8a8c96` |
| Divider | `#2c2d32` |
| Focus / pinned icon | `#8dd3ff` |
| Error | `#ff9898` |

Use 4px corners for controls, dialogs, and the reader; 2px for small icon frames
and metadata badges. Library rows use square edges and separators. No colored
card backgrounds, rounded logo tile, decorative status dots, or per-type palettes.

Inter Variable is hosted locally with its SIL Open Font License. Georgia is the
system serif for the login display headline. Functional text is 11-14px; reader
body text is 14px with generous line spacing. Headings use moderate weights.
Use the shared line-icon sprite. The mark is a crisp SVG, never a raster crop.

## Interaction rules

- Navigation labels, selected controls, and content change together. Show matching
  cached data immediately, or layout-sized placeholders. Never retain another
  project's entries beneath the new heading.
- Reads are revalidated. Obsolete requests are cancelled; request generations
  also guard responses. Background reader updates preserve the chosen tab.
- Creation and editing show a pending memory immediately. Archiving removes the
  entry and updates the count immediately. Revocation removes the connection
  with a pending status. Failed writes restore the previous view and preserve
  the editor draft. Successful writes are reconciled with server data.
- Pending state overlays delayed reads. A late read cannot undo an in-flight
  edit or archive. Caches are bounded and live only in the current page.
- A successful write is separate from refresh: a failed refresh must never
  roll back a save that the server confirmed.
- Content transitions last 160ms; dialogs 140ms. Respect reduced motion.
- Keep desktop pagination and reader actions visible. Long content scrolls
  inside the reader; mobile readers are bounded to 80% of viewport height.

## Acceptance checks

Test cold and cached navigation with delayed real responses, rapid project
switches, history selection during a delayed detail fetch, confirmed writes,
failed writes with preserved drafts, archive and revoke rollback, and mobile
overflow. Use an isolated database. Transport failures may be injected; memory
and OAuth business logic must remain real.
