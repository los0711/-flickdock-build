"""Startup must leave optional native runtimes unloaded and avoid Windows WMI."""
import json,os,subprocess,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from PySide6.QtCore import QSysInfo
from update_client import update_architecture

ROOT=Path(__file__).parent

class StartupResourceTests(unittest.TestCase):
    def test_background_dialog_construction_waits_while_user_is_in_a_window(self):
        from types import SimpleNamespace
        from PySide6.QtWidgets import QApplication,QWidget
        from flickdock import ShelfManager
        app=QApplication.instance() or QApplication([])
        shelf=QWidget();dialog=QWidget();history=QWidget()
        manager=SimpleNamespace(_quitting=False,app=app,shelf=shelf,
            settings_dialog=None,lan_dialog=None,video_dialog=None,translator_dialog=None,
            clipboard_preview_dialog=None,clipboard_history=SimpleNamespace(panel=history),
            _shelf_uses_frame_budget=lambda:False)
        manager._utility_prewarm_blocked=lambda:ShelfManager._utility_prewarm_blocked(manager)
        manager._prewarm_next_utility=lambda step:ShelfManager._prewarm_next_utility(manager,step)
        built=[]
        manager._build_settings_dialog_hidden=lambda:built.append(True)
        try:
            # Both a transfer page and a static history panel need to stay
            # responsive between animation frames, when no frame clock is live.
            manager.lan_dialog=dialog
            for view in (dialog,history):
                view.show();app.processEvents()
                with patch('flickdock.QTimer.singleShot') as wake:
                    manager._prewarm_next_utility(0)
                    retry=wake.call_args.args[-1]
                    self.assertFalse(built)
                    view.hide();app.processEvents()
                    retry()
                self.assertEqual(built,[True]);built.clear()
        finally:
            for view in (history,dialog,shelf):view.deleteLater()

    def test_idle_import_does_not_load_media_runtime_or_other_platform_updater(self):
        code="import sys,json;import flickdock;print(json.dumps([n for n in sys.modules if n.startswith('PySide6.QtMultimedia') or n=='mac_updates']))"
        with tempfile.TemporaryDirectory(prefix='flickdock-idle-import-') as folder:
            result=subprocess.run([sys.executable,'-c',code],cwd=ROOT,capture_output=True,text=True,timeout=20,
                env=dict(os.environ,QT_QPA_PLATFORM='offscreen',APPDATA=folder,LOCALAPPDATA=folder))
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout),[])

    def test_update_selection_uses_native_cpu_information_without_wmi(self):
        import platform
        with patch.object(platform,'machine',side_effect=AssertionError('WMI must not run on startup')):
            self.assertEqual(update_architecture(),QSysInfo.currentCpuArchitecture().lower())
            self.assertEqual(update_architecture('AMD64'),'x86_64')
            self.assertEqual(update_architecture('aarch64'),'arm64')


if __name__=='__main__':unittest.main()
