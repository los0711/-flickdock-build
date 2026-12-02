"""Full per-display drafts and pointer targets, without native display changes."""
import os
os.environ['QT_QPA_PLATFORM']='offscreen'
import tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch,Mock
from PySide6.QtCore import Qt,QPoint,QRect
from PySide6.QtTest import QSignalSpy,QTest
from test_html_native_workspace import APP,flush
from app_settings import SettingsStore,SettingsDialog
from display_triggers import DisplayTriggerEditor,display_id,display_values,validate_profiles


class Screen:
    def __init__(self,name,serial,area):self._name=name;self._serial=serial;self.area=area
    def name(self):return self._name
    def manufacturer(self):return 'QA'
    def model(self):return 'Display'
    def serialNumber(self):return self._serial
    def geometry(self):return self.area
    def availableGeometry(self):return self.area.adjusted(0,0,0,-40)


class DisplayTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.store=SettingsStore(Path(self.temp.name))
        self.main=Screen('Screen1','111',QRect(0,0,1920,1080));self.second=Screen('Screen2','222',QRect(-1280,120,1280,1024))
        self.primary=patch('display_triggers.QGuiApplication.primaryScreen',return_value=self.main);self.primary.start()
        self.screens=patch('display_triggers.QGuiApplication.screens',return_value=[self.main,self.second]);self.screens.start()
        self.editor=DisplayTriggerEditor(self.store);self.editor.resize(720,620);self.editor.show();flush()
    def tearDown(self):
        self.editor.close();self.editor.deleteLater();flush();self.screens.stop();self.primary.stop();self.temp.cleanup()

    def test_display_picker_switches_panels_without_changing_enable_state(self):
        row=self.editor.rows[display_id(self.second)]
        combo=self.editor.screen_combo
        combo.setCurrentIndex(combo.findData(display_id(self.second)));flush()
        self.assertTrue(row.isVisible());self.assertFalse(row.toggle.isChecked())
        self.assertFalse(self.editor.profiles())
        QTest.mouseClick(row.toggle,Qt.LeftButton,pos=QPoint(20,16));flush()
        self.assertTrue(row.toggle.isChecked())
        combo.setCurrentIndex(combo.findData(display_id(self.main)));flush()
        self.assertFalse(row.isVisible());self.assertTrue(row.toggle.isChecked())
        self.assertFalse(self.store.display_triggers)

    def test_clicking_diagram_edges_changes_position_without_toggling_trigger(self):
        for screen,enabled in ((self.main,True),(self.second,False)):
            key=display_id(screen)
            combo=self.editor.screen_combo
            combo.setCurrentIndex(combo.findData(key));flush()
            row=self.editor.rows[key]
            original=row.selected
            target='top' if original!='top' else 'left'
            toggles=QSignalSpy(row.toggle.toggled)
            profiles=QSignalSpy(self.editor.profiles_changed)
            for edge in (original,target,target):
                button=row.diagram.buttons[edge]
                QTest.mouseClick(button,Qt.LeftButton,pos=button.rect().center())
                self.assertEqual(row.selected,edge)
                self.assertEqual(row.toggle.isChecked(),enabled)
                self.assertTrue(row.edge_buttons[edge].isChecked())
            self.assertEqual(toggles.count(),0)
            self.assertEqual(profiles.count(),1)
            self.assertEqual(self.editor.profiles()[key]['enabled'],enabled)
            self.assertEqual(self.editor.profiles()[key]['edge'],target)
            QTest.mouseClick(row.toggle,Qt.LeftButton,pos=row.toggle.rect().center())
            self.assertEqual(toggles.count(),1)
            self.assertEqual(self.editor.profiles()[key]['enabled'],not enabled)

    def test_complete_independent_profiles_roundtrip_hotplug_and_cancel(self):
        row=self.editor.rows[display_id(self.second)];row.toggle.setChecked(True)
        row.set_edge('bottom')
        for key,value in dict(position=73,length=246,thickness=12,opacity=61).items():row.controls[key].setValue(value)
        row.color='#12ab34';row.changed.emit()
        draft=self.editor.profiles();values=display_values(self.store,self.second,dict(display_triggers=draft))
        self.assertEqual([values[k] for k in ('enabled','dock_edge','dock_position','dock_length','dock_thickness','dock_opacity','dock_color')],[True,'bottom',73,246,12,61,'#12ab34'])
        self.assertEqual(display_values(self.store,self.main)['dock_color'],self.store.dock_color)
        self.assertFalse(self.store.display_triggers)
        self.screens.return_value=[self.main];self.editor.refresh();flush()
        self.screens.return_value=[self.second,self.main];self.editor.refresh();flush()
        self.assertEqual(self.editor.rows[display_id(self.second)].profile(),draft[display_id(self.second)])
        self.store.update(display_triggers=draft);loaded=SettingsStore(Path(self.temp.name))
        self.assertEqual(loaded.display_triggers,draft)
        row=self.editor.rows[display_id(self.second)];row.controls['length'].setValue(400)
        self.editor.load_values();self.assertEqual(row.controls['length'].value(),246)
        self.assertIs(self.editor.pages.currentWidget(),self.editor.rows[display_id(self.main)])
        for field,value in (('length',601),('thickness',True),('opacity',-1),('color','red')):
            with self.subTest(field=field),self.assertRaises(ValueError):validate_profiles({display_id(self.second):dict(draft[display_id(self.second)],**{field:value})})

    def test_settings_save_cancel_and_toggle_blank_area(self):
        from test_live_settings_v1838 import settle_preferences
        view=SettingsDialog(self.store);view.select_category('外观与交互');view.show();flush()
        try:
            control=view.keep_empty_handle_checkbox;before=control.isChecked();holder=control.parentWidget()
            QTest.mouseClick(holder,Qt.LeftButton,pos=QPoint(10,holder.height()//2));flush();self.assertEqual(control.isChecked(),before)
            QTest.mouseClick(control,Qt.LeftButton,pos=QPoint(20,16));flush();self.assertNotEqual(control.isChecked(),before)
            row=view.display_trigger_editor.rows[display_id(self.second)];row.toggle.setChecked(True);row.controls['length'].setValue(256)
            settle_preferences(view);view.close();flush();view.load_values();view.show();flush()
            row=view.display_trigger_editor.rows[display_id(self.second)];self.assertTrue(row.toggle.isChecked())
            self.assertEqual(row.controls['length'].value(),256)
            row.controls['length'].setValue(257);settle_preferences(view)
            self.assertEqual(SettingsStore(Path(self.temp.name)).display_triggers[display_id(self.second)]['length'],257)
        finally:view.hide();view.deleteLater();flush()

    def test_display_tabs_and_parameter_cards_fit_the_settings_document(self):
        view=SettingsDialog(self.store);view.show();flush()
        try:
            picker=view.display_trigger_editor
            first,second=map(display_id,(self.main,self.second))
            self.assertTrue(picker.rows[first].isVisible())
            self.assertFalse(picker.rows[second].isVisible())
            for width,height in ((892,632),(1100,760),(740,560)):
                view.resize(width,height);view.select_category('外观与交互');flush()
                for key in (second,first,second):
                    picker.screen_combo.setCurrentIndex(picker.screen_combo.findData(key));flush()
                row=picker.rows[second]
                self.assertTrue(row.isVisible())
                self.assertFalse(picker.rows[first].isVisible())
                for control in (*row.controls.values(),*row.sliders.values(),row.color_button):
                    ancestor=control.parentWidget()
                    while ancestor is not view.body:
                        self.assertTrue(ancestor.rect().contains(control.mapTo(ancestor,control.rect().bottomRight())))
                        ancestor=ancestor.parentWidget()
                sections=[view.body_layout.itemAt(i).widget() for i in range(view.body_layout.count()) if view.body_layout.itemAt(i).widget().isVisible()]
                last=sections[-1]
                self.assertLessEqual(view.body.height(),max(view.scroll.viewport().height(),last.geometry().bottom()+32))
                for first_section,second_section in zip(sections,sections[1:]):
                    self.assertLess(first_section.geometry().bottom(),second_section.geometry().top())
        finally:view.hide();view.deleteLater();flush()

    def test_settings_reopen_resolves_scroll_before_showing_the_window(self):
        from flickdock import ShelfManager
        from window_chrome import WindowChrome
        view=SettingsDialog(self.store)
        manager=SimpleNamespace(settings_dialog=view,update_notice=None,shortcut_error='',startup_error='',
            _sync_status=None,updates=SimpleNamespace(state='idle',state_payload={}),
            account_panel=SimpleNamespace(set_sync_status=Mock()),shelf=SimpleNamespace(hide_immediately=Mock()),
            _note_ui=Mock(),_remember_overview_position=Mock(),reset_drag_gesture=Mock(),
            _render_settings_update=Mock(),_refresh_account_cloud_heading=Mock(),update_handles=Mock())
        manager._center_dialog=lambda dialog:ShelfManager._center_dialog(manager,dialog)
        try:
            with patch.object(WindowChrome,'_available',return_value=self.main.availableGeometry()), \
                    patch('settings_navigation.motion_allowed',return_value=True):
                ShelfManager.show_settings(manager);flush()
                bar=view.scroll.verticalScrollBar()
                self.assertEqual(bar.value(),0)
                view.select_category('同步与剪贴板',animate=False)
                bar.setValue(bar.value()+34)
                retained=bar.value()
                self.assertGreater(retained,0)
                view.hide();flush()

                show=view.show
                at_show=[]
                def record_show():
                    at_show.append(bar.value())
                    show()

                changes=QSignalSpy(bar.valueChanged)
                with patch.object(view,'show',side_effect=record_show):
                    ShelfManager.show_settings(manager)
                    self.assertEqual(at_show,[0])
                    self.assertEqual(bar.value(),0)
                    QTest.qWait(300)
                    self.assertEqual(bar.value(),0)
                    self.assertEqual(view.category_list.currentRow(),0)
                    self.assertEqual([changes.at(index)[0] for index in range(changes.count())],[0])

                    view.hide();flush()
                    ShelfManager.show_settings(manager,category='账号与设备')
                    account_position=bar.value()
                    self.assertGreater(account_position,0)
                    self.assertLess(account_position,retained)
                    self.assertEqual(at_show,[0,account_position])
                    self.assertEqual(view.category_list.currentRow(),1)
                    self.assertEqual(view._anchor_navigation.motion.state(),view._anchor_navigation.motion.Stopped)
                    QTest.qWait(300)
                    self.assertEqual(bar.value(),account_position)
        finally:view.hide();view.deleteLater();flush()

    def test_every_sidebar_page_scrolls_into_the_visible_settings_viewport(self):
        view=SettingsDialog(self.store);view.show();flush()
        try:
            with patch('settings_navigation.motion_allowed',return_value=False):
                for width,height in ((784,632),(740,560),(1100,760)):
                    view.resize(width,height)
                    for _ in range(4):flush()
                    for index,(name,sections) in enumerate(view.setting_categories):
                        with self.subTest(size=(width,height),name=name):
                            item=view.category_list.item(index)
                            view.category_list.scrollToItem(item)
                            QTest.mouseClick(view.category_list.viewport(),Qt.LeftButton,
                                             pos=view.category_list.visualItemRect(item).center())
                            for _ in range(4):flush()
                            section=sections[0]
                            self.assertIs(section.parentWidget(),view.body)
                            self.assertFalse(section.visibleRegion().isEmpty())
                            self.assertGreater(section.visibleRegion().boundingRect().height(),35)
                            self.assertEqual(view.category_list.currentRow(),index)
                            for card in sections:
                                self.assertIs(card.parentWidget(),view.body)
            for control in (view.video_prompt_checkbox,view.translation_switch,view.translation_language,
                            view.update_body_button,view.reference_about_button,view.shake_sensitivity_slider):
                view.scroll.ensureWidgetVisible(control)
                flush()
                self.assertFalse(control.visibleRegion().isEmpty(),control.accessibleName())
        finally:view.hide();view.deleteLater();flush()

    def test_edge_demos_play_automatically_when_scrolled_into_view(self):
        view=SettingsDialog(self.store);view.show();flush()
        try:
            trigger=view.display_trigger_editor
            magnetic=view.magnetic_editor
            diagrams=(trigger.pages.currentWidget().diagram,magnetic.diagram)
            with patch('monitor_diagram.motion_allowed',return_value=True):
                for diagram in diagrams:
                    view.scroll.ensureWidgetVisible(diagram)
                    for _ in range(4):flush()
                    self.assertEqual(diagram.demo.state(),diagram.demo.Running)
                    phase_images=[]
                    for step in (.14,.44,.81):
                        diagram.demo.setCurrentTime(round(step*diagram.demo.duration()))
                        phase_images.append(diagram.grab().toImage())
                    self.assertNotEqual(phase_images[0],phase_images[1])
                    self.assertNotEqual(phase_images[1],phase_images[2])
                    diagram.demo.setCurrentTime(diagram.demo.duration())
                    self.assertEqual(diagram.demo.state(),diagram.demo.Running)
                    view.scroll.verticalScrollBar().setValue(0);flush()
                    self.assertEqual(diagram.demo.state(),diagram.demo.Stopped)
            with patch('monitor_diagram.motion_allowed',return_value=False):
                for diagram in diagrams:
                    view.scroll.ensureWidgetVisible(diagram)
                    for _ in range(4):flush()
                    self.assertEqual(diagram.demo.state(),diagram.demo.Stopped)
                    self.assertGreater(diagram.demo_time,0.)
            self.assertEqual(trigger.profiles(),self.store.display_triggers)
            self.assertEqual(magnetic.values(),self.store.magnetic_edges)
        finally:view.hide();view.deleteLater();flush()

    def test_automatic_demo_stops_on_display_switch_and_when_gate_is_disabled(self):
        view=SettingsDialog(self.store);view.show();flush()
        try:
            picker=view.display_trigger_editor
            main=picker.rows[display_id(self.main)].diagram
            secondary=picker.rows[display_id(self.second)].diagram
            with patch('monitor_diagram.motion_allowed',return_value=True):
                view.scroll.ensureWidgetVisible(main)
                for _ in range(4):flush()
                self.assertEqual(main.demo.state(),main.demo.Running)
                view.trigger_visible_checkbox.setChecked(False)
                self.assertEqual(main.demo.state(),main.demo.Stopped)
                view.trigger_visible_checkbox.setChecked(True)
                self.assertEqual(main.demo.state(),main.demo.Running)
                picker.screen_combo.setCurrentIndex(picker.screen_combo.findData(display_id(self.second)))
                for _ in range(4):flush()
                self.assertEqual(main.demo.state(),main.demo.Stopped)
                self.assertEqual(secondary.demo.state(),secondary.demo.Stopped)
                picker.rows[display_id(self.second)].toggle.setChecked(True)
                view.scroll.ensureWidgetVisible(secondary)
                for _ in range(4):flush()
                self.assertEqual(secondary.demo.state(),secondary.demo.Running)
                view.hide()
                self.assertEqual(secondary.demo.state(),secondary.demo.Stopped)
        finally:view.hide();view.deleteLater();flush()

    def test_all_enabled_draft_handles_receive_geometry_and_are_shown(self):
        from flickdock import ShelfManager
        from dock_handle import DockHandle
        from dock_geometry import trigger_rect
        row=self.editor.rows[display_id(self.second)];row.toggle.setChecked(True);row.set_edge('left');row.controls['position'].setValue(73)
        manager=SimpleNamespace(settings=self.store,_quitting=False,settings_open=lambda:True,_settings_prompt_active=lambda:False,dock_preview=SimpleNamespace(hide=Mock()),settings_edge_hint=SimpleNamespace(hide=Mock()))
        manager.edges={};manager._dock_preview_values=None;manager.shelves=[]
        for screen in (self.main,self.second):
            edge=SimpleNamespace(display=screen,visible=False)
            edge.values=lambda edge=edge:display_values(manager.settings,edge.display,manager._dock_preview_values)
            edge.position_at_edge=lambda edge=edge:setattr(edge,'rect',trigger_rect(edge.display.availableGeometry(),edge.values()['dock_edge'],edge.values()['dock_position'],edge.values()['dock_length'],edge.values()['dock_thickness']))
            edge.hide=lambda edge=edge:setattr(edge,'visible',False)
            edge.show_handle=lambda edge=edge:setattr(edge,'visible',edge.values()['enabled'])
            manager.edges[display_id(screen)]=edge
        manager.edge=next(iter(manager.edges.values()))
        manager._position_edges=lambda:ShelfManager._position_edges(manager);manager.update_handles=lambda:ShelfManager.update_handles(manager)
        ShelfManager.preview_dock(manager,dict(display_triggers=self.editor.profiles()))
        for edge in manager.edges.values():self.assertTrue(edge.visible)
        self.assertEqual(manager.edges[display_id(self.second)].rect.left(),-1280)
        ShelfManager.preview_dock(manager,None);self.assertFalse(manager.edges[display_id(self.second)].visible)


if __name__=='__main__':unittest.main()
