# Application icons

`app_source.png` is the unchanged 900 x 900 master. The system icon is derived
from its centered 700 x 700 crop at (100, 99), retaining the entire emblem and
transparent padding around the orbit and stars. Each size is downsampled directly
from that crop, preserving the original colors and proportions.

`app.ico` contains 32-bit RGBA PNG frames at 16, 24, 32, 48, 64, 128 and 256 px.
`app.png` is the matching 256 px fallback. `resources.set_application_icon()` uses
the ICO for Qt windows; the PyInstaller specification also embeds it in the EXE.

## About dialog buttons

The application uses `app.ico` / `app.png` for its logo. About uses these supplied
monochrome SVGs for its icon-only buttons, with instant captions and accessible names:

- `github.svg`
- `guide_book.svg`
- `discord.svg`

`resources.themed_svg_icon()` fits their painted bounds to a common 18 px canvas
and applies semantic icon colors at render time for dark-theme contrast.
Original SVGs are not changed. This opt-in loader does not recolor the app logo
or other decorative images. No external assets are downloaded by the app.
The existing PyInstaller specification includes this directory via `assets`.

Public URLs, including the Discord invitation, are configured in `src/app_info.py`.

## Update notification

`circle-check.svg`, `download.svg` and `x.svg` are small outline marks rendered by
the same `themed_svg_icon()` loader. The availability indicator uses the existing
`action.accent` role; action icons use semantic icon colors. No separate palette
or external icon runtime is needed.
