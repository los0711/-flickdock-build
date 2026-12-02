"""Drag the real entries, preserving original paths and mode service state."""
import tempfile,unittest,threading,time
from unittest.mock import patch
from pathlib import Path
from PySide6.QtCore import QPoint,QPointF,QMimeData,QUrl,Qt
from PySide6.QtGui import QDragEnterEvent,QDragMoveEvent,QDropEvent,QDragLeaveEvent
from PySide6.QtWidgets import QWidget,QPushButton
from PySide6.QtTest import QTest
from test_html_native_workspace import APP,flush,until
from transfer_entry import TransferEntryRouter
from app_settings import SettingsStore
from lan_panel import LanDialog
from test_html_native_lan import FakeLan
from wan_transfer import WanTransferService


class EntryTests(unittest.TestCase):
    def test_prewarmed_mode_accepts_drops_before_and_after_switch(self):
        from types import SimpleNamespace
        from flickdock import ShelfManager
        with tempfile.TemporaryDirectory() as directory:
            base=Path(directory);lan=FakeLan();wan=WanTransferService(base/'wan',enabled=False)
            dialog=LanDialog(lan,SettingsStore(base/'profile'))
            try:
                manager=SimpleNamespace(_quitting=False,_shelf_uses_frame_budget=lambda:False)
                ShelfManager._prewarm_transfer_other(manager,dialog,wan)
                panel=dialog._panels[wan]
                self.assertIs(dialog.panel.service,lan)
                self.assertTrue(all(widget.acceptDrops() for widget in (panel,*panel.findChildren(QWidget))))
                self.assertIs(dialog.set_service(wan),panel)
                self.assertIs(dialog.set_service(lan).service,lan)
                self.assertEqual(dialog.panel_stack.count(),2)
            finally:dialog.hide();dialog.deleteLater();wan.close();wan.deleteLater();flush()

    def test_only_the_targeted_transfer_option_animates_and_stops(self):
        from transfer_entry import TransferDropSurface
        root=QWidget();root.resize(240,160);surface=TransferDropSurface(root);surface.resize(220,108)
        root.show();surface.show();flush()
        try:
            with patch('native_ui_common.reduced_motion',return_value=False):
                surface.set_target(None)
                lan=surface.border_motions['lan'];wan=surface.border_motions['wan']
                self.assertEqual(lan.animation.state(),lan.animation.Stopped)
                surface.set_target('lan',QPoint(60,24));self.assertEqual(lan.animation.state(),lan.animation.Running)
                lan.animation.setCurrentTime(60);first=surface.grab().toImage()
                lan.animation.setCurrentTime(lan.animation.duration());second=surface.grab().toImage()
                from PySide6.QtCore import QRect
                self.assertNotEqual(first.copy(QRect(0,0,220,52)),second.copy(QRect(0,0,220,52)))
                self.assertEqual(first.copy(QRect(0,55,220,52)),second.copy(QRect(0,55,220,52)))
                self.assertEqual(lan.animation.state(),lan.animation.Stopped)
                QTest.qWait(40);self.assertEqual(second,surface.grab().toImage())
                surface.set_target('wan',QPoint(60,77))
                for motion in (lan,wan):motion.animation.setCurrentTime(90)
                self.assertTrue(0<lan.progress<1);self.assertTrue(0<wan.progress<1)
                surface.set_target(None)
                for motion in (lan,wan):
                    motion.animation.setCurrentTime(motion.animation.duration())
                    self.assertEqual(motion.progress,0.);self.assertEqual(motion.animation.state(),motion.animation.Stopped)
        finally:root.hide();root.deleteLater();flush()

    def test_mode_switch_updates_the_live_page_without_capture_and_keeps_slider_inside(self):
        with tempfile.TemporaryDirectory() as directory:
            base=Path(directory);lan=FakeLan();wan=WanTransferService(base/'wan',enabled=False)
            dialog=LanDialog(lan,SettingsStore(base/'profile'));dialog.show();flush()
            try:
                from PySide6.QtCore import QRectF
                segment=dialog.mode_segment
                animation=segment._selection_animation
                with patch('ui_transitions.motion_allowed',return_value=True), \
                     patch.object(dialog.panel_stack,'grab',side_effect=AssertionError('page capture during switch')):
                    for mode,service in (('wan',wan),('lan',lan),('wan',wan)):
                        current=QRectF(segment._selection_rect)
                        dialog.set_service(service)
                        self.assertIs(dialog.panel_stack.currentWidget(),dialog.panel)
                        self.assertTrue(dialog.panel.drop_zone.isVisible())
                        self.assertEqual(segment._selection_rect,current)
                        for time_at in (10,35,60):
                            animation.setCurrentTime(time_at)
                            self.assertTrue(QRectF(segment.rect()).contains(segment._selection_rect))
                    animation.setCurrentTime(animation.duration())
                    self.assertEqual(segment._selection_rect,QRectF(dialog.mode_buttons['wan'].geometry()))
            finally:dialog.hide();dialog.deleteLater();wan.close();wan.deleteLater();flush()

    def test_slow_network_path_information_never_blocks_mode_switch_or_duplicates_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            base=Path(directory);path=base/'slow.bin';path.write_bytes(b'original')
            lan=FakeLan();wan=WanTransferService(base/'wan',enabled=False)
            dialog=LanDialog(lan,SettingsStore(base/'profile'));dialog.show();dialog.set_service(wan);dialog.set_service(lan);flush()
            entered=threading.Event();release=threading.Event();calls=[];native_stat=Path.stat;main=threading.get_ident()
            def slow_stat(candidate,*args,**kwargs):
                if str(candidate)==str(path):
                    calls.append(threading.get_ident())
                    if threading.get_ident()==main:raise AssertionError('File probe blocked GUI')
                    entered.set();release.wait(3)
                return native_stat(candidate,*args,**kwargs)
            try:
                with patch('file_metadata.Path.stat',side_effect=None,autospec=True) as probe:
                    probe.side_effect=slow_stat
                    dialog.panel.queue_paths([str(path)]);until(entered.is_set)
                    before=time.perf_counter();panel=dialog.set_service(wan)
                    self.assertLess(time.perf_counter()-before,.15)
                    self.assertEqual(panel._queued_paths,[str(path)]);self.assertEqual(len(calls),1)
                    release.set();until(lambda:panel.file_metadata.request(str(path)) is not None)
                self.assertEqual(panel.file_metadata.request(str(path))['size'],len(b'original'))
            finally:release.set();dialog.hide();dialog.deleteLater();wan.close();wan.deleteLater();flush()

    def test_drag_choose_modes_preserves_all_original_paths_and_does_not_import_shelf(self):
        root=QWidget();root.resize(440,420);button=QPushButton('文件互传',root);button.setGeometry(20,360,180,34)
        calls=[];router=TransferEntryRouter(root,button,lambda mode,paths:calls.append((mode,paths)))
        root.show();flush()
        mime=QMimeData();paths=[(Path(tempfile.gettempdir())/'flickdock original'/name).as_posix()
                              for name in ('file one.bin','file two.bin')]
        mime.setUrls([QUrl.fromLocalFile(path) for path in paths])
        try:
            for mode,y in (('lan',25),('wan',77)):
                enter=QDragEnterEvent(button.rect().center(),Qt.CopyAction,mime,Qt.LeftButton,Qt.NoModifier)
                APP.sendEvent(button,enter);self.assertTrue(enter.isAccepted());self.assertTrue(router.surface.isVisible())
                point=QPoint(60,y)
                APP.sendEvent(router.surface,QDragEnterEvent(point,Qt.CopyAction,mime,Qt.LeftButton,Qt.NoModifier))
                move=QDragMoveEvent(point,Qt.CopyAction,mime,Qt.LeftButton,Qt.NoModifier)
                APP.sendEvent(router.surface,move);self.assertEqual(router.surface.active,mode)
                drop=QDropEvent(QPointF(point),Qt.CopyAction,mime,Qt.LeftButton,Qt.NoModifier)
                APP.sendEvent(router.surface,drop);self.assertTrue(drop.isAccepted())
                self.assertEqual(calls[-1],(mode,paths));until(lambda:not router.surface.isVisible())
            enter=QDragEnterEvent(button.rect().center(),Qt.CopyAction,mime,Qt.LeftButton,Qt.NoModifier)
            APP.sendEvent(button,enter);APP.sendEvent(button,QDragLeaveEvent());until(lambda:not router.surface.isVisible())
            self.assertEqual(len(calls),2)
            text=QMimeData();text.setText('ordinary shelf content')
            enter=QDragEnterEvent(button.rect().center(),Qt.CopyAction,text,Qt.LeftButton,Qt.NoModifier)
            self.assertFalse(router.eventFilter(button,enter));self.assertFalse(router.surface.isVisible())
        finally:root.hide();root.deleteLater();flush()

    def test_cached_panels_share_pending_files_but_keep_inputs_and_services_separate(self):
        with tempfile.TemporaryDirectory() as directory:
            base=Path(directory);path=base/'original.bin';path.write_bytes(b'original')
            lan=FakeLan();wan=WanTransferService(base/'wan',enabled=False)
            dialog=LanDialog(lan,SettingsStore(base/'profile'));dialog.show();flush()
            try:
                native=dialog.winId();geometry=dialog.geometry();first=dialog.panel
                first.queue_paths([str(path)]);second=dialog.set_service(wan)
                second.peer_code_input.setText('1234')
                self.assertEqual(second._queued_paths,[str(path)])
                self.assertIs(dialog.set_service(lan),first);self.assertIs(first.service,lan)
                self.assertEqual(first._queued_paths,[str(path)])
                self.assertIs(dialog.set_service(wan),second);self.assertEqual(second.peer_code_input.text(),'1234')
                self.assertEqual(dialog.winId(),native);self.assertEqual(dialog.geometry(),geometry)
                self.assertTrue(dialog.mode_buttons['wan'].isChecked());self.assertFalse(dialog.mode_buttons['lan'].isChecked())
            finally:dialog.hide();dialog.deleteLater();wan.close();wan.deleteLater();flush()

    def test_local_receive_code_uses_the_theme_accent_and_peer_input_keeps_its_surface(self):
        from native_ui_common import colors
        from PySide6.QtGui import QColor,QPalette
        import theme_accent
        previous=theme_accent.current()
        self.addCleanup(theme_accent.set_color,previous)
        theme_accent.set_color('#207CD8')
        with tempfile.TemporaryDirectory() as directory:
            base=Path(directory);wan=WanTransferService(base/'wan',enabled=False)
            dialog=LanDialog(wan,SettingsStore(base/'profile'));dialog.show();flush()
            try:
                panel=dialog.panel;panel.send_code_value.setEnabled(True);panel.send_code_value.setText('AB23')
                for theme in ('light','dark'):
                    dialog.apply_theme(theme);flush()
                    self.assertEqual(panel.send_code_value.height(),panel.peer_code_input.height())
                    palette=colors(theme)
                    self.assertEqual(panel.send_code_value.palette().color(QPalette.ButtonText),QColor(palette['action']))
                    for field,role in ((panel.send_code_value,'control'),(panel.peer_code_input,'input')):
                        image=field.grab().toImage();ratio=image.devicePixelRatio()
                        pixel=image.pixelColor(round(8*ratio),round((field.height()-8)*ratio))
                        self.assertEqual(pixel.name(),QColor(palette[role]).name(),(theme,field.objectName(),pixel.name()))
                    panel.peer_code_input.setText('EF67');self.assertEqual(panel.peer_code_input.text(),'EF67')
            finally:dialog.hide();dialog.deleteLater();wan.close();wan.deleteLater();flush()

    def test_remote_device_remove_icon_only_appears_on_hover_and_delete_still_works(self):
        from PySide6.QtCore import QEvent,QRect
        from PySide6.QtGui import QColor,QImage,QMouseEvent,QPainter
        from PySide6.QtWidgets import QStyle,QStyleOptionViewItem
        from lan_panel import DEVICE_ACTION_SHIFT_PX
        with tempfile.TemporaryDirectory() as directory:
            base=Path(directory);wan=WanTransferService(base/'wan',enabled=False)
            dialog=LanDialog(wan,SettingsStore(base/'profile'));dialog.show();flush()
            try:
                combo=dialog.panel.devices;combo.clear();combo.addItem('设备','fixture-id');combo.addItem('设备 2','fixture-2');combo.setEnabled(True)
                combo.showPopup();flush();view=combo.view();index=view.model().index(0,0);option=QStyleOptionViewItem()
                option.rect=QRect(0,0,320,56);option.font=view.font();option.palette=view.palette()
                snapshots=[]
                for hover in (False,True):
                    option.state=QStyle.State_Enabled|QStyle.State_Selected|(QStyle.State_MouseOver if hover else QStyle.State_None)
                    image=QImage(320,56,QImage.Format_ARGB32);image.fill(QColor('#171717'))
                    painter=QPainter(image);view.itemDelegate().paint(painter,option,index);painter.end();snapshots.append(image)
                action=QRect(option.rect.right()-30-DEVICE_ACTION_SHIFT_PX,18,22,22)
                self.assertNotEqual(snapshots[0].copy(action),snapshots[1].copy(action))
                viewport=view.viewport();before=viewport.grab().toImage();point=view.visualRect(index).center()
                move=QMouseEvent(QEvent.MouseMove,QPointF(point),QPointF(viewport.mapToGlobal(point)),Qt.NoButton,Qt.NoButton,Qt.NoModifier)
                APP.sendEvent(viewport,move);flush();after=viewport.grab().toImage()
                rect=view.visualRect(index);action=QRect(rect.right()-30-DEVICE_ACTION_SHIFT_PX,rect.center().y()-11,22,22)
                self.assertNotEqual(before.copy(action),after.copy(action),'mouse hover must reveal the remove icon')
                APP.sendEvent(viewport,QEvent(QEvent.Leave));flush()
                self.assertEqual(viewport.grab().toImage().copy(action),before.copy(action),'leaving the list must hide the remove icon')
                selected=[];combo.remove_requested.connect(selected.append);view.setCurrentIndex(index)
                with patch.object(wan,'remove_peer'):
                    QTest.keyClick(view,Qt.Key_Delete)
                self.assertEqual(selected,['fixture-id'])
            finally:dialog.hide();dialog.deleteLater();wan.close();wan.deleteLater();flush()


