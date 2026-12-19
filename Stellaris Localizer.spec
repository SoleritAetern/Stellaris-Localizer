# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['gui_main.py'],
    pathex=[],
    binaries=[],
    datas=[('assets', 'assets')],
    hiddenimports=['cryptography.hazmat.bindings._rust'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
if not any(name.replace('\\', '/').startswith('cryptography/hazmat/bindings/_rust')
           for name, _, _ in a.binaries):
    raise RuntimeError('cryptography native binding missing from main application')
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    contents_directory='_internal',
    name='Stellaris Localizer',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['assets/icons/app.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='Stellaris Localizer',
)

# Independent onefile: no data or runtime is borrowed from the main onedir.
updater = Analysis(
    ['updater_main.py'],
    pathex=[],
    binaries=[],
    datas=[],
    hiddenimports=['cryptography.hazmat.bindings._rust'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['PySide6', 'shiboken6', 'spylls'],
    noarchive=False,
    optimize=0,
)
updater_modules = {
    'src', 'src.app_info', 'src._update_windows', 'src.updater',
    'src.update_apply', 'src.update_archive', 'src.update_handoff',
    'src.update_installation', 'src.update_limits', 'src.update_manifest',
    'src.update_process', 'src.update_releases', 'src.update_restart',
    'src.update_storage', 'src.update_recovery',
}
if not any(name.replace('\\', '/').startswith('cryptography/hazmat/bindings/_rust')
           for name, _, _ in updater.binaries):
    raise RuntimeError('cryptography native binding missing from Updater')
for name, source, kind in updater.pure + updater.binaries + updater.datas:
    normalized = name.replace('\\', '/').casefold()
    if (name.startswith('src.') and name not in updater_modules
            or any(part in normalized for part in ('pyside6', 'shiboken6', 'spylls'))):
        raise RuntimeError('Unexpected editor/Qt dependency in Updater: ' + name)
updater_pyz = PYZ(updater.pure)
updater_exe = EXE(
    updater_pyz,
    updater.scripts,
    updater.binaries,
    updater.datas,
    [],
    name='Updater',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['assets/icons/app.ico'],
)
