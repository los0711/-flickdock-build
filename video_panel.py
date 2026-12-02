"""Movable media window, expanded source matrix and an owned cover/player dialog."""
from pathlib import Path
import sys
import time
import math
import re
from PySide6.QtCore import QPointF,QRect,QRectF,QSize,Qt,QTimer
from PySide6.QtGui import QFont,QFontMetricsF,QPainter,QColor,QLinearGradient,QPainterPath,QPen
from PySide6.QtWidgets import QButtonGroup,QCheckBox,QFrame,QGridLayout,QHBoxLayout,QLabel,QLineEdit,QPushButton,QSizePolicy,QStackedWidget,QVBoxLayout,QWidget
from app_settings import ReferenceModalDialog,SettingsCloseButton,SettingsToggleSwitch
from native_ui_common import SEGMENT_INSET_PX
from native_ui_common import (RADIUS_PANEL_PX,colors,font_css_stack,keyboard_focus_visible,
    paint_rounded_surface,qss_color,set_ui_weight,RADIUS_CARD_PX,RADIUS_CONTROL_PX)
from reference_widgets import button,css,refresh_tree,icon
from image_preview import ImagePreview
from media_preview import MediaPreview
from ui_transitions import SelectionSurface
from window_chrome import WindowChrome

VIDEO_WINDOW_SIZE=QSize(980,740)
VIDEO_WINDOW_MIN_SIZE=QSize(600,420)
SOURCE_GRID_BREAKPOINT_PX=580
SOURCE_CARD_SPACING_PX=10
SOURCE_TAB_HEIGHT_PX=30
SOURCE_TAB_PADDING_PX=14
SOURCE_TAB_COUNT_GAP_PX=5
MAC_WINDOW_CONTROLS=(('close','#FF5F56','关闭视频解析'),('min','#FFBD2E','最小化'),('max','#27C93F','最大化或还原'))
PROMPT_SWITCH_WIDTH_PX=44
SKELETON_CYCLE_SECONDS=1.6


