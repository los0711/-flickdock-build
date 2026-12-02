"""Shared interactive monitor preview, independent of settings storage."""
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from PySide6.QtCore import QEvent,QPoint,QPointF,QRectF,Qt,QTimer,Signal
from PySide6.QtGui import QColor,QLinearGradient,QPainter,QPainterPath,QPen,QPixmap,QPolygonF
from PySide6.QtWidgets import QButtonGroup,QHBoxLayout,QLabel,QPushButton,QScrollArea,QWidget
from magnetic_settings import EDGES,LABELS,default_edges,region_rect

from display_frames import DisplayAnimation
from native_ui_common import colors,icon,paint_rounded_surface,qss_color
from ui_transitions import motion_allowed


TRIGGER_STEPS = ('移动到触发条', '搁架从边缘展开', '移开后收起')
MAGNETIC_STEPS = ('按住并拖动文件', '靠近磁吸区域', '松开加入搁架')
DEMO_MS = 5600
DEMO_HEIGHT = 205
MIN_VISIBLE_FRACTION = .65


def _progress(time, start, end):
    return max(0., min(1., (time-start)/(end-start)))


def _ease(t):
    return t*t*(3-2*t)


def _move(start, end, progress):
    return start+(end-start)*_ease(progress)


def _box(center, width, height):
    return QRectF(center.x()-width/2, center.y()-height/2, width, height)


@lru_cache(maxsize=4)
def _shelf_screenshot(mode, dark):
    theme = 'dark' if dark else 'light'
    path = Path(__file__).resolve().parent / 'assets' / 'ui' / f'edge-demo-{mode}-{theme}.png'
    image = QPixmap(str(path))
    if image.isNull():
        raise OSError(f'Unable to load settings demo screenshot: {path}')
    return image


def _screenshot_size(image, scene, max_width):
    return image.size().scaled(round(min(max_width,scene.width()-16)),
                               round(scene.height()-18),Qt.KeepAspectRatio)


def display_picker(parent):
    from app_settings import SettingsComboBox,_SettingsParamCell
    cell=_SettingsParamCell(parent,role='card',radius=14)
    layout=QHBoxLayout(cell);layout.setContentsMargins(12,8,12,8);layout.setSpacing(10)
    label=QLabel('显示器',cell);label.setObjectName('settingsDetail');layout.addWidget(label,1)
    combo=SettingsComboBox(cell);combo.setMinimumWidth(190);combo.setAccessibleName('选择显示器')
    combo.setToolTip('切换要查看和设置的显示器。')
    layout.addWidget(combo)
    return cell,combo


def edge_choices(parent, select):
    row=QHBoxLayout();row.setSpacing(4)
    group=QButtonGroup(parent);buttons={}
    for edge in EDGES:
        button=QPushButton(LABELS[edge],parent);button.setCheckable(True);button.setFixedHeight(28)
        button.setObjectName('settingsLink');button.setAutoDefault(False)
        button.clicked.connect(lambda _,edge=edge:select(edge))
        group.addButton(button);row.addWidget(button);buttons[edge]=button
    return row,buttons


def apply_edge_theme(buttons, theme):
    from native_ui_common import colors
    c=colors(theme)
    for button in buttons.values():
        button.setStyleSheet(
            f'QPushButton{{background:{c["card"]};color:{c["secondary"]};border:1px solid {c["border"]};border-radius:14px;padding:3px 12px;font-size:11px;}}'
            f'QPushButton:checked{{background:{c["segment_selected"]};color:{c["segment_selected_ink"]};border-color:{c["segment_selected"]};font-weight:600;}}'
            f'QPushButton:hover:!checked{{background:{c["control_hover"]};color:{c["text"]};}}')


