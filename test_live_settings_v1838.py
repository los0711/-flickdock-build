"""Automatic preferences, first-frame contrast and themed color chooser."""
import json,tempfile,threading,unittest
from pathlib import Path
from unittest.mock import patch
from PySide6.QtCore import QPoint,QThread,QTimer
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtGui import QColor,QPalette
from PySide6.QtWidgets import QLabel,QPushButton,QWidget,QProgressBar
from app_settings import SettingsStore,SettingsDialog
from native_ui_common import colors,qss_color
from reference_widgets import button,css
from shelf_ui_common import FONT_FAMILY
import theme_accent,ui_theme
from test_html_native_workspace import APP,flush,until,contrast_colors


def settle_preferences(dialog):
    until(lambda:dialog._pending_theme is None)
    dialog._preference_writer.flush()
    until(lambda:not dialog._preference_writer.busy)
    flush()


class LiveSettingsTests(unittest.TestCase):
    def test_history_directory_picker_cancel_move_and_error(self):
        dialog=self.dialog
        dialog.show();flush()
        dialog.select_category('同步与剪贴板',animate=False)
        with patch('app_settings.QFileDialog.getExistingDirectory',return_value=''):
            dialog.history_browse.click()
        self.assertEqual(Path(dialog.history_folder_edit.text()),self.store.base)
        self.assertTrue(dialog.history_browse.isEnabled())
        target=self.store.base/'chosen'
        with patch('app_settings.QFileDialog.getExistingDirectory',return_value=str(target)):
            dialog.history_browse.click()
            self.assertFalse(dialog.history_browse.isEnabled())
            settle_preferences(dialog)
        self.assertTrue(dialog.history_browse.isEnabled())
        self.assertEqual(Path(dialog.history_folder_edit.text()),target)
        blocked=self.store.base/'conflict';blocked.mkdir()
        (blocked/'clipboard-history.sqlite3').write_bytes(b'user data')
        with patch('app_settings.QFileDialog.getExistingDirectory',return_value=str(blocked)):
            dialog.history_browse.click()
            settle_preferences(dialog)
        self.assertIn('已有',dialog.error_label.text())
        self.assertTrue(dialog.history_browse.isEnabled())
        self.assertEqual(Path(dialog.history_folder_edit.text()),target)
        self.assertEqual(Path(SettingsStore(self.store.base).clipboard_history_dir),target)

    def test_history_copy_leaves_the_gui_free_to_process_input(self):
        entered=threading.Event();resume=threading.Event();ticks=[]
        disk_threads=[]
        store=self.store.clipboard_history_storage()
        cache=self.store.base/'clipboard-cache'/'x'/'files';cache.mkdir(parents=True)
        doc=cache/'doc';doc.write_bytes(b'from another device')
        store.execute('remember_cloud_files','x',[doc],cache.parent)
        import shutil
        copytree=shutil.copytree
        def delayed(*args,**kwargs):
            disk_threads.append(QThread.currentThread())
            entered.set()
            if not resume.wait(3):raise RuntimeError('copy never resumed')
            return copytree(*args,**kwargs)
        timer=QTimer();timer.setInterval(5);timer.timeout.connect(lambda:ticks.append(True))
        target=self.store.base/'new-history'
        try:
            with patch('clipboard_history_store.shutil.copytree',side_effect=delayed), \
                 patch('app_settings.QFileDialog.getExistingDirectory',return_value=str(target)):
                self.dialog.history_browse.click()
                until(entered.is_set)
                timer.start();until(lambda:len(ticks)>=4)
                self.store.update(trigger_visible=False)
                resume.set();settle_preferences(self.dialog)
            self.assertEqual(store.root,target)
            self.assertFalse(SettingsStore(self.store.base).trigger_visible)
            self.assertTrue(disk_threads);self.assertTrue(all(t!=APP.thread() for t in disk_threads))
        finally:
            resume.set();timer.stop()

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.old_theme=ui_theme.current_theme();self.old_accent=theme_accent.current()
        self.store=SettingsStore(Path(self.temp.name));self.dialog=SettingsDialog(self.store)
        self.threads=[]
        def apply():
            self.threads.append(QThread.currentThread())
            theme_accent.set_color(self.store.accent_color);ui_theme.set_theme(self.store.theme)
            ui_theme.apply_application(APP,FONT_FAMILY);self.dialog.apply_theme(self.store.theme)
        self.apply=apply;self.store.changed.connect(apply)

    def tearDown(self):
        settle_preferences(self.dialog);self.dialog._preference_writer.close()
        self.dialog.hide();self.dialog.deleteLater();flush();self.temp.cleanup()
        theme_accent.set_color(self.old_accent);ui_theme.set_theme(self.old_theme);ui_theme.apply_application(APP,FONT_FAMILY)

    def test_all_preference_groups_apply_without_save_and_survive_close(self):
        self.dialog.show();flush();dialog=self.dialog
        self.assertFalse(any(b.text() in ('取消','保存设置') for b in dialog.footer_frame.findChildren(QPushButton)))
        dialog.theme_combo.setCurrentIndex(1);dialog._set_accent_color('#FFFF00')
        dialog.view_combo.setCurrentIndex(1);dialog.capture_mode_combo.setCurrentIndex(1)
        dialog.keep_empty_handle_checkbox.setChecked(False);dialog.startup_checkbox.setChecked(False)
        dialog.shake_sensitivity_spin.setValue(79);dialog.dock_position_spin.setValue(22)
        dialog.translation_switch.setChecked(False);dialog.clipboard_sync_checkbox.setChecked(False)
        settle_preferences(dialog)
        loaded=SettingsStore(self.store.base)
        for key,value in dict(theme='dark',accent_color='#FFFF00',view_mode='icons',capture_mode='copy',
                keep_empty_handle=False,autostart=False,shake_sensitivity=79,dock_position=22,
                translation_enabled=False,clipboard_sync_enabled=False).items():
            self.assertEqual(getattr(loaded,key),value,key)
        self.assertTrue(self.threads);self.assertTrue(all(t==APP.thread() for t in self.threads))
        dialog.close();flush();self.assertEqual(SettingsStore(self.store.base).accent_color,'#FFFF00')

    def test_shortcut_editor_records_and_persists_real_keyboard_input(self):
        self.dialog.show();flush();editor=self.dialog.shelf_shortcut_edit
        editor.setFocus();QTest.keyClick(editor,Qt.Key_K,Qt.ControlModifier|Qt.AltModifier)
        self.assertEqual(editor.keySequence().toString(),'Ctrl+Alt+K')
        QTest.qWait(1100);self.dialog.overview_shortcut_edit.setFocus();flush()
        settle_preferences(self.dialog)
        self.assertEqual(SettingsStore(self.store.base).shelf_shortcut,'Ctrl+Alt+K')

    def test_slow_disk_does_not_block_ui_and_rapid_reversal_keeps_latest_value(self):
        entered=threading.Event();release=threading.Event();beats=[]
        original=self.store._commit
        def commit(*args,**kwargs):
            self.assertNotEqual(QThread.currentThread(),APP.thread())
            entered.set();release.wait(3);return original(*args,**kwargs)
        timer=QTimer();timer.setInterval(5);timer.timeout.connect(lambda:beats.append(True));timer.start()
        try:
            with patch.object(self.store,'_commit',side_effect=commit):
                self.dialog._set_accent_color('#7C3AED');until(entered.is_set)
                self.dialog._set_accent_color('#0066D6');self.dialog._set_accent_color('#000000')
                until(lambda:len(beats)>=4)
                self.assertEqual(self.store.accent_color,'#000000')
                release.set();settle_preferences(self.dialog)
            self.assertEqual(SettingsStore(self.store.base).accent_color,'#000000')
        finally:release.set();timer.stop()

    def test_theme_button_slides_before_recoloring_and_rapid_reversal_keeps_latest(self):
        self.dialog.show();flush();dialog=self.dialog
        buttons=dialog._theme_segment._selection_buttons
        with patch('ui_transitions.motion_allowed',return_value=True),patch('native_ui_common.reduced_motion',return_value=False):
            with patch.object(dialog,'apply_theme',wraps=dialog.apply_theme) as apply:
                buttons[1].click()
                self.assertTrue(buttons[1].isChecked())
                self.assertEqual(dialog.theme_combo.currentData(),'dark')
                self.assertTrue(dialog._theme_segment.selection_is_moving())
                self.assertFalse(dialog.surface.dark)
                self.assertEqual(self.store.theme,'light')
                buttons[0].click()
                self.assertEqual(dialog.theme_combo.currentData(),'light')
                buttons[1].click()
                apply.assert_not_called()
                until(lambda:dialog.surface.dark)
                self.assertFalse(dialog._theme_segment.selection_is_moving())
                self.assertEqual(dialog._theme_segment._selection_rect,dialog._theme_segment._selection_target)
                self.assertTrue(all(call.args==('dark',) for call in apply.call_args_list))
                settle_preferences(dialog)
            self.assertEqual(SettingsStore(self.store.base).theme,'dark')

    def test_theme_button_under_reduced_motion_recolors_immediately(self):
        self.dialog.show();flush()
        with patch('ui_transitions.motion_allowed',return_value=False):
            self.dialog._theme_segment._selection_buttons[1].click()
            self.assertFalse(self.dialog._theme_segment.selection_is_moving())
            self.assertTrue(self.dialog.surface.dark)

    def test_closing_settings_persists_the_selected_theme(self):
        self.dialog.show();flush();dialog=self.dialog
        with patch('ui_transitions.motion_allowed',return_value=True),patch('native_ui_common.reduced_motion',return_value=False):
            dialog._theme_segment._selection_buttons[1].click();dialog.close()
            settle_preferences(dialog)
        self.assertEqual(SettingsStore(self.store.base).theme,'dark')

    def test_reopening_during_theme_save_keeps_the_new_selection(self):
        self.dialog.show();flush();dialog=self.dialog
        saving=threading.Event();release=threading.Event()
        original=self.store._commit
        def delayed_commit(*args,**kwargs):
            saving.set();release.wait(3)
            return original(*args,**kwargs)
        try:
            with patch.object(self.store,'_commit',side_effect=delayed_commit), \
                 patch('ui_transitions.motion_allowed',return_value=True), \
                 patch('native_ui_common.reduced_motion',return_value=False):
                dialog._theme_segment._selection_buttons[1].click()
                dialog.hide()
                dialog._preference_writer.flush()
                until(saving.is_set)
                dialog.show()
                self.assertTrue(dialog.surface.dark)
                self.assertTrue(dialog._theme_segment._selection_buttons[1].isChecked())
                release.set();settle_preferences(dialog)
            self.assertEqual(self.store.theme,'dark')
            self.assertEqual(dialog.theme_combo.currentData(),'dark')
        finally:release.set()

    def test_theme_change_has_no_snapshot_and_does_not_resize_window(self):
        from ui_transitions import SnapshotFade
        self.dialog.show();flush();dialog=self.dialog;geometry=dialog.geometry()
        with patch('ui_transitions.motion_allowed',return_value=True),patch('native_ui_common.reduced_motion',return_value=False):
            dialog._theme_segment._selection_buttons[1].click()
            self.assertEqual(dialog.theme_combo.currentData(),'dark')
            self.assertIsNone(dialog.surface.findChild(SnapshotFade))
            self.assertEqual(dialog.geometry(),geometry)
        settle_preferences(dialog)

    def test_chooser_surface_labels_and_first_change_button_and_progress_contrast(self):
        primary=button('测试',variant='primary');progress=QProgressBar()
        primary.resize(100,32);primary.show();QTest.mouseMove(primary,QPoint(-20,-20));flush()
        css(progress,'QProgressBar::chunk{background:@fd_action@;}')
        try:
            for theme in ('dark','light'):
                self.dialog.theme_combo.setCurrentIndex(1 if theme=='dark' else 0);settle_preferences(self.dialog)
                for color in ('#7C3AED','#FFFF00','#FFFFFF','#000000'):
                    self.dialog._set_accent_color(color);settle_preferences(self.dialog)
                    c=colors(theme)
                    primary.setAttribute(Qt.WA_UnderMouse,False)
                    image=primary.grab().toImage();dpr=image.devicePixelRatioF()
                    self.assertEqual(image.pixelColor(round(5*dpr),image.height()//2).name().upper(),c['action'].upper())
                    self.assertEqual(primary.palette().color(QPalette.ButtonText).name().upper(),c['on_action'].upper())
                    self.assertIn(c['action'],progress.styleSheet())
                    progress_ink=qss_color(c['transfer_progress_fill'])
                    self.assertEqual(progress_ink.name().lower(),c['action'].lower())
                    self.assertEqual(progress_ink.alpha(),42 if theme=='light' else 54)
                    self.assertGreaterEqual(contrast_colors(QColor(c['action']),QColor(c['on_action'])),4.5)
                self.dialog.choose_accent_color();picker=self.dialog._accent_picker;flush()
                pixel=picker.grab().toImage().pixelColor(8,8)
                self.assertEqual(pixel.name().upper(),c['popup_surface'].upper())
                labels=[label for label in picker.findChildren(QLabel) if label.isVisible() and label.text()]
                self.assertTrue(labels)
                for label in labels:
                    self.assertGreaterEqual(contrast_colors(label.palette().color(QPalette.WindowText),QColor(c['card'])),4.5,label.text())
                picker.reject();flush()
        finally:primary.close();primary.deleteLater();progress.deleteLater();flush()

    def test_dark_capsule_progress_stays_visible_in_light_application(self):
        from types import SimpleNamespace
        from PySide6.QtGui import QImage,QPainter
        from PySide6.QtCore import QRectF,Qt
        from intake_notice import CapsuleNotice
        ui_theme.set_theme('light')
        state=SimpleNamespace(_phase='syncing',_painted_progress=lambda:dict(received=50,total=100))
        for accent in ('#000000','#7C3AED'):
            theme_accent.set_color(accent);c=colors('dark')
            image=QImage(40,40,QImage.Format_ARGB32_Premultiplied);image.fill(Qt.transparent)
            painter=QPainter(image);CapsuleNotice._paint_indicator(state,painter,QRectF(0,0,40,40),c);painter.end()
            self.assertTrue(any(image.pixelColor(x,y)==QColor(c['action']) for x in range(40) for y in range(40)))

if __name__=='__main__':unittest.main()
