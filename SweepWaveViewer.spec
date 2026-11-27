from pathlib import Path
from PyInstaller.utils.win32.versioninfo import FixedFileInfo, StringFileInfo, StringTable, StringStruct, VarFileInfo, VarStruct, VSVersionInfo

info = {}
exec((Path(SPECPATH) / 'app_info.py').read_text(encoding='utf-8'), info)
version = info['VERSION']
package_name = info['PACKAGE_NAME']
version_tuple = tuple(int(part) for part in version.split('.')) + (0,)
version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=version_tuple, prodvers=version_tuple, mask=0x3f,
                     flags=0, OS=0x40004, fileType=1, subtype=0, date=(0, 0)),
    kids=[StringFileInfo([StringTable('040904B0', [
        StringStruct('FileDescription', info['APP_NAME']),
        StringStruct('ProductName', info['APP_NAME']),
        StringStruct('FileVersion', version),
        StringStruct('ProductVersion', version),
        StringStruct('OriginalFilename', package_name + '.exe'),
    ])]), VarFileInfo([VarStruct('Translation', [1033, 1200])])])
a = Analysis(['main.py'], pathex=[], binaries=[],
             datas=[('assets/systemsi-sweep.ico', 'assets')],
             hiddenimports=[], hookspath=[], hooksconfig={}, runtime_hooks=[],
             excludes=['PySide6.QtWebEngineCore', 'PySide6.QtWebEngineWidgets',
                       'PySide6.QtQml', 'PySide6.QtQuick', 'pyqtgraph.opengl', 'OpenGL',
                       'matplotlib', 'scipy'], noarchive=False)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name=package_name,
          debug=False, bootloader_ignore_signals=False, strip=False, upx=False,
          console=False, icon='assets/systemsi-sweep.ico', version=version_info)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name=package_name)