class MonitorDiagram(QWidget):
    edge_clicked=Signal(str)

    def __init__(self,parent=None,*,mode='magnetic'):
        super().__init__(parent)
        self.setFixedHeight(DEMO_HEIGHT)
        self.setMinimumWidth(240)
        self.rows=default_edges()
        self.enabled=True
        self.selected='left'
        self.dark=False
        self.mode=mode
        self.marker=None
        self.trigger_enabled=True
        self.trigger_view='compact'
        self.demo_time=0.
        self._demo_visible=False
        self._viewport=None
        self._visibility=QTimer(self, singleShot=True)
        self._visibility.timeout.connect(self._check_visibility)
        self.demo=DisplayAnimation(self,defer_paint=True)
        self.demo.setDuration(DEMO_MS)
        self.demo.setStartValue(0.)
        self.demo.setEndValue(1.)
        self.demo.valueChanged.connect(self._demo_frame)
        self.demo.finished.connect(self._restart_demo)
        steps=MAGNETIC_STEPS if mode=='magnetic' else TRIGGER_STEPS
        self.setAccessibleName('文件边缘磁吸演示' if mode=='magnetic' else '触发条演示')
        self.setAccessibleDescription('，'.join(steps))
        self.buttons={}
        self.hover_edge=None
        for edge in EDGES:
            button=QPushButton(self)
            button.setFlat(True)
            button.setCursor(Qt.PointingHandCursor)
            button.setStyleSheet('QPushButton{background:transparent;border:0;}')
            button.clicked.connect(lambda _,edge=edge:self.edge_clicked.emit(edge))
            button.installEventFilter(self)
            self.buttons[edge]=button

    def eventFilter(self,watched,event):
        if watched is self._viewport:
            if event.type() in (QEvent.Resize,QEvent.Show,QEvent.Hide):
                self._schedule_visibility()
            return False
        edge=next((key for key,button in self.buttons.items() if button is watched),None)
        if event.type()==QEvent.Enter:
            self.hover_edge=edge
            self.update()
        elif event.type()==QEvent.Leave:
            self.hover_edge=None
            self.update()
        elif event.type() in (QEvent.MouseButtonPress,QEvent.MouseButtonRelease,QEvent.FocusIn,QEvent.FocusOut):
            self.update()
        return super().eventFilter(watched,event)

    def frame(self):
        width=min(460,self.width()-30)
        return QRectF((self.width()-width)/2,8,width,179)

    def set_values(self,rows,enabled,selected,*,marker=None):
        changed=(rows,enabled,selected,marker)!=(self.rows,self.enabled,self.selected,self.marker)
        self.rows=deepcopy(rows)
        self.enabled=enabled
        self.selected=selected
        self.marker=marker
        name='磁吸' if self.mode=='magnetic' else '触发条'
        for edge,button in self.buttons.items():
            button.setAccessibleName(f'{LABELS[edge]}{name}，定位到该边缘的设置')
        if changed:
            self._restart_demo()
        self.update()

    def set_trigger_example(self,enabled,view):
        if (enabled,view)!=(self.trigger_enabled,self.trigger_view):
            self.trigger_enabled=enabled
            self.trigger_view=view
            self._restart_demo()

    def showEvent(self,event):
        super().showEvent(event)
        if self._viewport is None:
            ancestor=self.parentWidget()
            while ancestor is not None and not isinstance(ancestor,QScrollArea):
                ancestor=ancestor.parentWidget()
            if ancestor is not None:
                self._viewport=ancestor.viewport()
                self._viewport.installEventFilter(self)
                ancestor.verticalScrollBar().valueChanged.connect(self._schedule_visibility)
        self._schedule_visibility()

    def hideEvent(self,event):
        self._visibility.stop()
        self._set_demo_visible(False)
        super().hideEvent(event)

    def _schedule_visibility(self,*_):
        self._visibility.start(0)

    def _check_visibility(self):
        visible=self.isVisible()
        if visible and self._viewport is not None:
            viewport=self._viewport
            top=viewport.mapFromGlobal(self.mapToGlobal(QPoint()))
            scene=self.frame().translated(QPointF(top))
            visible=scene.intersected(QRectF(viewport.rect())).height()>=scene.height()*MIN_VISIBLE_FRACTION
        self._set_demo_visible(visible)

    def _set_demo_visible(self,visible):
        if visible!=self._demo_visible:
            self._demo_visible=visible
            self._restart_demo()

    def _active(self):
        return self.enabled and self.rows[self.selected]['enabled'] and self.trigger_enabled

    def _restart_demo(self):
        self.demo.stop()
        if self._demo_visible and self._active():
            if motion_allowed():
                self.demo.start()
            else:
                self._demo_frame(.86 if self.mode=='magnetic' else .46)
        else:
            self._demo_frame(0.)

    def _demo_frame(self,value):
        self.demo_time=float(value)
        self.update()

    def _scene_icon(self,painter,name,point,color,size=14):
        icon(name,color,size).paint(painter,QRectF(point.x(),point.y(),size,size).toAlignedRect())

    def _file(self,painter,rect,*,opacity=1.):
        painter.save()
        painter.setOpacity(opacity)
        paint_rounded_surface(painter,rect,6,QColor('#4b74ac'))
        pen=QPen(QColor('#ffffff'),1.2,Qt.SolidLine,Qt.RoundCap,Qt.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        x,y=rect.center().x(),rect.center().y()
        picture=QPolygonF([QPointF(x+i,y+j) for i,j in ((-5,-7),(1,-7),(5,-3),(5,7),(-5,7))])
        painter.drawPolygon(picture)
        painter.drawLine(QPointF(x-2,y+1),QPointF(x+2,y+1))
        painter.drawLine(QPointF(x-2,y+4),QPointF(x+2,y+4))
        painter.restore()

    def _cursor(self,painter,point,held):
        if held:
            painter.setPen(QPen(QColor('#a4bdff'),1.2))
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(point,10,10)
        shape=QPolygonF([point+QPointF(x,y) for x,y in ((0,0),(0,19),(5,14),(8,21),(11,19),(8,13),(15,13))])
        painter.setPen(QPen(QColor('#16171c'),1.1,Qt.SolidLine,Qt.RoundCap,Qt.RoundJoin))
        painter.setBrush(QColor('#ffffff'))
        painter.drawPolygon(shape)

    def _trigger_scene(self,painter,scene,edge,normal,time):
        image=_shelf_screenshot(self.trigger_view,self.dark)
        size=_screenshot_size(image,scene,254 if self.trigger_view=='expanded' else 160)
        width,height=size.width(),size.height()
        center=edge+QPointF(normal.x()*(width/2+7),normal.y()*(height/2+7))
        center.setX(min(scene.right()-width/2-5,max(scene.left()+width/2+5,center.x())))
        center.setY(min(scene.bottom()-height/2-5,max(scene.top()+height/2+5,center.y())))
        enter=_progress(time,.29,.38)
        leave=_progress(time,.72,.81)
        extent=_ease(enter)*(1-_ease(leave))
        if extent>0:
            painter.save()
            painter.setOpacity(extent)
            shift=normal*(22*(extent-1))
            painter.drawPixmap(_box(center+shift,width,height),image,QRectF(image.rect()))
            painter.restore()
        initial=scene.center()-normal*26+QPointF(0,17)
        tip=_move(initial,edge,_progress(time,.07,.29))
        if time>=.39:
            tip=_move(edge,center,_progress(time,.39,.52))
        if time>=.64:
            tip=_move(center,initial,_progress(time,.64,.74))
        self._cursor(painter,tip,False)

    def _magnetic_scene(self,painter,scene,edge,normal,c,time):
        # The edge field receives the file directly. The final card shows the
        # saved item; it represents what the user sees when opening the shelf.
        browse_center=scene.center()+normal*(scene.width()*.19 if normal.x() else 24)
        explorer=_box(browse_center,min(142,scene.width()-28),86)
        receipt=_ease(_progress(time,.60,.69))
        painter.save()
        painter.setOpacity(1-receipt)
        paint_rounded_surface(painter,explorer,8,qss_color(c['card']),qss_color(c['border']))
        self._scene_icon(painter,'folder',explorer.topLeft()+QPointF(8,7),c['secondary'])
        painter.setPen(qss_color(c['text']))
        painter.drawText(explorer.adjusted(28,6,-6,-60),Qt.AlignVCenter,'文件资源管理器')
        origin=explorer.topLeft()+QPointF(39,55)
        self._file(painter,_box(origin,28,32),opacity=.45 if .20<=time<.62 else 1.)
        painter.setPen(qss_color(c['secondary']))
        painter.drawText(explorer.adjusted(58,33,-4,-27),Qt.AlignVCenter,'项目.pdf')
        for line_width,height in ((49,57),(34,66)):
            hint=QRectF(explorer.left()+58,explorer.top()+height,line_width,3)
            paint_rounded_surface(painter,hint,1,qss_color(c['border']))
        painter.restore()
        position=_move(origin,edge+normal*12,_progress(time,.20,.47))
        fade=_ease(_progress(time,.34,.47))*(1-_ease(_progress(time,.53,.68)))
        if fade>0:
            reach=74 if normal.x() else 48
            band=_box(edge+normal*(reach/2),reach if normal.x() else 116,116 if normal.x() else reach)
            gradient=QLinearGradient(edge,edge+normal*reach)
            gradient.setColorAt(0,QColor(115,151,255,round(220*fade)))
            gradient.setColorAt(.37,QColor(84,118,245,round(96*fade)))
            gradient.setColorAt(1,QColor(66,94,215,0))
            painter.setPen(Qt.NoPen)
            painter.setBrush(gradient)
            painter.drawRoundedRect(band,10,10)
        drop=_progress(time,.52,.62)
        if .20<=time<.62:
            file_position=_move(position,edge-normal*4,drop)
            self._file(painter,_box(file_position,28-12*drop,32-13*drop),opacity=1-drop)
        if receipt>0:
            painter.save()
            painter.setOpacity(receipt)
            image=_shelf_screenshot('compact',self.dark)
            size=_screenshot_size(image,scene,160)
            result=scene.center()+QPointF(0,8*(1-receipt))
            painter.drawPixmap(_box(result,size.width(),size.height()),image,QRectF(image.rect()))
            painter.restore()
        if time<.20:
            tip=_move(explorer.bottomRight()+QPointF(7,8),origin,_progress(time,.06,.20))
        elif time<.52:
            tip=position+QPointF(9,9)
        else:
            tip=_move(position+QPointF(9,9),edge+normal*19,_progress(time,.52,.67))
        self._cursor(painter,tip,.20<=time<.52)

    def _paint_example(self,painter,scene,region,c):
        normal={'left':QPointF(1,0),'right':QPointF(-1,0),'top':QPointF(0,1),'bottom':QPointF(0,-1)}[self.selected]
        edge=QPointF(region.center())
        if normal.x():
            edge.setX(scene.left()+4 if normal.x()>0 else scene.right()-4)
        else:
            edge.setY(scene.top()+4 if normal.y()>0 else scene.bottom()-4)
        painter.save()
        clip=QPainterPath()
        clip.addRoundedRect(scene,12,12)
        painter.setClipPath(clip)
        if not self._active():
            painter.setPen(qss_color(c['secondary']))
            painter.drawText(scene,Qt.AlignCenter,'当前边缘未启用')
        elif self.mode=='magnetic':
            self._magnetic_scene(painter,scene,edge,normal,c,self.demo_time)
        else:
            self._trigger_scene(painter,scene,edge,normal,self.demo_time)
        painter.restore()

    def resizeEvent(self,event):
        super().resizeEvent(event);r=self.frame()
        self._schedule_visibility()
        for edge,button in self.buttons.items():
            if edge in ('left','right'):
                rect=QRectF(r.left()-12 if edge=='left' else r.right()-12,r.top()+12,24,r.height()-24)
            else:rect=QRectF(r.left()+12,r.top()-12 if edge=='top' else r.bottom()-12,r.width()-24,24)
            button.setGeometry(rect.toAlignedRect())

    def paintEvent(self,event):
        c=colors('dark' if self.dark else 'light')
        accent=QColor(c['action'])
        p=QPainter(self)
        p.setRenderHints(QPainter.Antialiasing|QPainter.SmoothPixmapTransform)
        r=self.frame()
        border=QColor('#4A4E59' if self.dark else '#C2C6D1')
        paint_rounded_surface(p,r,12,qss_color(c['subcard']),border)
        dock=_box(QPointF(r.center().x(),r.bottom()-15),94,21)
        paint_rounded_surface(p,dock,8,qss_color(c['card']),qss_color(c['border']))
        for i,name in enumerate(('grid','folder','shelf')):
            x=dock.left()+13+i*25
            self._scene_icon(p,name,QPointF(x,dock.top()+4),c['secondary'],13)
        virtual=r.adjusted(4,4,-4,-4).toRect()
        selected_region=None
        for edge,row in self.rows.items():
            region=region_rect(virtual,edge,{**row,'width':max(3,round(row['width']*.10))})
            if edge==self.selected:selected_region=region
            enabled=self.enabled and self.trigger_enabled and row['enabled']
            marker=QColor(self.marker[0]) if self.marker else accent
            intensity=self.marker[1]/100 if self.marker else 1
            color=QColor(marker if enabled else border);color.setAlpha(round(38*intensity) if enabled else 10)
            p.fillRect(region,color)
            color=QColor(marker if enabled else border);color.setAlpha(round(255*intensity) if enabled else 80)
            if self.hover_edge==edge or self.buttons[edge].hasFocus():color.setAlpha(255);color=color.lighter(115)
            if self.buttons[edge].isDown():color=color.darker(115)
            p.setPen(QPen(color,5 if self.hover_edge==edge else 4 if enabled else 2,Qt.SolidLine,Qt.RoundCap))
            if edge in ('left','right'):
                x=r.left() if edge=='left' else r.right()
                p.drawLine(x,region.top(),x,region.bottom())
            else:
                y=r.top() if edge=='top' else r.bottom()
                p.drawLine(region.left(),y,region.right(),y)
        if selected_region is not None:
            self._paint_example(p,r,selected_region,c)
        p.end()


