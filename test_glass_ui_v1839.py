"""Protect the solid page color and crisp scrolling using isolated Qt widgets."""
import os
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from app_settings import SettingsComboBox, SettingsSurface
from native_ui_common import colors
from settings_navigation import install_smooth_scrolling


class GlassUiTests(unittest.TestCase):
    def test_light_window_background_is_solid_reference_gray(self):
        app=QApplication.instance() or QApplication([])
        surface=SettingsSurface()
        surface.resize(150,100)
        self.assertEqual(surface.grab().toImage().pixelColor(75,50).getRgb(),(227,228,232,255))

    def test_translator_language_list_does_not_paint_blur_strips_over_items(self):
        from translator_store import TranslatorStore
        from translator_widgets import LanguagePopup
        app=QApplication.instance() or QApplication([])
        install_smooth_scrolling(app)
        owner=QWidget()
        owner.show()
        with tempfile.TemporaryDirectory() as directory:
            popup=LanguagePopup(TranslatorStore(directory,autoload=False),owner)
            try:
                popup.configure('en')
                popup.show()
                QTest.qWait(80)
                bar=popup.list.verticalScrollBar()
                self.assertGreater(bar.maximum(),0)
                bar.setValue(bar.maximum()//2)
                QTest.qWait(50)
                self.assertFalse(hasattr(popup.list,'_flickdock_edge_fade'))
            finally:
                popup.close()
                owner.close()

    def test_scrollable_popup_keeps_rounded_frame_and_unblurred_items(self):
        app = QApplication.instance() or QApplication([])
        install_smooth_scrolling(app)
        owner = QWidget()
        menu = SettingsComboBox(owner)
        for _ in range(40):
            menu.addItem('Choice')
        owner.show()
        try:
            for theme in ('light', 'dark'):
                with self.subTest(theme=theme):
                    menu.dark = theme == 'dark'
                    menu.showPopup()
                    QTest.qWait(60)
                    p = menu.view().window()
                    self.assertTrue(p.mask().isEmpty())
                    surface=p.grab().toImage()
                    self.assertEqual(surface.pixelColor(0,0).alpha(),0)
                    self.assertGreater(surface.pixelColor(p.width()//2,1).alpha(),0)
                    view = menu.view()
                    bar = view.verticalScrollBar()
                    self.assertGreater(bar.maximum(), 0)
                    bar.setValue(bar.maximum() // 2)
                    QTest.qWait(25)
                    self.assertFalse(hasattr(view, '_flickdock_edge_fade'))
                    menu.hidePopup()
        finally:
            owner.close()

    def test_language_search_reuses_rounded_surface_and_filters_in_both_themes(self):
        import ui_theme
        from native_ui_common import qss_color
        from translator_store import TranslatorStore
        from translator_widgets import LanguagePopup
        from PySide6.QtWidgets import QToolButton

        app=QApplication.instance() or QApplication([])
        former=ui_theme.current_theme()
        with tempfile.TemporaryDirectory() as directory:
            store=TranslatorStore(directory,autoload=False)
            popup=LanguagePopup(store)
            try:
                for theme in ('light','dark'):
                    with self.subTest(theme=theme):
                        ui_theme.set_theme(theme)
                        popup.configure('en',allow_auto=False)
                        popup.show()
                        app.processEvents()
                        search=popup.search
                        self.assertEqual(search.height(),36)
                        self.assertGreaterEqual(search.cursorRect().left(),30)
                        self.assertIn('border:0',search.styleSheet())
                        frame=search.grab().toImage()
                        ratio=frame.devicePixelRatio()
                        self.assertEqual(frame.pixelColor(round((search.width()-12)*ratio),round(18*ratio)),
                                         qss_color(colors(theme)['input']))
                        search.setText('日语')
                        self.assertEqual(popup.list.count(),1)
                        clear=search.findChild(QToolButton)
                        self.assertTrue(clear.isVisible())
                        clear.click()
                        self.assertEqual(search.text(),'')
                        self.assertGreater(popup.list.count(),1)
                        popup.hide()
            finally:
                popup.close()
                store.close()
                ui_theme.set_theme(former)

    def test_direction_combo_shows_all_four_rows_at_the_bottom_of_the_screen(self):
        from native_ui_common import screen_for_widget
        host=QWidget();host.resize(330,180);host.show()
        combo=SettingsComboBox(host);combo.setGeometry(20,130,136,30)
        combo.addItems(['左侧','右侧','顶部','底部'])
        screen=screen_for_widget(host)
        host.move(screen.availableGeometry().left()+40,screen.availableGeometry().bottom()-163)
        combo.show()
        try:
            for selected in (0,1,3):
                combo.setCurrentIndex(selected)
                combo.showPopup()
                QTest.qWait(45)
                view=combo.view()
                self.assertTrue(view.isVisible())
                for row in range(4):
                    self.assertTrue(view.viewport().rect().contains(view.visualRect(combo.model().index(row,0))))
                combo.hidePopup()
        finally:host.close()

    def test_scroll_area_paints_its_content_once_without_an_edge_overlay(self):
        from PySide6.QtWidgets import QScrollArea

        class Content(QWidget):
            paints = 0

            def paintEvent(self, event):
                self.paints += 1
                painter = QPainter(self)
                painter.fillRect(event.rect(), Qt.white)
                for x in range(0, self.width(), 8):
                    painter.fillRect(x, 0, 3, self.height(), Qt.black)
                painter.end()

        app = QApplication.instance() or QApplication([])
        install_smooth_scrolling(app)
        area = QScrollArea()
        child = Content()
        child.resize(200, 600)
        area.setWidget(child)
        area.resize(220, 160)
        area.show()
        try:
            bar = area.verticalScrollBar()
            bar.setValue(bar.maximum() // 2)
            QTest.qWait(25)
            child.paints = 0
            origin = area.viewport().pos()
            image = area.grab().toImage()
            self.assertEqual(child.paints, 1)
            for y in (origin.y() + 2, origin.y() + area.viewport().height() - 3):
                self.assertEqual(image.pixelColor(origin.x() + 8, y), QColor(Qt.black))
                self.assertEqual(image.pixelColor(origin.x() + 12, y), QColor(Qt.white))
        finally:
            area.close()

    def test_outline_follows_scrolled_cards_and_clears_on_window_deactivation(self):
        from PySide6.QtCore import QEvent, QRectF
        from PySide6.QtWidgets import QScrollArea
        from border_reveal import install_border_reveal
        from native_ui_common import paint_rounded_surface

        class Card(QWidget):
            def paintEvent(self,event):
                painter=QPainter(self)
                paint_rounded_surface(painter,self.rect(),12,QColor('#F7F7F9'),QColor('#C2C2C6'))
                painter.end()

        app=QApplication.instance() or QApplication([])
        reveal=install_border_reveal(app)
        scroll=QScrollArea();scroll.resize(280,170)
        body=QWidget();body.resize(250,520);scroll.setWidget(body)
        first=Card(body);first.setGeometry(10,20,216,70)
        second=Card(body);second.setGeometry(10,280,216,70)
        scroll.setProperty('uiTheme','light')
        scroll.show()
        try:
            QTest.qWait(25)
            light=first.grab().toImage()
            point=first.mapToGlobal(QPoint(100,0))
            reveal.set_position(point,scroll.window())
            QTest.qWait(25)
            self.assertEqual(light,first.grab().toImage())
            self.assertIsNone(reveal.point)
            scroll.setProperty('uiTheme','dark')
            baseline=first.grab().toImage()
            second.grab()
            point=first.mapToGlobal(QPoint(100,0))
            reveal.set_position(point,scroll.window())
            QTest.qWait(25)
            highlighted=first.grab().toImage()
            self.assertNotEqual(baseline.pixelColor(100,0),highlighted.pixelColor(100,0))
            scroll.verticalScrollBar().setValue(260)
            QTest.qWait(25)
            self.assertNotIn(first,reveal._dirty_regions)
            self.assertIn(second,reveal._dirty_regions)
            above=second.grab().toImage()
            app.sendEvent(scroll,QEvent(QEvent.WindowDeactivate))
            QTest.qWait(25)
            after=second.grab().toImage()
            self.assertNotEqual(above.pixelColor(100,0),after.pixelColor(100,0))
            self.assertIsNone(reveal.point)
            self.assertFalse(reveal.pending.isActive())
        finally:
            reveal.set_position(None,None)
            scroll.close()


class OverviewMotionTests(unittest.TestCase):
    def setUp(self):
        from test_html_native_workspace import WorkspaceTests

        fixture=WorkspaceTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.fixture=fixture
        self.view=fixture.overview()
        self.view.resize(1040,610)
        QTest.qWait(35)
        fixture.manager.motion=True
        animation=patch('ui_transitions.motion_allowed',return_value=True)
        animation.start()
        self.addCleanup(animation.stop)
        spring=patch('native_ui_common.reduced_motion',return_value=False)
        spring.start()
        self.addCleanup(spring.stop)

    def test_old_scope_hover_does_not_cover_the_moving_selection(self):
        from PySide6.QtGui import QImage
        view=self.view
        animation=view.sidebar._selection_animation
        for before,after in (('all','pinned'),('pinned','uploading'),('uploading','all')):
            button=view.scope_buttons[before]
            view.set_scope(after)
            self.assertTrue(view.sidebar.selection_is_moving())
            with patch.object(button,'underMouse',return_value=True):
                image=QImage(button.size(),QImage.Format_ARGB32_Premultiplied)
                image.fill(Qt.transparent)
                painter=QPainter(image)
                button._paint_surface(painter)
                painter.end()
            self.assertEqual(image.pixelColor(button.rect().center()).alpha(),0)
            animation.setCurrentTime(animation.duration())

    def test_sidebar_reverses_and_keeps_icon_buttons_usable(self):
        from test_html_native_workspace import until

        view=self.view;motion=view._sidebar_collapse
        wide=view.sidebar.width()
        view.sidebar_toggle.click()
        until(lambda: view.sidebar.width()!=wide)
        self.assertLess(view.sidebar.width(),wide)
        self.assertGreater(view.sidebar.width(),motion.RAIL_WIDTH)
        view.sidebar_toggle.click()
        until(lambda:view.sidebar.width()==wide and not motion.width._timer.isActive())
        view.sidebar_toggle.click()
        until(lambda:view.sidebar.width()==motion.RAIL_WIDTH and not motion.width._timer.isActive())
        self.assertTrue(view.account_nav.isVisible())
        self.assertTrue(view.translator_nav.isVisible())
        view.update_transfer_status()
        self.assertTrue(all(badge.isHidden() for badge in view.nav_counts.values()))
        view.scope_buttons['pinned'].click()
        self.assertEqual(view.scope,'pinned')

    def test_transparent_selection_endpoints_do_not_darken_the_shared_circle(self):
        from PySide6.QtCore import QRectF
        from PySide6.QtGui import QColor
        from item_transitions import FileSelection
        rect=QRectF(1,1,14,14)
        clear,fill,edge=QColor(Qt.transparent),QColor('#F5F6F8'),QColor('#7C3AED')
        card=FileSelection(rect,clear,edge,clear)
        row=FileSelection(rect.translated(20,0),fill,clear,fill)
        for amount in (.1,.5,.9):
            pose=card.between(row,amount)
            self.assertEqual(pose.fill.name(),fill.name())
            self.assertEqual(pose.edge.name(),edge.name())
            self.assertEqual(pose.tick.name(),fill.name())
            self.assertAlmostEqual(pose.fill.alphaF(),amount,places=4)

    def test_expand_card_keeps_file_identity_during_rapid_mode_switch(self):
        from content_grid import IconItem
        from overview_ui import FileRow
        from test_html_native_workspace import flush, until

        view=self.view;motion=view.item_transitions
        ref=view.visible_refs()[0]
        view.select_item(ref)
        view.view_grid.click();flush()
        until(lambda:ref in motion.mode_to)
        self.assertIsInstance(view._item_widgets[ref],IconItem)
        self.assertIn(ref,motion.mode_from)
        QTest.qWait(100)
        frames=[pose for key,pose,*_ in motion._mode_frames() if key==ref]
        self.assertEqual(len(frames),1)
        intermediate=frames[0]
        before,after=motion.mode_from[ref],motion.mode_to[ref]
        self.assertLess(intermediate.bounds.width(),before.bounds.width())
        self.assertGreater(intermediate.bounds.width(),after.bounds.width())
        self.assertGreater(intermediate.thumbnail.width(),before.thumbnail.width())
        self.assertLess(intermediate.thumbnail.width(),after.thumbnail.width())
        self.assertEqual(intermediate.title.text,before.title.text)
        selection=intermediate.selection
        self.assertEqual(selection.rect.width(),selection.rect.height())
        self.assertNotEqual(selection.rect.center(),before.selection.rect.center())
        self.assertNotEqual(selection.rect.center(),after.selection.rect.center())
        self.assertGreater(selection.tick.alpha(),0)
        self.assertNotIn(before.selection.rect,tuple(deco[0] for deco in before.decorations))
        self.assertNotIn(after.selection.rect,tuple(deco[0] for deco in after.decorations))
        view.view_list.click();flush()
        self.assertIn(ref,motion.mode_from)
        self.assertLess(motion.mode_from[ref].bounds.width(),view.scroll.viewport().width()-30)
        until(lambda:not motion.mode_from and not motion.timer.isActive())
        self.assertIsInstance(view._item_widgets[ref],FileRow)
        self.assertIn(ref,view.selected)
        self.assertFalse(motion.mode_from)

    def test_grid_to_list_draws_the_format_before_the_animation_settles(self):
        from unittest.mock import Mock
        from PySide6.QtCore import QRectF
        from PySide6.QtGui import QFontMetricsF, QImage
        from test_html_native_workspace import until

        path = self.fixture.base / 'format-preview.png'
        photo = QImage(24, 24, QImage.Format_RGB32)
        photo.fill(Qt.blue)
        self.assertTrue(photo.save(str(path)))
        ref = str(path)
        self.fixture.shelf.add_paths('permanent', [ref])
        view = self.view
        motion = view.item_transitions
        view.select_item(ref)
        view.change_view_mode('icons')
        until(lambda: ref in view._item_widgets and not motion.shared_overlay.isVisible())
        until(lambda: 'PNG 图像' in view._item_widgets[ref]._detail_text)
        view.change_view_mode('list')
        until(lambda: ref in motion.mode_to)
        start = motion.entry_started
        for elapsed in (.15, .24, .32):
            with patch('item_transitions.time.perf_counter', return_value=start+elapsed):
                pose = next(pose for key,pose,*_ in motion._mode_frames() if key==ref)
            painter = Mock()
            pose.summary.paint(painter, pose.bounds.adjusted(8,0,-8,0))
            self.assertIn('PNG 图像', painter.drawText.call_args.args[1])

        destination = motion.mode_to[ref]
        summary = destination.summary
        painter = Mock()
        summary.paint(painter, destination.bounds.adjusted(8,0,-8,0))
        self.assertEqual(painter.drawText.call_args.args[1], summary.text)
        # When the width really cannot fit the description, preserve the format.
        clipped = QRectF(summary.rect)
        clipped.setWidth(QFontMetricsF(summary.font).horizontalAdvance('…PNG 图像 · ')+1)
        summary.paint(painter, clipped)
        self.assertIn('PNG 图像', painter.drawText.call_args.args[1])

    def test_mode_switch_at_bottom_paints_a_shared_transition_for_many_files(self):
        from test_html_native_workspace import until

        view=self.view
        paths=[]
        for i in range(150):
            path=self.fixture.base/f'motion-{i:03d}.txt'
            path.write_text('File preview',encoding='utf-8')
            paths.append(str(path))
        view.shelf.add_paths('permanent',paths)
        bar=view.scroll.verticalScrollBar()
        until(lambda:bar.maximum()>5000)
        bar.setValue(bar.maximum())
        until(lambda:not view._visible_queue)
        ref=view.visible_refs()[-1]
        self.assertIn(ref,view._item_widgets)
        view.select_item(ref)
        motion=view.item_transitions
        for button in (view.view_grid,view.view_list):
            with patch.object(motion,'draw_mode',wraps=motion.draw_mode) as painted:
                button.click()
                until(lambda:ref in motion.mode_from and ref in motion.mode_to)
                until(lambda:painted.call_count>=3)
                self.assertTrue(motion.shared_overlay.isVisible())
                until(lambda:not motion.timer.isActive())
            self.assertFalse(motion.shared_overlay.isVisible())
            self.assertIn(ref,view.selected)
            tile=view._item_widgets[ref]
            self.assertTrue(view.scroll.viewport().rect().intersects(
                tile.rect().translated(tile.mapTo(view.scroll.viewport(),QPoint()))))

    def test_file_click_keeps_hit_bounds_and_updates_the_preview_once(self):
        from test_html_native_workspace import until

        view=self.view
        ref=view.visible_refs()[0]
        for mode in ('list','icons'):
            view.change_view_mode(mode)
            until(lambda:not view.item_transitions.timer.isActive())
            row=view._item_widgets[ref]
            before=row.geometry()
            with patch.object(view,'restore_selected_preview',wraps=view.restore_selected_preview) as preview:
                QTest.mousePress(row,Qt.LeftButton,pos=row.rect().center())
                self.assertIn(ref,view.selected)
                self.assertIsNone(row.graphicsEffect())
                self.assertEqual(row.geometry(),before)
                preview.assert_called_once()
                QTest.mouseRelease(row,Qt.LeftButton,pos=row.rect().center())
            QTest.mouseClick(row,Qt.LeftButton,pos=row.rect().center())
            self.assertNotIn(ref,view.selected)
            self.assertEqual(row.geometry(),before)

    def test_light_pinned_card_glyph_contrasts_on_selected_card(self):
        from native_ui_common import colors
        from test_html_native_workspace import contrast_colors, until

        view=self.view;ref=view.visible_refs()[0]
        view.view_grid.click()
        until(lambda:ref in view._item_widgets and not view.item_transitions.mode_from)
        view.toggle_pin(ref)
        until(lambda:ref in view._item_widgets and view._item_widgets[ref].pin_button.glyph=='star-filled')
        control=view._item_widgets[ref].pin_button
        self.assertTrue(control.property('shelfPin'))
        palette=colors('light')
        self.assertGreaterEqual(contrast_colors(QColor(palette['shelf_pin']),QColor(palette['file_card_selected'])),4.5)
        from native_ui_common import icon
        from reference_widgets import _shelf_pin_glyph
        star=icon(*_shelf_pin_glyph(palette)).pixmap(16,16).toImage()
        self.assertEqual(star.pixelColor(8,8),QColor('#FFAE33'))

    def test_overview_count_is_fixed_to_the_category_rows_right_edge(self):
        from test_html_native_workspace import flush

        view=self.view;count=view.count_label
        flush()
        self.assertFalse(view.header.isAncestorOf(count))
        self.assertIs(count.parentWidget(),view.type_bar.parentWidget())
        self.assertTrue(count.isVisible())
        self.assertEqual(count.text(),f'{len(view.shelf.display_refs())} 项')
        self.assertEqual(count.mapTo(view.middle,count.rect().topRight()).x(),
                         view.select_all_button.mapTo(view.middle,view.select_all_button.rect().topRight()).x())
        view.set_type('video');flush()
        self.assertEqual(count.text(),f'{len(view.shelf.display_refs())} 项')

    def test_sort_animates_only_a_real_reorder_with_spring_overshoot(self):
        from time import perf_counter
        from test_html_native_workspace import until

        view=self.view;motion=view.item_transitions
        refs=view.visible_refs()
        ranks={ref:rank for rank,ref in enumerate(refs)}
        with patch.object(view,'_sort_size',side_effect=ranks.__getitem__):
            view.cycle_sort('size')
            self.assertEqual(view.visible_refs(),refs)
            self.assertFalse(motion.mode_from)
            view.cycle_sort('size')
            until(lambda:motion.mode_to and motion.mode=='sort')
            moved=next(key for key in motion.mode_to if motion.mode_from[key].bounds!=motion.mode_to[key].bounds)
            original=motion.entry_started
            try:
                target=motion.mode_to[moved].bounds.y()
                start=motion.mode_from[moved].bounds.y()
                motion.entry_started=perf_counter()-.28
                pose=next(pose for key,pose,*_ in motion._mode_frames() if key==moved)
                self.assertGreater((pose.bounds.y()-target)*(target-start),0)
            finally:motion.entry_started=original

    def test_sidebar_resizes_grid_before_the_sidebar_spring_finishes(self):
        from test_html_native_workspace import until

        view=self.view;view.view_grid.click()
        ref=view.visible_refs()[0]
        until(lambda:ref in view._item_widgets and not view.item_transitions.mode_from)
        width=view._item_widgets[ref].width()
        view.sidebar_toggle.click()
        until(lambda:view._item_widgets[ref].width()!=width)
        self.assertTrue(view._sidebar_collapse.width._timer.isActive())
        until(lambda:not view._sidebar_collapse.width._timer.isActive())
        self.assertEqual(view._item_widgets[ref].width(),view._grid_card_width())

    def test_single_tab_pill_stretches_and_retargets(self):
        from PySide6.QtCore import QRectF
        from test_html_native_workspace import flush, until

        view=self.view;bar=view.type_body
        first=QRectF(view.type_buttons['all'].geometry())
        view.type_buttons['audio'].click()
        until(lambda: bar._selection_rect!=first)
        mid=QRectF(bar._selection_rect)
        self.assertGreater(mid.width(),first.width())
        self.assertGreater(mid.right()-first.right(),mid.left()-first.left())
        view.type_buttons['all'].click()
        self.assertEqual(bar._selection_rect,mid)
        until(lambda:bar._selection_rect==first and not bar._right_edge._timer.isActive())
        flush()
        self.assertEqual(view.type_filter,'all')
