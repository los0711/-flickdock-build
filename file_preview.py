"""Selected-file preview and its six existing file actions."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QPointF, QThreadPool, QTimer
from PySide6.QtCore import QUrl
from PySide6.QtCore import Qt
from PySide6.QtGui import QFontMetricsF, QImage, QPainter, QPalette
from PySide6.QtWidgets import QApplication
from PySide6.QtWidgets import QFrame
from PySide6.QtWidgets import QLabel
from PySide6.QtWidgets import QSizePolicy
from content_stack import stack_pixmap
from flickdock_motion import ContentTile
from image_preview import ImagePreview
from media_preview import MediaPreview
from pathlib import Path
from shelf_file_tools import kind
from shelf_file_tools import text_snippet
from shelf_file_tools import TEXT_SUFFIXES
from shortcut_preview import SUFFIXES as SHORTCUT_SUFFIXES
from transfer_visuals import CLOUD_STATUS_LABELS
from transfer_visuals import cloud_status_for_ref
from transfer_visuals import file_presence_label
from transfer_visuals import transfer_fraction
from transfer_visuals import transfer_phase_label
import os
import sys


def _reveal_reference(ref,cancel):
    if cancel.is_set():return None
    if sys.platform in ('win32','darwin'):
        from transfer_workbench import reveal_file
        # Availability is already represented by the shelf's metadata cache.
        # Never synchronously stat a UNC/offline volume just to open Explorer.
        reveal_file(ref,check_exists=False);return (ref,None)
    return (ref,str(Path(ref).parent))


def _note_preview_event(name):
    """Record the action without file names, contents, or other user data."""
    app=QApplication.instance()
    diagnostics=getattr(app,'_crash_diagnostics',None) if app is not None else None
    if diagnostics is not None:diagnostics.note(name)


class ElidedLabel(QLabel):
    def __init__(self, parent=None, *, defer_elision=False):
        super().__init__(parent)
        self.full_text = ""
        self._defer_elision = defer_elision
        self._elision_dirty = False
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(False)
        self.setFixedHeight(23)
        self.setMinimumWidth(1)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

    def setText(self, text):
        self.full_text = str(text).replace("\n", " ").replace("\r", "")
        self.setAccessibleName(self.full_text)
        self._invalidate_elision()

    def _invalidate_elision(self):
        if self._defer_elision:
            self._elision_dirty = True
            self.update()
        else:
            self._elide()

    def _sync_elision(self):
        if self._elision_dirty:
            self._elision_dirty = False
            self._elide()

    def text(self):
        self._sync_elision()
        return super().text()

    def _elide(self):
        QLabel.setText(self, self.fontMetrics().elidedText(self.full_text, Qt.TextElideMode.ElideRight, max(1, self.width())))

    def resizeEvent(self, event):
        if event.size().width() != event.oldSize().width():
            self._invalidate_elision()
        super().resizeEvent(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange, QEvent.StyleChange):
            self._invalidate_elision()

    def _prepare_text_paint(self):
        if self._elision_dirty:
            from reference_widgets import outside_content_view
            if outside_content_view(self):
                return False
            self._sync_elision()
        return True

    def paintEvent(self, event):
        if self._prepare_text_paint():
            super().paintEvent(event)


class MetadataLabel(ElidedLabel):
    """Draw the description in the UI face and its timestamp in the mono face."""
    def __init__(self,parent=None,*,defer_elision=False):
        self._description='';self._timestamp='';self._draw_description='';self._draw_timestamp=''
        self._font_key=None;self._mono_font=None;self._normal_metrics=None;self._mono_metrics=None
        super().__init__(parent,defer_elision=defer_elision)

    def _metrics(self):
        from native_ui_common import technical_font
        font=self.font();key=font.key()
        if key!=self._font_key:
            self._font_key=key;self._mono_font=technical_font(font)
            self._normal_metrics=QFontMetricsF(font);self._mono_metrics=QFontMetricsF(self._mono_font)
        return self._normal_metrics,self._mono_metrics

    def set_parts(self,description,timestamp):
        self._description=str(description).replace('\n',' ').replace('\r','')
        self._timestamp=str(timestamp).replace('\n',' ').replace('\r','')
        self.full_text=self._description+(' · '+self._timestamp if self._timestamp else '')
        self.setAccessibleName(self.full_text);self._invalidate_elision()

    def setText(self,text):
        self.set_parts(text,'')

    def _elide(self):
        width=max(1,self.width());normal,mono=self._metrics()
        prefix=self._description+(' · ' if self._timestamp else '')
        if normal.horizontalAdvance(prefix)>=width:
            self._draw_description=normal.elidedText(self._description,Qt.ElideRight,width)
            self._draw_timestamp=''
        else:
            self._draw_description=prefix
            self._draw_timestamp=mono.elidedText(self._timestamp,Qt.ElideRight,max(0,round(width-normal.horizontalAdvance(prefix))))
        QLabel.setText(self,self._draw_description+self._draw_timestamp)
        self.update()

    def paintEvent(self,event):
        if not self._timestamp:
            super().paintEvent(event);return
        if not self._prepare_text_paint():return
        painter=QPainter(self);painter.setPen(self.palette().color(QPalette.WindowText))
        normal,mono=self._metrics()
        height=max(normal.height(),mono.height());baseline=(self.height()-height)/2+max(normal.ascent(),mono.ascent())
        painter.setFont(self.font());painter.drawText(QPointF(0,baseline),self._draw_description)
        painter.setFont(self._mono_font);painter.drawText(QPointF(normal.horizontalAdvance(self._draw_description),baseline),self._draw_timestamp)
        painter.end()


from native_ui_common import RoundedSurfaceFrame as _PreviewSurfaceBase, RADIUS_PANEL_PX as _PREVIEW_PANEL_RADIUS


class PreviewPane(_PreviewSurfaceBase):
    def surface_style(self):
        from reference_widgets import palette
        c=palette();return c['card'],c['border'],_PREVIEW_PANEL_RADIUS

    def __init__(self,parent=None):
        super().__init__(parent)
        self.shelf=parent.shelf;self.popup=parent;self.current_path=None
        self._cloud_action_ref=None;self._cloud_action_mode=None
        self._cloud_batch_checks=set()
        from text_preview import TextPreviewLoader
        self._text_loader=TextPreviewLoader(self);self._text_loader.ready.connect(self._text_ready)
        self._text_truncated=False
        from reference_widgets import build_preview
        build_preview(self,ElidedLabel,ImagePreview,MediaPreview,ContentTile)
        self._copy_feedback=QTimer(self);self._copy_feedback.setSingleShot(True)
        self._copy_feedback.timeout.connect(lambda:self.copy_button.set_glyph('copy'))
        self._path_copy_feedback=QTimer(self);self._path_copy_feedback.setSingleShot(True)
        self._path_copy_feedback.timeout.connect(lambda:self.copy_path_button.setText('复制路径'))
        self.copy_button.setEnabled(False)
        self._reveal_pool=None;self._reveal_job=None
        self._path_hit_parts=(self.path_card,*self.path_card.findChildren(QLabel))
        for part in self._path_hit_parts:part.installEventFilter(self);part.setCursor(Qt.PointingHandCursor)
        self.path_card.setToolTip('双击在文件夹中显示')
        app=QApplication.instance()
        if app:app.aboutToQuit.connect(self._close_reveal)
        self.update_action_states()
        self._set_empty_state(True)

    def _set_empty_state(self,empty):
        """Show only a calm prompt until an item is selected."""
        for part in (self.preview_head,self.status_card,self.size_card,self.path_card,self.action_footer):
            part.setVisible(not empty)
        self.stack.set_surface_enabled(not empty)
        self.empty_icon.update()

    def _playing_changed(self, playing):
        self.shelf.preview_playing=bool(playing)
        self.shelf.touch()

    def refresh_cloud_status(self):
        visible = bool(self.current_path) and not getattr(self, '_group_refs', ())
        self.cloud_badge.hide();self.cloud_action.setVisible(visible)
        if visible:
            lookup=getattr(getattr(self,'popup',None),'cloud_status',None)
            status=lookup(self.current_path) if callable(lookup) else cloud_status_for_ref(self.shelf,self.current_path)
            from reference_widgets import css,colors
            self.status_value.setText(file_presence_label(status))
            token='green' if status=='synced' else 'blue'
            css(self.status_value,*[f"color:{colors(theme)[token]};background:transparent;border:0;font:400 10px 'FlickDock UI';" for theme in ('dark','light')])
            sync=getattr(self.shelf.manager,'sync',None)
            self.cloud_badge.set_status(status)
            synced=status=='synced'
            self._cloud_action_ref=self.current_path
            self._cloud_action_mode='remove' if synced else 'upload'
            self.cloud_action.set_glyph('cloud-remove' if synced else 'cloud-upload')
            self.cloud_action.set_glyph_tint(colors(self.shelf.manager.settings.theme)['red'] if synced else '#0A84FF')
            action='删除云端副本' if synced else '上传云端'
            self.cloud_action.setAccessibleName(action);self.cloud_action.setToolTip(action)
            busy_lookup=getattr(sync,'cloud_copy_busy_for_ref',None)
            busy=bool(callable(busy_lookup) and busy_lookup(self.current_path))
            enabled=bool(sync and sync.service.signed_in and not busy and status not in ('uploading','pending') and not self.shelf.content.is_pending(self.current_path))
            # Disabling the focused control otherwise transfers keyboard focus
            # to the adjacent copy button and leaves a misleading focus frame.
            if not enabled and self.cloud_action.isEnabled() and self.cloud_action.hasFocus():
                self.cloud_action.clearFocus()
            self.cloud_action.setEnabled(enabled)
            from shelf_content import shelf_time_info
            label,stamp=shelf_time_info(self.shelf.content,self.current_path)
            self.upload_time.setText(label+'：'+stamp)
        else:
            self._cloud_action_ref=None;self._cloud_action_mode=None
            self.status_value.clear();self.upload_time.clear()
        update=getattr(self,'update_action_states',None)
        if getattr(self,'_group_refs',()) and callable(update):update()

    def toggle_cloud_copy(self):
        ref=self.current_path;sync=getattr(self.shelf.manager,'sync',None)
        if not sync or ref not in self.shelf.files['permanent'] or self.shelf.content.is_pending(ref):return
        # Execute the operation actually represented by the pressed icon.
        # A newer journal state can never reinterpret a remove click as upload.
        if self._cloud_action_ref!=ref:return
        if self._cloud_action_mode=='remove':sync.delete_cloud_copy(ref)
        elif self._cloud_action_mode=='upload' and sync.sync_status_for_ref(ref)!='synced':
            manager=self.shelf.manager
            revision=getattr(sync,'cloud_copy_revision',None)
            intent=revision(ref) if callable(revision) else None
            def checked():
                from shiboken6 import isValid
                if not isValid(self) or getattr(manager,'sync',None) is not sync:return
                if callable(revision) and revision(ref)!=intent:return
                busy=getattr(sync,'cloud_copy_busy_for_ref',lambda _:False)
                if ref in self.shelf.files['permanent'] and not self.shelf.content.is_pending(ref) and not busy(ref):
                    sync.retry_upload(ref)
            manager.check_cloud_capacity_for_upload(ref,checked)
        refresh=getattr(self.popup,'_upload_metadata_changed',None)
        if callable(refresh):refresh(ref)
        else:self.refresh_cloud_status()

    def update_action_states(self):
        for control in (self.remove_button,self.group_remove):
            if control._hold_started is not None and control.identity()!=control._hold_identity:
                control.cancel_hold()
        ref=self.current_path
        # Every permanent ref is displayed. Pending placeholders alone need
        # identity reconciliation with their newly arrived local counterpart.
        present=bool(ref and (ref in self.shelf.files['permanent'] or
                    (ref in self.shelf.content.pending and ref in self.shelf.display_refs())))
        ready=present and not self.shelf.content.is_pending(ref)
        self.open_button.setEnabled(ready)
        self.rename_button.setEnabled(ready and not self.shelf.content.is_text(ref))
        self.copy_path_button.setEnabled(ready);self.send_control.setEnabled(ready);self.send_button.setEnabled(ready);self.send_menu_button.setEnabled(ready)
        self.zip_button.setEnabled(ready and self.shelf.archive_job is None and not self.shelf._archive_choosing)
        self.remove_button.setEnabled(present)
        refs=self.popup.chosen_refs()
        group_ready=bool(refs) and all(not self.shelf.content.is_pending(item) for item in refs)
        self.group_copy.setEnabled(group_ready)
        self.group_zip.setEnabled(group_ready and self.shelf.archive_job is None and not self.shelf._archive_choosing)
        self.group_send_control.setEnabled(group_ready);self.group_send.setEnabled(group_ready);self.group_send_menu.setEnabled(group_ready)
        self.group_remove.setEnabled(bool(refs))
        actions=set()
        for _,action in self._eligible_cloud_actions(refs):
            actions.add(action)
            if len(actions)==2:break
        self.group_cloud_upload.setEnabled('upload' in actions)
        self.group_cloud_remove.setEnabled('remove' in actions)

    def _eligible_cloud_actions(self,refs):
        sync=getattr(self.shelf.manager,'sync',None)
        if not refs or not sync or not getattr(getattr(sync,'service',None),'signed_in',False):return
        upload_enabled=getattr(sync,'upload_enabled',True)
        lookup=getattr(sync,'sync_status_for_ref',None)
        if not callable(lookup):return
        busy=getattr(sync,'cloud_copy_busy_for_ref',lambda _:False)
        permanent=self.shelf.files['permanent']
        if len(refs)>1:permanent=set(permanent)
        for ref in dict.fromkeys(refs):
            if ref not in permanent or self.shelf.content.is_pending(ref) or busy(ref):continue
            status=lookup(ref)
            if status=='synced':yield ref,'remove'
            elif upload_enabled and ref not in self._cloud_batch_checks and not self.shelf.content.transfers.get(ref):
                yield ref,'upload'

    def _cloud_candidates(self,action,refs):
        return [ref for ref,eligible in self._eligible_cloud_actions(refs) if eligible==action]

    def upload_selected_to_cloud(self):
        manager=self.shelf.manager;sync=getattr(manager,'sync',None)
        refs=self._cloud_candidates('upload',self.popup.chosen_refs())
        self._cloud_batch_checks.update(refs);self.update_action_states()
        from shiboken6 import isValid
        for ref in refs:
            revision=getattr(sync,'cloud_copy_revision',None)
            intent=revision(ref) if callable(revision) else None
            def checked(insufficient,ref=ref,revision=revision,intent=intent):
                if not isValid(self):return
                self._cloud_batch_checks.discard(ref)
                current=not callable(revision) or revision(ref)==intent
                if getattr(manager,'sync',None) is sync and insufficient is not None and current:
                    if insufficient:manager.show_cloud_capacity_notice([ref])
                    elif ref in self._cloud_candidates('upload',[ref]):sync.retry_upload(ref)
                self.update_action_states()
            manager.check_cloud_capacity([ref],checked,include_existing=True)

    def remove_selected_from_cloud(self):
        sync=getattr(self.shelf.manager,'sync',None)
        for ref in self._cloud_candidates('remove',self.popup.chosen_refs()):sync.delete_cloud_copy(ref)
        self.update_action_states()

    def _current_file_path(self):
        return self.file_path_for(self.current_path)

    def file_path_for(self,ref):
        if ref not in self.shelf.files['permanent'] or self.shelf.content.is_pending(ref):return None
        try:
            path=(self.shelf.content.materialize_pasted_text(ref,self.shelf.manager.settings.capture_dir)
                  if self.shelf.content.is_text(ref) else ref)
            if not Path(path).exists():raise FileNotFoundError('找不到文件：'+str(path))
        except OSError as error:
            self.info.setText('无法使用此文件：'+str(error));return None
        if self.shelf.content.is_text(ref):self.shelf.manager.save()
        return str(Path(path).absolute())

    def copy_path(self):
        path=self._current_file_path()
        if path is None:return
        QApplication.clipboard().setText(path)
        self.copy_path_button.setText('已复制');self._path_copy_feedback.start(850);self.shelf.touch()

    def eventFilter(self,watched,event):
        if (watched in getattr(self,'_path_hit_parts',()) and event.type()==QEvent.MouseButtonDblClick
                and event.button()==Qt.LeftButton):
            self.reveal_source();event.accept();return True
        return super().eventFilter(watched,event)

    def reveal_source(self):
        ref=self.current_path
        if self._reveal_job is not None or not ref or self.shelf.content.is_pending(ref):return
        if self.shelf.content.is_text(ref):return
        from sync_files import DiskWork
        if self._reveal_pool is None:self._reveal_pool=QThreadPool(self);self._reveal_pool.setMaxThreadCount(1)
        self._reveal_ref=ref
        self._reveal_job=DiskWork(lambda cancel:_reveal_reference(ref,cancel))
        self._reveal_job.signals.done.connect(self._revealed,Qt.QueuedConnection);self._reveal_pool.start(self._reveal_job);self.shelf.touch()

    def _revealed(self,value,error):
        self._reveal_job=None
        if self.current_path!=self._reveal_ref or not self.isVisible():return
        if error:self.info.setText('无法在文件夹中显示，请检查文件是否已移动。');return
        if value and value[1]:
            from PySide6.QtGui import QDesktopServices
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(value[1])):self.info.setText('无法打开文件所在的文件夹。')

    def _close_reveal(self):
        if self._reveal_job:self._reveal_job.cancel.set()
        if self._reveal_pool:self._reveal_pool.clear();self._reveal_pool.waitForDone(1500)

    def zip_current(self):
        if self.current_path in self.shelf.files['permanent']:
            self.shelf.compress_refs([self.current_path])

    def send_current(self):
        self._send_other([self.current_path])

    def open_send_menu(self,refs,button):
        """Choose a same-account target or open the existing transfer workbench."""
        from PySide6.QtCore import QPoint
        from shelf_ui_common import AnimatedMenu,style_menu
        refs=tuple(ref for ref in refs if ref)
        if not refs:return
        existing=getattr(self,'_send_menu',None)
        if existing is not None and existing.isVisible():
            existing.close();self._send_menu_just_closed_on_button=None;return
        if getattr(self,'_send_menu_just_closed_on_button',None) is button:
            self._send_menu_just_closed_on_button=None;return
        if existing is not None:existing.deleteLater();self._send_menu=None
        menu=AnimatedMenu(self)
        menu.setProperty('flickdockInlineDropdown',True)
        menu.setProperty('flickdockOwnedShelfMenu',True)
        style_menu(menu)
        menu.setWindowFlag(Qt.WindowStaysOnTopHint,True)
        self._send_menu=menu
        from native_ui_common import PopupChevronMotion
        if not hasattr(button,'_popup_chevron'):button._popup_chevron=PopupChevronMotion(button)
        button._popup_chevron.attach(menu)
        manager=self.shelf.manager;account=getattr(manager,'account',None);wan=getattr(manager,'wan',None)
        signed=bool(account and getattr(account,'signed_in',False))
        bound=(signed and wan and getattr(wan,'_bound_identity',None)==
               (getattr(account,'device_id',None),getattr(getattr(account,'api',None),'token',None)))
        peers=[peer for peer in wan.peers() if peer.get('account_device') is True
               and peer.get('account_device_id')!=getattr(account,'device_id',None)] if bound else []
        if not signed:message='登录后可选择同账号设备'
        elif not bound:message='正在连接同账号设备…'
        elif not peers:message='暂无同账号设备'
        else:message='同账号设备'
        heading=menu.addAction(message);heading.setEnabled(False)
        from PySide6.QtWidgets import QPushButton,QWidgetAction
        from reference_widgets import css,colors,MenuChoiceButton
        device_buttons={}
        for peer in peers:
            identifier=peer.get('id')
            if not identifier:continue
            nearby=getattr(wan,'nearby_peer',lambda _:None)(identifier)
            available=bool(nearby) or peer.get('online') is not False
            label=str(peer.get('name') or '未命名设备')+(' · 离线' if not available else '')
            action=QWidgetAction(menu);action.setText(label)
            control=MenuChoiceButton(label,menu);control.setMinimumWidth(190);control.setFixedHeight(32)
            control.setCursor(Qt.PointingHandCursor if available else Qt.ArrowCursor)
            control.setAccessibleName(label);control.setAccessibleDescription('在线' if available else '离线')
            css(control,*[f"QPushButton{{background:transparent;color:{colors(t)['green'] if available else ('#737373' if t=='dark' else '#A3A3A3')};border:0;padding:6px 12px;text-align:left;font:400 12px 'FlickDock UI';}} QPushButton:disabled{{color:{'#737373' if t=='dark' else '#A3A3A3'};}}" for t in ('dark','light')])
            action.setDefaultWidget(control);action.setEnabled(available);menu.addAction(action);device_buttons[action]=control
            action.triggered.connect(lambda _checked=False,target=identifier:self._send_to_device(refs,target))
            control.clicked.connect(lambda _checked=False,item=action:(item.trigger(),menu.close()))
        def highlight(item):
            for action,control in device_buttons.items():
                active=action is item
                if bool(control.property('menuSelected'))!=active:
                    control.setProperty('menuSelected',active);control.style().unpolish(control);control.style().polish(control);control.update()
        menu.hovered.connect(highlight)
        menu.addSeparator()
        fallback=menu.addAction('其他设备…')
        fallback.triggered.connect(lambda:self._send_other(refs))
        def closed():
            from PySide6.QtGui import QCursor
            if button.rect().contains(button.mapFromGlobal(QCursor.pos())):
                self._send_menu_just_closed_on_button=button
                QTimer.singleShot(250,self,lambda:setattr(self,'_send_menu_just_closed_on_button',None))
            self.shelf._menu_open=False
            if getattr(self,'_send_menu',None) is menu:self._send_menu=None
            menu.deleteLater();self.shelf.touch()
        menu.aboutToHide.connect(closed)
        self.shelf._menu_open=True
        menu.adjustSize();menu.popup(button.mapToGlobal(QPoint(button.width()-menu.sizeHint().width(),-menu.sizeHint().height()-4)))
        if menu.isVisible():
            from platform_native import raise_owned_popup
            raise_owned_popup(menu,self.shelf)

    def _paths_for_send(self,refs):
        paths=[]
        for ref in refs:
            path=self.file_path_for(ref)
            if path is None:
                if self.group_view.isVisible():self.group_title.setText('部分所选文件暂不可用')
                return []
            paths.append(path)
        return paths

    def _send_to_device(self,refs,identifier):
        paths=self._paths_for_send(refs)
        if paths:self.shelf.manager.send_to_account_device(identifier,paths)

    def _send_other(self,refs):
        paths=self._paths_for_send(refs)
        if paths:self.shelf.manager.queue_transfer_paths('lan',paths)

    def remove_current(self):
        if self.current_path in self.shelf.display_refs():
            self.shelf.remove_path('permanent',self.current_path)

    def _poster_ready(self, path, image):
        _note_preview_event('preview.media.poster_ready')
        self.shelf.surface_effect.invalidate_source()
        if not image.isNull():
            # This is a thumbnail cache, separate from the visible full-quality
            # video surface. Bound both dimensions and total native image bytes.
            poster=image.scaled(512,512,Qt.KeepAspectRatio,Qt.SmoothTransformation) if max(image.width(),image.height())>512 else QImage(image)
            self.shelf.preview_cache.pop(path,None);self.shelf.preview_cache[path]=poster
            from reference_widgets import invalidate_thumbnail
            invalidate_thumbnail(self.shelf,path)
            while (len(self.shelf.preview_cache)>100 or
                   sum(value.sizeInBytes() for value in self.shelf.preview_cache.values())>16*1024*1024):
                self.shelf.preview_cache.pop(next(iter(self.shelf.preview_cache)))
            if self.popup.isVisible(): self.popup.update_item_icon(path)
            self.shelf.zones['permanent'].refresh()

    def _show_image(self,path):
        if not self.image.set_source(path):return False
        self.stack.setCurrentWidget(self.image)
        return True

    def _image_source_ready(self,path,success):
        self.shelf.surface_effect.invalidate_source()
        ref=self.current_path
        if not ref or getattr(self,'_group_refs',()):return
        expected=self.shelf.content.metadata.get(ref,{}).get('preview_image') or ref
        if os.path.normcase(os.path.abspath(expected))!=os.path.normcase(os.path.abspath(path)):return
        if success:self.stack.setCurrentWidget(self.image)
        elif self.shelf.content.text(ref) is not None:
            self.text.setPlainText(self.shelf.content.text(ref));self.stack.setCurrentWidget(self.text)
        else:
            self.icon.set_content('file',pixmap=self.shelf.item_pixmap(ref,128,dpr=self.devicePixelRatioF()))
            self.stack.setCurrentWidget(self.icon)

    def clear_preview(self):
        self._text_loader.cancel();self._text_truncated=False
        if self.current_path is None and self.stack.currentWidget() is self.empty_preview:
            self._set_empty_state(True);return
        if self.current_path is not None and self.stack.currentWidget() is self.media:
            _note_preview_event('preview.media.close')
        self.shelf.surface_effect.invalidate_source()
        self.current_path=None;self._group_refs=();self._pending_preview=False
        self.media.release_source();self.image.clear_source();self.text.clear()
        self.icon.set_content('empty');self.group_art.clear();self.group_view.hide()
        self._copy_feedback.stop();self._path_copy_feedback.stop()
        self.copy_button.set_glyph('copy');self.copy_button.setEnabled(False)
        self.copy_path_button.setText('复制路径')
        for item in (self.name,self.info,self.upload_time,self.path_label,self.status_value,self.transfer_meta):item.setText('')
        self.transfer_row.hide();self.transfer_overlay.hide()
        self.stack.setCurrentWidget(self.empty_preview)
        self._set_empty_state(True)
        self.update_action_states()

    def show_path(self, ref, force=False):
        if self.current_path==ref and not force and not getattr(self,'_group_refs',()): return
        self._text_loader.cancel();self._text_truncated=False
        self._set_empty_state(False)
        self.shelf.surface_effect.invalidate_source()
        self._group_refs=()
        self.group_view.hide()
        from reference_widgets import InsetDivider
        for w in (self.preview_head,self.content_scroll,self.action_footer,*self.findChildren(InsetDivider)):
            w.show()
        self.media.stop()
        self.current_path=ref
        metadata=self.shelf.content.metadata.get(ref,{})
        self.popup._preview_metadata={key:metadata.get(key) for key in ('preview_image','text_file')}
        self.popup._preview_metadata['text']=self.shelf.content.texts.get(ref)
        self._path_copy_feedback.stop();self.copy_path_button.setText('复制路径')
        self.path_label.setText('原生文字' if self.shelf.content.is_text(ref) else ref)
        self.update_action_states()
        self.refresh_cloud_status()
        self.copy_button.set_glyph("copy")
        self.name.setText(self.shelf.content.title(ref))
        self.update_transfer_status()
        if self.shelf.content.is_pending(ref):
            self.icon.set_content('file',pixmap=self.shelf.item_pixmap(ref,128,dpr=self.devicePixelRatioF()))
            self.stack.setCurrentWidget(self.icon);self.copy_button.setEnabled(False)
            self._pending_preview=False
            return
        self.copy_button.setEnabled(True)
        # Prepare the same preview surface used at rest, while leaving native
        # decoder setup until the compositor has landed.
        category=self.shelf.content.category(ref)
        self._pending_preview=(self.shelf.content_transition_active() and
            category not in ('images','text','links'))
        if self._pending_preview:
            if category in ('video','audio') and MediaPreview.can_preview(ref):
                self.media.set_source(ref,poster=self.shelf.preview_cache.get(ref),defer=True)
                self.stack.setCurrentWidget(self.media)
            else:
                self.icon.set_content('file',pixmap=self.shelf.item_pixmap(ref,128,dpr=self.devicePixelRatioF()))
                self.stack.setCurrentWidget(self.icon)
            self.info.setText('')
            return
        raw=self.shelf.content.text(ref)
        meta=self.shelf.content.metadata.get(ref,{})
        if raw is not None:
            cover=meta.get('preview_image')
            if cover and self._show_image(cover):
                self.info.setText("网页 · "+QUrl(raw).host())
            else:
                self.text.setPlainText(raw)
                self.stack.setCurrentWidget(self.text)
                self.info.setText("正在解析…" if meta.get('loading') else "网页链接" if self.shelf.content.category(ref)=='links' else f"文字 · {len(raw)} 字符")
            self.copy_button.setToolTip("复制链接" if self.shelf.content.category(ref)=='links' else "复制文字")
            return
        source=Path(ref)
        suffix=source.suffix.lower()
        if suffix in SHORTCUT_SUFFIXES:
            cover=meta.get('preview_image')
            if not (cover and self._show_image(cover)):self._show_text_loading()
            self._text_loader.request(ref)
        elif category=='images' and self._show_image(ref):
            self.info.setText("矢量图像" if suffix in ('.svg','.svgz') else kind(ref)+" 图像")
        elif category in ('video','audio') and MediaPreview.can_preview(ref):
            _note_preview_event('preview.video.select' if category=='video' else 'preview.audio.select')
            self.media.set_source(ref,poster=self.shelf.preview_cache.get(ref))
            self.stack.setCurrentWidget(self.media)
            self.info.setText("视频" if category=='video' else "音频")
        elif suffix in TEXT_SUFFIXES:
            self._show_text_loading()
            self._text_loader.request(ref)
        else:
            self.icon.set_content("file",pixmap=self.shelf.item_pixmap(ref,128,dpr=self.devicePixelRatioF()))
            self.stack.setCurrentWidget(self.icon)
        from reference_widgets import item_detail
        self.info.setText(item_detail(self.shelf,ref))
        self.copy_button.setToolTip("复制文字内容" if self.stack.currentWidget() is self.text else "复制文件")

    def _show_text_loading(self):
        placeholder='正在读取文本预览…'
        if self.text.document().characterCount()!=len(placeholder)+1 or self.text.toPlainText()!=placeholder:
            self.text.setPlainText(placeholder)
        self.stack.setCurrentWidget(self.text)
        self.copy_button.setEnabled(False)

    def _text_ready(self,ref,value):
        if ref!=self.current_path or value is None:return
        url=value.get('shortcut_url')
        if url and QApplication.instance().platformName() not in ('offscreen','minimal'):
            self.shelf.queue_link_previews([ref],known_urls={ref:url})
        self.copy_button.setEnabled(True)
        if value.get('error'):
            self.text.setPlainText('暂时无法读取文本预览，请打开原文件。');return
        self._text_truncated=value['truncated'];self.text.setPlainText(value['text'])
        if self._text_truncated:
            self.info.setText('仅预览前 64 KB · '+getattr(self.info,'full_text',self.info.text()))
            self.copy_button.setToolTip('复制完整原文件')

    def update_transfer_status(self):
        if getattr(self,'_group_refs',()):
            self.transfer_row.hide();self.transfer_overlay.hide();return
        state=self.shelf.content.transfers.get(self.current_path)
        self.transfer_row.setVisible(bool(state))
        if not state:
            self.transfer_overlay.hide();self.transfer_meta.clear();return
        copying=state.get('phase')=='copying'
        receiving=self.shelf._receiving_transfer(state)
        self.transfer_overlay.setGeometry(self.stack.rect());self.transfer_overlay.setVisible(copying or receiving)
        if copying or receiving:self.transfer_overlay.raise_();self.transfer_overlay.update()
        total,received=state.get('total',0),state.get('received',0)
        waiting_remote=state.get('remote') and state.get('phase') in ('remote','preparing')
        self.transfer_progress.setVisible(not waiting_remote)
        self.transfer_progress.setRange(0,1000 if total else 0)
        if total:self.transfer_progress.setValue(round(1000*min(1,received/total)))
        fraction=transfer_fraction(state)
        progress=f'{round(fraction*100)}% · ' if fraction is not None else ''
        self.transfer_meta.setText(progress+self.shelf.transfer_rates.remaining_text(self.current_path,state))
        self.cancel_transfer.setText('取消复制' if copying else '取消下载' if receiving else '取消上传')
        self.cancel_transfer.setEnabled(True)
        if self.shelf.content.is_pending(self.current_path):
            self.info.setText(transfer_phase_label(state) if state.get('phase') in ('verifying','retrying','validating')
                              else '另一台设备正在上传' if state.get('remote') and state.get('phase')!='downloading'
                              else '正在下载原文件' if state.get('phase')=='downloading'
                              else transfer_phase_label(state))

    def show_group(self,refs):
        refs=tuple(refs)
        if getattr(self,'_group_refs',())==refs: return
        self._set_empty_state(False)
        self.shelf.surface_effect.invalidate_source()
        self.media.stop();self._pending_preview=False;self._group_refs=refs;self.current_path=refs[-1]
        self.refresh_cloud_status()
        self.copy_button.setEnabled(True);self.transfer_row.hide();self.transfer_overlay.hide()
        self.name.setText(f'{len(refs)} 项已选');self.info.setText('可一起拖出或打包 ZIP')
        self.icon.set_content('file',pixmap=stack_pixmap(self.shelf.content,refs,128,dpr=self.devicePixelRatioF(),preview_cache=self.shelf.preview_cache))
        self.stack.setCurrentWidget(self.icon);self.copy_button.setToolTip('复制所选内容')
        self.group_title.setText(f'已选择 {len(refs)} 项')
        self.group_art.setPixmap(stack_pixmap(self.shelf.content,refs,72,dpr=self.devicePixelRatioF(),preview_cache=self.shelf.preview_cache))
        from reference_widgets import InsetDivider
        for w in (self.preview_head,self.content_scroll,self.action_footer,*self.findChildren(InsetDivider)):
            w.hide()
        self.group_view.setGeometry(self.rect());self.group_view.show();self.group_view.raise_()

    def resizeEvent(self,event):
        super().resizeEvent(event)
        self.group_view.setGeometry(self.rect())

    def resume_preview(self):
        if (not getattr(self,'_pending_preview',False) or self.shelf.content_transition_active()
                or not self.shelf.expanded or not self.shelf.isVisible()): return
        ref=self.current_path
        if ref in self.shelf.files['permanent']:
            self.show_path(ref,force=True)

    def copy_current(self):
        if not self.current_path: return
        if getattr(self,'_group_refs',()): self.shelf.copy_items(self._group_refs)
        elif self.stack.currentWidget() is self.text and not self._text_truncated: QApplication.clipboard().setText(self.text.toPlainText())
        else: self.shelf.copy_items([self.current_path])
        self.copy_button.set_glyph("check"); self.copy_button.spring.kick({"scale":1.8})
        self._copy_feedback.start(850)
        self.shelf.touch()

    def hideEvent(self,event):
        if self.current_path and self.stack.currentWidget() is self.media:self._pending_preview=True
        self.media.stop()
        super().hideEvent(event)