import test_html_native_workspace as workspace_fixture


class DropFeedbackOwnershipTests(unittest.TestCase):
    setUp=workspace_fixture.WorkspaceTests.setUp
    tearDown=workspace_fixture.WorkspaceTests.tearDown
    overview=workspace_fixture.WorkspaceTests.overview

    def test_compact_chooser_clears_and_blocks_the_underlying_empty_target(self):
        self.shelf.files['permanent'].clear();self.shelf.refresh();flush()
        zone=self.shelf.zones['permanent'];router=self.shelf.transfer_entry
        mime=QMimeData();mime.setUrls([QUrl.fromLocalFile(self.paths[0])])
        self.shelf._highlight_content_drop(True)
        self.assertTrue(zone.icon.border_motion.active)
        APP.sendEvent(self.shelf.lan_button,QDragEnterEvent(QPointF(20,15),Qt.CopyAction,mime,Qt.LeftButton,Qt.NoModifier))
        self.assertTrue(router.surface.isVisible())
        self.assertFalse(zone.drop_highlight);self.assertFalse(zone.icon._hovered)
        self.assertFalse(zone.icon.border_motion.active)
        for y in (25,77):
            APP.sendEvent(router.surface,QDragEnterEvent(QPointF(60,y),Qt.CopyAction,mime,Qt.LeftButton,Qt.NoModifier))
            APP.sendEvent(router.surface,QDragMoveEvent(QPointF(60,y),Qt.CopyAction,mime,Qt.LeftButton,Qt.NoModifier))
            self.shelf._highlight_content_drop(True)
            zone._set_card_hover(True)
            self.assertFalse(zone.icon.border_motion.active)
            self.assertFalse(zone.icon._hovered)
            self.assertEqual(router.surface.active,'lan' if y==25 else 'wan')
        point=zone.mapTo(self.shelf,zone.icon.geometry().center())
        APP.sendEvent(self.shelf,QDragEnterEvent(QPointF(point),Qt.CopyAction,mime,Qt.LeftButton,Qt.NoModifier))
        APP.sendEvent(self.shelf,QDragMoveEvent(QPointF(point),Qt.CopyAction,mime,Qt.LeftButton,Qt.NoModifier))
        self.assertFalse(router.surface.isVisible());self.assertTrue(zone.icon.border_motion.active)
        self.assertFalse(self.events)

    def test_populated_overview_tracks_a_file_without_covering_input_or_queuing_twice(self):
        popup=self.overview()
        area=popup.drop_router.file_area
        viewport=popup.scroll.viewport()
        source=self.base/'A new file.txt';source.write_text('test')
        mime=QMimeData();mime.setUrls([QUrl.fromLocalFile(str(source))])
        first=QPointF(24,28);second=QPointF(140,62)
        def make(event_type,point):
            return event_type(point,Qt.CopyAction,mime,Qt.LeftButton,Qt.NoModifier)
        enter=make(QDragEnterEvent,first)
        APP.sendEvent(viewport,enter)
        self.assertTrue(enter.isAccepted())
        self.assertTrue(area.isVisible())
        self.assertTrue(area.testAttribute(Qt.WA_TransparentForMouseEvents))
        move=make(QDragMoveEvent,second)
        APP.sendEvent(viewport,move)
        self.assertEqual(area.motion.pointer._targets,{'x':140.,'y':62.})
        drop=make(QDropEvent,second)
        APP.sendEvent(viewport,drop)
        self.assertTrue(drop.isAccepted())
        self.assertEqual(self.shelf.files['permanent'].count(str(source)),1)
        until(lambda:area.isHidden())

    def test_overview_chooser_owns_feedback_until_drag_returns_to_the_shelf(self):
        self.shelf.files['permanent'].clear();self.shelf.refresh();popup=self.overview()
        target=popup.empty_drop;router=popup.transfer_entry
        mime=QMimeData();mime.setUrls([QUrl.fromLocalFile(self.paths[0])])
        target.set_drag_active(True);self.assertTrue(target.border_motion.active)
        APP.sendEvent(popup.lan_nav,QDragEnterEvent(QPointF(20,15),Qt.CopyAction,mime,Qt.LeftButton,Qt.NoModifier))
        self.assertTrue(router.surface.isVisible());self.assertFalse(target.border_motion.active)
        target.set_drag_active(True);self.assertFalse(target.border_motion.active)
        point=target.mapTo(popup,target.rect().center())
        APP.sendEvent(popup,QDragMoveEvent(QPointF(point),Qt.CopyAction,mime,Qt.LeftButton,Qt.NoModifier))
        self.assertFalse(router.surface.isVisible());self.assertTrue(target.border_motion.active)
        self.assertFalse(self.events)


if __name__=='__main__':unittest.main()