class VideoSkeleton(QWidget):
    """An honest loading placeholder; the frame clock runs only while visible."""
    def __init__(self,parent,*,motion=True):
        super().__init__(parent)
        from display_frames import FramePulse
        self._pulse=FramePulse(self,follow_refresh_rate=True);self._pulse.timeout.connect(self.update)
        self._active=False;self._motion=motion;self.dark=True
        self.setAccessibleName('正在解析视频信息')
        self.setMinimumHeight(420);self.setSizePolicy(QSizePolicy.Expanding,QSizePolicy.Fixed)
        self.hide()

    def set_active(self,active):
        active=bool(active)
        if active==self._active:return
        self._active=active;self.setVisible(active)
        self._sync_pulse()

    def _sync_pulse(self):
        from ui_transitions import motion_allowed
        if self._active and self.isVisible() and self._motion and motion_allowed():
            if not self._pulse.isActive():self._pulse.start()
        else:self._pulse.stop()

    def showEvent(self,event):
        super().showEvent(event);self._sync_pulse()

    def hideEvent(self,event):
        self._pulse.stop();super().hideEvent(event)

    def resizeEvent(self,event):
        height=420 if event.size().width()>=SOURCE_GRID_BREAKPOINT_PX else 600
        if self.minimumHeight()!=height:self.setMinimumHeight(height)
        super().resizeEvent(event)

    def paintEvent(self,event):
        p=QPainter(self);p.setRenderHint(QPainter.Antialiasing);p.setPen(Qt.NoPen)
        base=QColor('#272727' if self.dark else '#E6E6E6')
        shine=QColor('#383838' if self.dark else '#F0F0F0')
        phase=(time.monotonic()%SKELETON_CYCLE_SECONDS)/SKELETON_CYCLE_SECONDS if self._pulse.isActive() else .5
        width=max(1,self.width());gradient=QLinearGradient(-width+2*width*phase,0,2*width*phase,0)
        gradient.setColorAt(0,base);gradient.setColorAt(.5,shine);gradient.setColorAt(1,base);p.setBrush(gradient)
        def block(x,y,w,h,r=6):
            p.drawRoundedRect(QRectF(x,y,max(0,w),h),r,r)
        block(0,0,140,86,10);block(156,8,min(330,width-156),16)
        block(156,34,min(190,width-156),11);block(156,58,min(130,width-156),11)
        block(0,118,92,14)
        columns=2 if width>=SOURCE_GRID_BREAKPOINT_PX else 1;gap=SOURCE_CARD_SPACING_PX
        card_width=(width-gap*(columns-1))/columns
        for index in range(4):
            x=(index%columns)*(card_width+gap);y=146+(index//columns)*98
            block(x,y,card_width,88,10)
        y=146+((4+columns-1)//columns)*98+12
        block(0,y,90,14)

def plain_label(text,parent,name='videoMeta'):
    label=QLabel(text,parent);label.setObjectName(name);label.setTextFormat(Qt.PlainText)
    return label


def _source_format_icon(option,path=None,actual_codec=''):
    extension=(Path(path).suffix.lstrip('.') if path else option.get('extension') or option.get('details','').split(' · ',1)[0]).lower()
    if not re.fullmatch(r'[a-z0-9]{1,8}',extension):extension=option['kind']
    if option['kind']!='video':return extension,extension.upper()
    if extension=='avi':return extension,'AVI'
    codec=actual_codec if path else option.get('video_codec','')
    if not codec and not path:
        pieces=option.get('details','').split(' · ');codec=pieces[1] if len(pieces)>1 else ''
    codec=str(codec).lower()
    names={'h264':'H.264','avc1':'H.264','h.264':'H.264','hevc':'H.265','hvc1':'H.265',
           'hev1':'H.265','h.265':'H.265','av1':'AV1','av01':'AV1','vp9':'VP9','vp09':'VP9',
           'vp8':'VP8','mpeg4':'MPEG4'}
    label=names.get(codec,'VIDEO')
    return extension,label

class CoverButton(QPushButton):
    def __init__(self,entry,parent):
        super().__init__('',parent);self.entry=entry;self.dark=True
        self.setFixedSize(140,86);self.setCursor(Qt.PointingHandCursor)
        self.setAccessibleName('查看视频封面预览');self.setToolTip('查看封面，或播放已下载的视频')
    def enterEvent(self,event):super().enterEvent(event);self.update()
    def leaveEvent(self,event):super().leaveEvent(event);self.update()
    def paintEvent(self,event):
        from PySide6.QtGui import QPainterPath
        c=colors('dark' if self.dark else 'light');p=QPainter(self);p.setRenderHint(QPainter.Antialiasing)
        path=QPainterPath();path.addRoundedRect(self.rect(),RADIUS_CARD_PX,RADIUS_CARD_PX);p.setClipPath(path);p.fillRect(self.rect(),QColor(c['control']))
        image=self.entry['cover']
        if image is not None:
            crop=image.size().scaled(self.size(),Qt.KeepAspectRatioByExpanding)
            target=QRect((self.width()-crop.width())//2,(self.height()-crop.height())//2,crop.width(),crop.height())
            p.setRenderHint(QPainter.SmoothPixmapTransform);p.drawImage(target,image)
        if self.isDown() or self.underMouse():
            p.fillRect(self.rect(),QColor(0,0,0,70 if self.isDown() else 34))
        if image is not None:
            center=QRect((self.width()-30)//2,(self.height()-30)//2,30,30)
            p.setPen(Qt.NoPen);p.setBrush(QColor(0,0,0,120));p.drawEllipse(center)
            icon('play','#FFFFFF').paint(p,center.adjusted(7,7,-7,-7))
        else:
            p.setPen(QColor(c['secondary']));p.drawText(self.rect(),Qt.AlignCenter,'封面加载中…' if self.entry['cover_state'] in ('idle','queued','loading') else '暂无封面')
        if keyboard_focus_visible(self):
            p.setClipping(False);p.setPen(QPen(QColor(c['link']),1.5));p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(QRectF(self.rect()).adjusted(2,2,-2,-2),RADIUS_CONTROL_PX,RADIUS_CONTROL_PX)
        p.end()

class VideoSourceCard(QFrame):
    def __init__(self,row,controller,parent):
        super().__init__(parent);self.row=row;self.controller=controller;self.setObjectName('videoSourceCard')
        self.setMinimumWidth(220)
        self.setMinimumHeight(0);self.setSizePolicy(QSizePolicy.Expanding,QSizePolicy.Fixed)
        layout=QVBoxLayout(self);layout.setContentsMargins(12,10,12,10);layout.setSpacing(6)
        head=QHBoxLayout();head.setContentsMargins(0,0,0,0);head.setSpacing(10)
        self.kind_frame=QFrame(self);self.kind_frame.setObjectName('videoSourceIcon');self.kind_frame.setFixedSize(36,36)
        art=QHBoxLayout(self.kind_frame);art.setContentsMargins(0,0,0,0)
        self.kind=QLabel(self.kind_frame);self.kind.setAlignment(Qt.AlignCenter);art.addWidget(self.kind)
        head.addWidget(self.kind_frame,0,Qt.AlignTop)
        text=QVBoxLayout();text.setContentsMargins(0,0,0,0);text.setSpacing(4)
        self.title=plain_label(row['option']['label'],self,'videoSourceTitle');text.addWidget(self.title)
        self.details=plain_label('',self);self.details.setWordWrap(True);self.details.setMinimumWidth(0)
        self.details.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Preferred);text.addWidget(self.details)
        text.addStretch();head.addLayout(text,1)
        actions=QVBoxLayout();actions.setContentsMargins(0,0,0,0);actions.setSpacing(4)
        foot=QHBoxLayout();foot.setContentsMargins(0,0,0,0);foot.setSpacing(6)
        self.download=button('','download',variant='secondary',parent=self)
        self.shelf=button('','shelf',variant='secondary',parent=self)
        self.folder=button('','folder',variant='secondary',parent=self)
        for control,action,name in ((self.download,'download','下载'),(self.folder,'folder','打开所在文件夹'),(self.shelf,'shelf','下载后放入搁架')):
            control.setProperty('videoSourceAction',True)
            control.setFixedSize(30,30);control.setAccessibleName(name);control.setToolTip(name)
            control.clicked.connect(lambda checked=False,action=action:self._invoke(action));foot.addWidget(control)
        actions.addLayout(foot);head.addLayout(actions);layout.addLayout(head)
        self.status=plain_label('',self);self.status.setAlignment(Qt.AlignLeft|Qt.AlignVCenter)
        self.status.setWordWrap(True);layout.addWidget(self.status)
        from PySide6.QtWidgets import QProgressBar
        self.progress_row=QWidget(self);progress_line=QHBoxLayout(self.progress_row)
        progress_line.setContentsMargins(0,0,0,0);progress_line.setSpacing(8)
        self.progress=QProgressBar(self.progress_row);self.progress.setFixedHeight(3);self.progress.setTextVisible(False);progress_line.addWidget(self.progress,1)
        self.progress_percent=plain_label('',self.progress_row);self.progress_percent.setAlignment(Qt.AlignRight|Qt.AlignVCenter)
        self.progress_percent.setAccessibleName('下载进度');progress_line.addWidget(self.progress_percent)
        layout.addWidget(self.progress_row)
        self._dark=None;self.refresh('dark')

    def _invoke(self,action):
        if action=='download' and (self.row['job'] or self.row['status']=='queued'):self.controller.cancel(self.row)
        else:self.controller.action(self.row,action)

    def mouseDoubleClickEvent(self,event):
        if event.button()==Qt.LeftButton and self.row['path'] and self.row['status']=='complete':
            self.controller.action(self.row,'open');event.accept();return
        super().mouseDoubleClickEvent(event)

    @staticmethod
    def _format_time(seconds):
        seconds=max(0,int(seconds));hours,seconds=divmod(seconds,3600);minutes,seconds=divmod(seconds,60)
        return f'{hours:02}:{minutes:02}:{seconds:02}' if hours else f'{minutes:02}:{seconds:02}'

    def _update_status(self):
        row=self.row
        labels={'ready':'','queued':'等待下载…','preparing':'正在安装下载组件…','selecting':'正在选择线路…','downloading':'正在下载…','processing':'正在处理媒体…','converting':'正在转换视频格式…','complete':'已下载','cancelled':'已取消','error':'下载失败'}
        status=labels.get(row['status'],'')
        if row['status']=='error' and row['error'].startswith('视频下载组件安装失败'):
            status='组件安装失败，请检查网络后重试'
        if row['status']=='downloading' and row['speed']:status+=f' · {row["speed"]/1024**2:.1f} MB/s'
        if row['status'] in ('processing','converting') and row.get('phase_started') is not None:
            now=time.monotonic();status+=' · 已用 '+self._format_time(now-row['phase_started'])
            finish=row.get('estimated_finish')
            if finish is not None and finish>now:status+=' · 预计剩余 '+self._format_time(math.ceil(finish-now))
        if row['shelved']:status='已放入搁架'
        elif row.get('shelving'):status='正在放入搁架…'
        error=row['error'] if row['status']=='error' else ''
        if (status,error)==getattr(self,'_status_text',None):return
        self._status_text=(status,error)
        self.status.setText(status);self.status.setVisible(bool(status))
        self.status.setToolTip(error if row['status']=='error' else status)
        self.status.setAccessibleName((status+'：'+error) if error else status)

    def refresh(self,theme):
        row=self.row;option=row['option'];busy=row['job'] is not None or row['status']=='queued';complete=row['status']=='complete' and bool(row['path'])
        for control in (self.download,self.folder,self.shelf):
            if control.property('referenceTheme')!=theme:control.setProperty('referenceTheme',theme);control.update()
        if self._dark!=(theme=='dark'):
            self._dark=theme=='dark';refresh_tree(self,theme)
            self.kind_frame.setStyleSheet('QFrame#videoSourceIcon{background:transparent;border:0;}')
        extension,label=_source_format_icon(option,row['path'] if complete else None,row.get('actual_video_codec',''))
        icon_key=(extension,label,self.devicePixelRatioF())
        if getattr(self,'_format_icon_key',None)!=icon_key:
            from flickdock_icons import document_pixmap
            icon_text=label[2:] if label in ('H.264','H.265') else label
            self.kind.setPixmap(document_pixmap(extension,36,dpr=icon_key[2],display_text=icon_text));self.kind.setAccessibleName(label+' 格式')
            self._format_icon_key=icon_key
        if self.property('downloadComplete')!=bool(complete):
            self.setProperty('downloadComplete',bool(complete));self.style().unpolish(self);self.style().polish(self)
        from lan_panel import _size
        size=row['received'] if complete else option['bytes']
        size_text=(('约 ' if option['approximate'] and not complete else '')+_size(size)) if size else '大小待确定'
        detail=f"{option['details']} · {size_text}" if option['details'] else size_text
        if self.details.text()!=detail:
            self.details.setText(detail);self.details.setToolTip(detail);self.details.setAccessibleName(detail)
        self.download.setEnabled(not complete)
        shelving,shelved=bool(row.get('shelving')),bool(row['shelved'])
        if (busy,complete,shelving,shelved)!=getattr(self,'_action_state',None):
            self._action_state=(busy,complete,shelving,shelved)
            self.shelf.setEnabled(not shelved and not shelving)
            self.folder.setEnabled(complete)
            self.folder.setToolTip('打开所在文件夹' if complete else '下载完成后可打开所在文件夹')
            download_label='取消下载' if busy else '下载'
            self.download.setAccessibleName(download_label);self.download.setToolTip(download_label)
            self.shelf.setToolTip('已放入搁架' if shelved else '正在放入搁架…' if shelving else '下载后放入搁架')
        glyph='close' if busy else 'check' if complete else 'download'
        if getattr(self.download,'_video_glyph',None)!=glyph:
            role='green' if complete else 'secondary' if busy else 'link'
            self.download._video_glyph=glyph;self.download._reference_icon=(glyph,role);self.download.setIcon(icon(glyph,colors(theme)[role]))
        c=colors(theme)
        status_color=c['red'] if row['status']=='error' else c['green'] if complete else c['secondary']
        if getattr(self,'_status_color',None)!=status_color:
            self._status_color=status_color
            self.status.setStyleSheet(f'color:{status_color};background:transparent;border:0;')
        self._update_status()
        tooltip=row['error'] if row['status']=='error' else row['path'] or ''
        if self.toolTip()!=tooltip:self.setToolTip(tooltip)
        progress_visible=busy and row['progress'] is not None
        if self.progress_row.isHidden()==progress_visible:self.progress_row.setVisible(progress_visible)
        if row['progress'] is not None:
            self.progress.setRange(0,1000);self.progress.setValue(round(row['progress']*1000))
            self.progress_percent.setText(f'{row["progress"]:.0%}')
            self.progress_percent.setAccessibleName(('转换进度 ' if row['status']=='converting' else '处理进度 ' if row['status']=='processing' else '下载进度 ')+self.progress_percent.text())
        layout=(theme,detail,self.status.text(),progress_visible)
        changed=layout!=getattr(self,'_last_layout',None)
        self._last_layout=layout
        return changed

class VideoSourceTabs(SelectionSurface):
    """Keep the video-source labels and their shared sliding pill in phase."""
    def __init__(self,parent,*,motion):
        super().__init__(parent,radius=SOURCE_TAB_HEIGHT_PX/2,motion=motion)
        self.setObjectName('videoSourceTabs')
        height=SOURCE_TAB_HEIGHT_PX+2*SEGMENT_INSET_PX
        self.set_surface_background('control','control',height/2,stroke_role='border')

    def indicator_path(self,button):
        bounds=self._selection_rect.translated(-button.x(),-button.y())
        path=QPainterPath()
        if not bounds.isEmpty():
            radius=min(bounds.width()/2,bounds.height()/2)
            path.addRoundedRect(bounds,radius,radius)
        return path

    def _spring_frame(self,values):
        super()._spring_frame(values)
        for button in self._selection_buttons:button.update()

    def set_selection_theme(self,theme):
        if self._selection_theme==theme:return
        super().set_selection_theme(theme)
        for button in self._selection_buttons:button.update()


class VideoSourceTab(QPushButton):
    """Draw the title and count against the background that is under them."""
    def __init__(self,title,count,parent):
        super().__init__(f'{title}  {count}',parent)
        self.source_title,self.source_count=title,str(count)
        self.setCursor(Qt.PointingHandCursor);self.setFocusPolicy(Qt.StrongFocus)
        self.setFixedHeight(SOURCE_TAB_HEIGHT_PX);self.setCheckable(True)
        self.setAccessibleName(f'{title}来源，共 {count} 个')
        css(self,"QPushButton{background:transparent;border:0;font:500 12px 'FlickDock UI';}")

    def text_fonts(self):
        title=QFont(self.font());set_ui_weight(title,400)
        count=QFont(title)
        if title.pixelSize()>0:count.setPixelSize(max(8,title.pixelSize()-2))
        else:count.setPointSizeF(max(8.,title.pointSizeF()-1.5))
        set_ui_weight(count,400)
        return title,count

    def sizeHint(self):
        title,count=self.text_fonts()
        width=QFontMetricsF(title).horizontalAdvance(self.source_title)+QFontMetricsF(count).horizontalAdvance(self.source_count)
        return QSize(math.ceil(width)+2*SOURCE_TAB_PADDING_PX+SOURCE_TAB_COUNT_GAP_PX,SOURCE_TAB_HEIGHT_PX)

    def paintEvent(self,event):
        group=self.parentWidget();c=colors(group._selection_theme)
        pill=group.indicator_path(self)
        rect=QRectF(self.rect());radius=rect.height()/2
        outside=QPainterPath();outside.addRect(rect);outside=outside.subtracted(pill)
        painter=QPainter(self)
        painter.setRenderHints(QPainter.Antialiasing|QPainter.TextAntialiasing)
        painter.save();painter.setClipPath(outside)
        if self.isEnabled() and (self.isDown() or self.underMouse()):
            role='control_pressed' if self.isDown() else 'control_hover'
            paint_rounded_surface(painter,rect,radius,qss_color(c[role]))
        inactive_ink=c['text'] if self.isEnabled() else c['muted']
        count_ink=c['secondary'] if self.isEnabled() else c['muted']
        self._paint_label(painter,inactive_ink,count_ink)
        painter.restore()
        if pill.intersects(rect):
            painter.save();painter.setClipPath(pill)
            self._paint_label(painter,c['segment_selected_ink'],c['segment_selected_ink'])
            painter.restore()
        if keyboard_focus_visible(self):
            paint_rounded_surface(painter,rect.adjusted(1,1,-1,-1),radius-1,None,qss_color(c['ring']))
        painter.end()

    def _paint_label(self,painter,ink,count_ink):
        title_font,count_font=self.text_fonts()
        title_metrics=QFontMetricsF(title_font)
        title_width=title_metrics.horizontalAdvance(self.source_title)
        count_width=QFontMetricsF(count_font).horizontalAdvance(self.source_count)
        x=(self.width()-title_width-SOURCE_TAB_COUNT_GAP_PX-count_width)/2
        baseline=(self.height()-title_metrics.height())/2+title_metrics.ascent()
        painter.setPen(QColor(ink));painter.setFont(title_font)
        painter.drawText(QPointF(x,baseline),self.source_title)
        painter.setPen(QColor(count_ink));painter.setFont(count_font)
        painter.drawText(QPointF(x+title_width+SOURCE_TAB_COUNT_GAP_PX,baseline),self.source_count)


class VideoSourceStack(QStackedWidget):
    """Size to the current source page at its actual width, not hidden pages."""
    def __init__(self,parent=None):
        super().__init__(parent)
        policy=QSizePolicy(QSizePolicy.Expanding,QSizePolicy.Fixed)
        policy.setHeightForWidth(True);self.setSizePolicy(policy)
        self.currentChanged.connect(lambda _index:self.updateGeometry())

    def hasHeightForWidth(self):return True

    def heightForWidth(self,width):
        page=self.currentWidget()
        if page is None:return 0
        layout=page.layout()
        if layout is None:return page.sizeHint().height()
        height=layout.heightForWidth(max(1,width))
        return max(0,height if height>=0 else layout.sizeHint().height())

    def sizeHint(self):
        page=self.currentWidget()
        if page is None:return QSize(0,0)
        return QSize(page.sizeHint().width(),self.heightForWidth(max(1,self.width())))

    def minimumSizeHint(self):
        page=self.currentWidget()
        if page is None:return QSize(0,0)
        return QSize(page.minimumSizeHint().width(),self.heightForWidth(max(1,self.width())))

    def resizeEvent(self,event):
        super().resizeEvent(event)
        if event.size().width()!=event.oldSize().width():self.updateGeometry()


class VideoResult(QFrame):
    def __init__(self,entry,controller,parent):
        super().__init__(parent);self.entry=entry;self.controller=controller;self.cards={};self.grids=[];self.columns=0
        self._fit_timer=QTimer(self);self._fit_timer.setSingleShot(True);self._fit_timer.timeout.connect(self._fit_sources)
        self.setSizePolicy(QSizePolicy.Expanding,QSizePolicy.Fixed)
        layout=QVBoxLayout(self);layout.setContentsMargins(0,0,0,0);layout.setSpacing(12)
        summary=QHBoxLayout();summary.setSpacing(14);self.cover=CoverButton(entry,self);summary.addWidget(self.cover)
        self.cover.clicked.connect(lambda:parent.window().show_cover(entry))
        info=QVBoxLayout();info.setSpacing(5);title=plain_label(entry['title'],self,'videoTitle');title.setWordWrap(True);info.addWidget(title)
        duration=entry.get('duration');length=f'{int(duration)//60}:{int(duration)%60:02}' if duration is not None else ''
        meta=plain_label(' · '.join(value for value in (entry['uploader'],length) if value),self);info.addWidget(meta)
        info.addWidget(plain_label(f'解析成功 · {len(entry["sources"])} 个源',self,'videoSuccess'));summary.addLayout(info,1);layout.addLayout(summary)
        tabs=QHBoxLayout();tabs.setContentsMargins(0,0,0,0);tabs.setSpacing(6)
        self.tabs_frame=VideoSourceTabs(self,motion=lambda:getattr(controller.manager,'motion',True))
        self.tabs_frame.setSizePolicy(QSizePolicy.Maximum,QSizePolicy.Fixed)
        tab_row=QHBoxLayout(self.tabs_frame);tab_row.setContentsMargins(*(SEGMENT_INSET_PX,)*4);tab_row.setSpacing(4)
        self.source_tabs={};self.source_stack=VideoSourceStack(self);self.source_group=QButtonGroup(self);self.source_group.setExclusive(True)
        for index,(kind,title) in enumerate((('video','视频'),('audio','音频'))):
            rows=[row for row in entry['sources'] if row['option']['kind']==kind]
            tab=VideoSourceTab(title,len(rows),self.tabs_frame);tab.setEnabled(bool(rows))
            self.source_group.addButton(tab,index);self.source_tabs[kind]=tab;tab_row.addWidget(tab);self.tabs_frame.add_selection_button(tab)
            tab.clicked.connect(lambda checked=False,index=index:self.source_stack.setCurrentIndex(index))
            page=QWidget(self.source_stack);grid=QGridLayout(page);grid.setContentsMargins(0,0,0,0);grid.setSpacing(SOURCE_CARD_SPACING_PX);grid.setAlignment(Qt.AlignTop)
            cards=[]
            for row in rows:
                card=VideoSourceCard(row,controller,page);self.cards[row['key']]=card;cards.append(card)
            self.grids.append((grid,cards));self.source_stack.addWidget(page)
        width=max(tab.sizeHint().width() for tab in self.source_tabs.values())
        for tab in self.source_tabs.values():tab.setMinimumWidth(width)
        tabs.addWidget(self.tabs_frame);tabs.addStretch();layout.addLayout(tabs);layout.addWidget(self.source_stack)
        initial='video' if self.source_tabs['video'].isEnabled() else 'audio'
        self.source_tabs[initial].setChecked(True);self.source_stack.setCurrentIndex(0 if initial=='video' else 1)
        self.source_stack.currentChanged.connect(lambda _index:self._fit_sources())
        self._reflow(2)
        self._fit_sources()

    def resizeEvent(self,event):
        self._reflow(2 if self.width()>=SOURCE_GRID_BREAKPOINT_PX else 1)
        self._fit_sources();super().resizeEvent(event)

    def _fit_sources(self):
        if not self.grids:return
        index=self.source_stack.currentIndex()
        if not 0<=index<len(self.grids):return
        grid=self.grids[index][0];width=max(1,self.width())
        height=grid.heightForWidth(width)
        if height<0:height=grid.sizeHint().height()
        if self.source_stack.minimumHeight()!=height or self.source_stack.maximumHeight()!=height:
            self.source_stack.setFixedHeight(max(0,height));self.layout().invalidate();self.updateGeometry()

    def _reflow(self,columns):
        if self.columns==columns:return
        self.columns=columns
        for grid,cards in self.grids:
            for card in cards:grid.removeWidget(card)
            for index,card in enumerate(cards):grid.addWidget(card,index//columns,index%columns)
            for column in range(2):grid.setColumnStretch(column,1 if column<columns else 0)
        self._fit_sources()

    def refresh(self,theme):
        cover_state=(theme,self.entry['cover_state'],self.entry['cover'])
        if getattr(self,'_last_cover_state',None)!=cover_state:
            self._last_cover_state=cover_state
            self.cover.dark=theme=='dark';self.cover.update()
        self.tabs_frame.set_selection_theme(theme)
        changed=False
        for card in self.cards.values():changed=card.refresh(theme) or changed
        if changed and not self._fit_timer.isActive():
            # Measure once after Qt applies any wrapped status row changes.
            # Progress-only updates do not resize every source grid.
            self._fit_timer.start(0)

class VideoPreview(ReferenceModalDialog):
    def __init__(self,owner):
        super().__init__(owner,surface_width=660,modal=True);self.entry=None;self._theme=None;self._cover_key=None;self.setWindowTitle('视频封面预览')
        self.setWindowModality(Qt.WindowModal)
        header=QHBoxLayout();header.addWidget(plain_label('封面预览',self.body,'videoSourceTitle'),1)
        close=SettingsCloseButton(self.body,glyph_size=14);close.setFixedSize(28,28);close.clicked.connect(self.close);close.setAccessibleName('关闭封面预览');header.addWidget(close);self.close_button=close
        self.body_layout.addLayout(header);self.image=ImagePreview(self.body);self.image.setMinimumHeight(300);self.body_layout.addWidget(self.image)
        self.cover_status=plain_label('',self.body);self.body_layout.addWidget(self.cover_status)
        self.title=plain_label('',self.body,'videoTitle');self.title.setWordWrap(True);self.body_layout.addWidget(self.title)
        self.media=MediaPreview(self.body,motion=owner.manager.motion if hasattr(owner.manager,'motion') else True);self.media.setMinimumHeight(300);self.media.hide();self.body_layout.addWidget(self.media)
        self.play=button('播放已下载的视频','play',parent=self.body);self.play.clicked.connect(self._play_downloaded);self.body_layout.addWidget(self.play)

    def set_entry(self,entry,theme):
        self.media.release_source();self.media.hide();self.image.show();self.entry=entry;self.refresh(theme)

    def refresh(self,theme):
        if self._theme!=theme:
            self._theme=theme;self.set_surface_theme(theme);self.close_button.dark=theme=='dark';self.media.apply_theme(theme);refresh_tree(self)
        if self.entry is None:return
        self.title.setText(self.entry['title'])
        image=self.entry['cover'];key=(self.entry['key'],image.cacheKey() if image is not None else None)
        if key!=self._cover_key:self._cover_key=key;self.image.image=image;self.image.update()
        self.cover_status.setText('封面加载中…' if self.entry['cover_state'] in ('idle','queued','loading') else self.entry['cover_error'] or '')
        self.cover_status.setVisible(bool(self.cover_status.text()))
        self.play.setEnabled(any(row['path'] and row['status']=='complete' for row in self.entry['sources']))

    def _play_downloaded(self):
        row=next((row for row in self.entry['sources'] if row['path'] and row['status']=='complete'),None)
        if row is not None:self.show_media(row)

    def show_media(self,row):
        self.image.hide();self.media.show();self.media.set_source(row['path']);self.adjustSize()

    def hideEvent(self,event):
        self.media.release_source();super().hideEvent(event)

class VideoDialog(ReferenceModalDialog):
    def __init__(self,manager,controller):
        self._layout_ready=False
        # A topmost shelf must not make this independent utility window inherit
        # its native owner z-order. The manager owns this dialog's lifecycle.
        super().__init__(None,surface_width=940,modal=False,utility_chrome=True)
        self.setFont(manager.shelf.font())
        self.manager=manager;self.controller=controller;self.results={};self.cards={};self._theme=None;self.cover_preview=None
        self._phase_timer=QTimer(self);self._phase_timer.setInterval(1000);self._phase_timer.timeout.connect(self._tick_phase_times)
        self.setWindowTitle('FlickDock · 视频解析');self.setMinimumSize(VIDEO_WINDOW_MIN_SIZE)
        self.body_layout.setContentsMargins(22,12,22,20);self.body_layout.setSpacing(20)
        self.title_bar=QWidget(self.surface);self.title_bar.setFixedHeight(44)
        header=QHBoxLayout(self.title_bar);header.setContentsMargins(22,0,12,0);header.setSpacing(12)
        header.addWidget(plain_label('视频解析',self.title_bar,'videoTitle'))
        from reference_widgets import overview_back_button
        self.back_button=overview_back_button(self.title_bar,lambda:manager.return_to_overview(self));header.addWidget(self.back_button);header.addStretch()
        self.close_button=SettingsCloseButton(self.title_bar,glyph_size=14);self.close_button.setFixedSize(28,28);self.close_button.clicked.connect(self.close);self.close_button.setAccessibleName('关闭视频解析');header.addWidget(self.close_button)
        self.surface.layout().insertWidget(0,self.title_bar)
        input_container=QWidget(self.surface);input_row=QHBoxLayout(input_container);input_row.setContentsMargins(22,10,22,10);input_row.setSpacing(8)
        self.url=QLineEdit(input_container);self.url.setPlaceholderText('粘贴视频网页链接…');self.url.setAccessibleName('视频网页链接');self.url.setMaxLength(8192);input_row.addWidget(self.url,1)
        self.parse_button=button('解析',variant='primary',parent=input_container);self.parse_button.setFixedHeight(38);self.parse_button.setMinimumWidth(72);self.parse_button.clicked.connect(self._parse);input_row.addWidget(self.parse_button)
        self.stop_button=button('取消',parent=input_container);self.stop_button.clicked.connect(controller.cancel_parse);input_row.addWidget(self.stop_button)
        self.url.returnPressed.connect(self._parse);self.surface.layout().insertWidget(1,input_container)
        self.message=plain_label('',self.body);self.message.setWordWrap(True);self.body_layout.addWidget(self.message)
        self.skeleton=VideoSkeleton(self.body,motion=getattr(manager,'motion',True));self.body_layout.addWidget(self.skeleton)
        self.result_layout=QVBoxLayout();self.result_layout.setSpacing(24);self.body_layout.addLayout(self.result_layout);self.body_layout.addStretch()
        self.scroll._flickdock_edge_bounce=True
        footer=QWidget(self.surface);footer.setObjectName('videoFooter');footer.setAttribute(Qt.WA_StyledBackground,True)
        foot=QHBoxLayout(footer);foot.setContentsMargins(22,10,22,10);foot.setSpacing(8)
        self.prompt_label=plain_label('复制视频链接时提示解析',footer,'videoSourceTitle');foot.addWidget(self.prompt_label)
        self.prompt=SettingsToggleSwitch('',footer);self.prompt.setFixedWidth(PROMPT_SWITCH_WIDTH_PX)
        self.prompt.setAccessibleName('复制视频链接时提示解析');self.prompt_label.setBuddy(self.prompt)
        self.prompt.toggled.connect(self._prompt_changed);foot.addWidget(self.prompt,0,Qt.AlignLeft)
        self.folder=plain_label('',footer,'videoFolder');self.folder.setMinimumWidth(0);self.folder.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Preferred);self.folder.setAlignment(Qt.AlignRight|Qt.AlignVCenter);foot.addWidget(self.folder,1)
        change=button('更改位置',variant='secondary',parent=footer);change.setMinimumWidth(76)
        change.setAccessibleName('更改视频保存位置');change.clicked.connect(self._choose_folder);foot.addWidget(change);self.folder_button=change
        self.surface.layout().addWidget(footer)
        self.chrome=WindowChrome(self,self.title_bar,manager.settings,'video',surface=self.surface)
        self.traffic_buttons=[]
        if sys.platform=='darwin':
            from native_ui_common import toggle_window_zoom
            from window_chrome import minimize_utility
            traffic=QWidget(self.title_bar);controls=QHBoxLayout(traffic);controls.setContentsMargins(0,0,0,0);controls.setSpacing(8)
            actions={'close':self.close,'min':lambda:minimize_utility(self),'max':lambda:toggle_window_zoom(self)}
            for role,tint,description in MAC_WINDOW_CONTROLS:
                control=QPushButton(traffic);control.setFixedSize(12,12);control.setAutoDefault(False)
                control.setAccessibleName(description);control.setToolTip(description)
                control.setStyleSheet(f'QPushButton{{background:{tint};border:0;border-radius:6px;padding:0;}}')
                control.clicked.connect(actions[role]);controls.addWidget(control);self.traffic_buttons.append(control)
            header.insertWidget(0,traffic);self.close_button.hide()
        self.chrome.default_size=QSize(VIDEO_WINDOW_SIZE)
        self._layout_ready=True;self.resize(VIDEO_WINDOW_SIZE)
        controller.changed.connect(self.refresh);controller.preview_requested.connect(self._preview)
        manager.settings.changed.connect(self.refresh);self.refresh()

    def sizeHint(self):
        return QSize(VIDEO_WINDOW_SIZE) if self._layout_ready else super().sizeHint()

    def adjustSize(self):
        if not self._layout_ready:return super().adjustSize()
        if not self.isVisible() and not self.isMaximized():self.chrome.fit_screen(self.chrome.default_size)

    def resizeEvent(self,event):
        super().resizeEvent(event)
        if hasattr(self,'folder'):self._refresh_folder_label()

    def _refresh_folder_label(self):
        from PySide6.QtGui import QFontMetrics
        folder='保存至 '+self.manager.settings.video_download_dir
        available=self.width()-PROMPT_SWITCH_WIDTH_PX-self.prompt_label.sizeHint().width()-150
        self.folder.setText(QFontMetrics(self.folder.font()).elidedText(folder,Qt.ElideMiddle,max(80,available)))
        self.folder.setToolTip(folder)

    def _parse(self):self.controller.parse(self.url.text())

    def show_cover(self,entry):
        if not self.isVisible() or entry not in self.controller.entries:return
        if self.cover_preview is None:self.cover_preview=VideoPreview(self)
        self.cover_preview.set_entry(entry,self.manager.settings.theme);self.cover_preview.show();self.cover_preview.raise_()

    def _preview(self,row):
        if row not in self.controller.sources() or not row['path']:return
        self.show_cover(row['entry']);self.cover_preview.show_media(row)

    def _sync_phase_timer(self):
        active=self.isVisible() and any(card.row['status'] in ('processing','converting') for card in self.cards.values())
        if active and not self._phase_timer.isActive():self._phase_timer.start()
        elif not active:self._phase_timer.stop()

    def _tick_phase_times(self):
        for card in self.cards.values():
            if card.row['status'] in ('processing','converting'):card._update_status()

    def showEvent(self,event):
        super().showEvent(event)
        if hasattr(self,'_phase_timer'):self._sync_phase_timer()

    def hideEvent(self,event):
        self._phase_timer.stop()
        if self.cover_preview:self.cover_preview.hide()
        super().hideEvent(event)

    def _prompt_changed(self,value):
        try:self.manager.settings.update(video_link_prompt=value)
        except (OSError,ValueError) as error:self.controller.message=str(error);self.controller.message_error=True;self.refresh()

    def _choose_folder(self):
        from PySide6.QtWidgets import QFileDialog
        folder=QFileDialog.getExistingDirectory(self,'选择视频保存位置',self.manager.settings.video_download_dir)
        if folder:
            try:self.manager.settings.update(video_download_dir=folder)
            except (OSError,ValueError) as error:self.controller.message=str(error);self.controller.message_error=True;self.refresh()

    def refresh(self):
        theme=self.manager.settings.theme;dark=theme=='dark'
        from theme_accent import current
        accent=current()
        if self._theme!=theme or getattr(self,'_accent',None)!=accent:
            self._accent=accent
            self._theme=theme;self.set_surface_theme(theme);self.close_button.dark=dark;c=colors(theme)
            from native_ui_common import apply_widget_theme_style
            apply_widget_theme_style(self,
                f'QLabel{{color:{c["text"]};background:transparent;font-size:12px;}} QLabel#videoTitle{{font-size:15px;font-weight:600;}} QLabel#videoSourceTitle{{font-size:12px;font-weight:600;}} QLabel#videoMeta{{font-size:11px;color:{c["secondary"]};}} QLabel#videoSuccess{{font-size:11px;color:{c["green"]};}} QWidget#videoFooter{{background:transparent;border:0;border-bottom-left-radius:{c["radius"]}px;border-bottom-right-radius:{c["radius"]}px;}} QFrame#videoSourceCard{{background:{c["card"]};border:1px solid {c["border"]};border-radius:{RADIUS_PANEL_PX}px;}} QFrame#videoSourceCard:hover{{background:{c["hover"]};}} QLineEdit{{background:{c["input"]};color:{c["text"]};border:1px solid {c["input_border"]};border-radius:{RADIUS_CONTROL_PX}px;padding:10px 12px;}} QLineEdit:focus{{border-color:{c["ring"]};}} QProgressBar{{background:{c["control"]};border:0;border-radius:3px;}} QProgressBar::chunk{{background:{c["action"]};border-radius:3px;}}'
                f'QCheckBox{{font-size:12px;color:{c["text"]};}} QLabel#videoFolder{{font-size:11px;color:{c["secondary"]};font-family:{font_css_stack(technical=True)};}} QFrame#videoSourceCard[downloadComplete="true"]{{background:{c["selected"]};}}'
            )
            refresh_tree(self,theme)
            self.prompt.dark=dark
        blocked=self.prompt.blockSignals(True);self.prompt.setChecked(self.manager.settings.video_link_prompt);self.prompt.blockSignals(blocked)
        self._refresh_folder_label()
        busy=self.controller.extracting is not None;self.parse_button.setEnabled(not busy);self.parse_button.setText('解析中…' if busy else '解析');self.stop_button.setVisible(busy)
        self.skeleton.dark=dark;self.skeleton.set_active(busy)
        self.message.setText(self.controller.message)
        c=colors(theme)
        status_color=c['red'] if self.controller.message_error else c['secondary']
        if getattr(self,'_message_color',None)!=status_color:
            self._message_color=status_color
            self.message.setStyleSheet(f'color:{status_color};background:transparent;border:0;')
        self.message.setVisible(not self.controller.entries or busy or self.controller.message_error)
        keys={entry['key'] for entry in self.controller.entries}
        for key in list(self.results):
            if key not in keys:
                result=self.results.pop(key);self.result_layout.removeWidget(result);result.hide();result.deleteLater()
                for source_key in result.cards:self.cards.pop(source_key,None)
        for entry in self.controller.entries:
            if entry['key'] not in self.results:
                result=VideoResult(entry,self.controller,self.body);self.results[entry['key']]=result;self.result_layout.addWidget(result);self.cards.update(result.cards)
            self.results[entry['key']].refresh(theme)
        self._sync_phase_timer()
        if self.cover_preview and self.cover_preview.entry is not None:
            if self.cover_preview.entry not in self.controller.entries:self.cover_preview.hide()
            else:self.cover_preview.refresh(theme)
