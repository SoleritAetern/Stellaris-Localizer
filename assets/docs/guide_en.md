# Stellaris Localizer

## Getting started

On first launch, open **Settings → Paths** and set the following folders:

1. **Default projects folder** — where new translation projects will be created.
2. **Local mods folder** — `Documents\Paradox Interactive\Stellaris\mod`.
3. **Steam Workshop mods folder** — `steamapps\workshop\content\281990`.
4. **Installed game folder** — `steamapps\common\Stellaris`.

After setting the paths, click **Continue** on first launch or **Save** in Settings.


## Creating a project

1. **Select a translation mod.** Create a mod in the Paradox launcher. It will appear in the `mod` folder and become available in the list. If you have not created one yet, select **“Translation not created yet”**.
2. **Select the target language** using the language code button next to the translation field. Russian, German, French, Spanish, Polish, Brazilian Portuguese, Simplified Chinese, Japanese and Korean are available. The interface language is selected separately in Settings.
3. **Select the source mod** you want to translate. It must contain English localization files.
4. **Select the previous version of the localization** (optional). Choose the folder of an earlier version of the source mod containing a `localisation` folder. This allows the application to identify changes to the English source text between versions.
5. **The project name is filled in automatically.** You can change it if needed.
6. Click **“Create project”** and wait for it to finish. Large mods may take some time to process.


## Working with translations

### Workspace

After creating a project, the application loads the localization files and displays them as cards. Each card contains a key, the English source text and a translation into the selected language.

- **EN** — the source text. You can select and copy it, but cannot edit it.
- **Translation** — editable text labeled with the project’s target language: RU, DE, FR and so on. Click the text once to start editing.
- **Check mark on the right** — the translation’s review status. Gray means the entry needs review; green means the translation has been confirmed.

After editing, click the check mark to confirm the translation for the current source text. Entries with remaining warnings will still appear under **“Need attention”**. You can undo confirmation with `Ctrl + Z`.

### Filters

The following filters help you work with entries:

1. **All** — shows all localization entries, including unchanged entries.
2. **Need attention** — shows untranslated entries, entries needing review and entries with diagnostic warnings.
3. **Latin characters** — shows entries containing Latin letters outside special constructs. This filter is available for Russian translations only. It can help find remaining English text, but also finds proper names and valid Latin abbreviations. Keys are excluded from this check.

### File browser

The **“FILES”** panel on the left contains the project’s localization file tree.

Indicators beside files show translation readiness. Hover over a check mark or partial circle to see detailed statistics for that file.

### Viewing related entries

The application recognizes references to other localization entries in the form `$key$`.

Hover over a reference to see its key and text in a tooltip. This lets you inspect related entries without switching files.

### Translating multiple entries

You can copy and paste multiple entries when working with external translation tools.

1. Select the cards you need and copy them. The application copies only the English text, **without keys or quotes**.
2. Translate the copied text using your preferred tool.
3. Paste the translated lines into the translation field for the project’s selected language.

To save files to a separate folder, use **Project → Export localization…**. To write them to a translation mod, use **Project → Deploy to translation mod…** and review the proposed actions before deploying.
