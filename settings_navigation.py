"""One scroll document with accessible anchor navigation and scroll tracking."""
from collections import Counter
import sys
import time
from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QRectF, QSignalBlocker, QTimer, QEasingCurve, Qt
from PySide6.QtGui import QColor,QInputDevice,QPainter
from PySide6.QtWidgets import QApplication,QAbstractItemView,QAbstractScrollArea,QListWidget,QStyledItemDelegate,QStyle,QWidget
from display_frames import DisplayAnimation, FramePulse
from ui_transitions import motion_allowed
from native_ui_common import paint_rounded_surface,RADIUS_CONTROL_PX

ANCHOR_TOP_INSET_PX = 20
TRACKING_INSET_PX = 28
WHEEL_SCROLL_DURATION_MS = 220
WHEEL_IMMEDIATE_STEP = 1
WHEEL_NOTCH = 120
WHEEL_RETARGET_HANDLE = .24
WHEEL_RETARGET_MAX_SLOPE = 3.
PRECISION_SCROLL_IDLE_SECONDS = .055
SETTINGS_ANCHOR_DURATION_MS = 220
SCROLL_BOUNCE_DISTANCE_PX = 36
SCROLL_BOUNCE_DURATION_MS = 250
SCROLL_BOUNCE_IDLE_MS = 100
MAC_TRACKPAD_PULL_PX = 16


def scroll_pull_offset(offset,wheel_delta,limit=SCROLL_BOUNCE_DISTANCE_PX):
    """Resist the wheel more as visual overscroll approaches its limit."""
    step=max(-12.,min(12.,float(wheel_delta)*.12))
    if offset*step>0:
        step*=max(.08,1-abs(offset)/limit)
    return max(-limit,min(limit,offset+step))


def _at_scroll_edge(bar,distance):
    return (distance<0 and bar.value()<=bar.minimum()) or (distance>0 and bar.value()>=bar.maximum())


def _parent_can_scroll(area,distance):
    parent=area.parentWidget()
    while parent is not None:
        if isinstance(parent,QAbstractScrollArea):
            bar=parent.verticalScrollBar()
            if bar.maximum()>bar.minimum() and not _at_scroll_edge(bar,distance):return True
        parent=parent.parentWidget()
    return False


class _BounceOverlay(QWidget):
    """Brief visual overscroll; the real scrollbar never passes its limits."""
    def __init__(self,viewport):
        super().__init__(viewport);self.snapshot=None;self.offset=0.;self.edge_backgrounds=()
        self.setAttribute(Qt.WA_TransparentForMouseEvents);self.setAttribute(Qt.WA_NoSystemBackground);self.hide()

    @property
    def background(self):
        return self.edge_backgrounds[self.offset<0] if self.edge_backgrounds else QColor()

    def paintEvent(self,event):
        if self.snapshot is None:return
        painter=QPainter(self);painter.setClipRect(self.rect());painter.fillRect(self.rect(),self.background)
        painter.drawPixmap(QPointF(0,self.offset),self.snapshot);painter.end()


def _bounce_edge_colors(area,snapshot):
    from native_ui_common import qss_color
    import ui_theme
    color=area.property('scrollBackdropColor')
    if color:return qss_color(color),qss_color(color)
    if area.property('scrollBackdropFromSnapshot'):
        # The overview's left viewport gutter always belongs to its backing.
        # Use the composited color so the stretch follows translucent glass.
        image=snapshot.toImage()
        if not image.isNull():
            corner=image.pixelColor(0,0)
            if corner.alpha():return corner,corner
    role=area.property('scrollBackdropRole')
    fallback=qss_color(ui_theme.color(role or 'window_backdrop'))
    if role:return fallback,fallback
    image=snapshot.toImage()
    width,height=image.width(),image.height()
    if not width or not height:return fallback,fallback
    # Sample both exposed edges. A corner can belong to a border, gutter or
    # scrollbar, while a few text/icon pixels should not tint the whole gap.
    def color_at_edge(top):
        rows=(min(height-1,step) if top else max(0,height-1-step) for step in (1,3,5))
        colors=Counter(image.pixel(x,y) for y in rows for x in range(width//16,width,max(1,width//24))
                       if image.pixelColor(x,y).alpha()==255)
        return QColor.fromRgb(colors.most_common(1)[0][0]) if colors else fallback
    return color_at_edge(True),color_at_edge(False)


class ScrollBoundaryBounce(QObject):
    def __init__(self,area):
        super().__init__(area);self.area=area;self.overlay=_BounceOverlay(area.viewport())
        self.animation=DisplayAnimation(self,defer_paint=bool(area.property('deferWheelPaint')))
        self.animation.setDuration(SCROLL_BOUNCE_DURATION_MS)
        self.animation.valueChanged.connect(self._frame);self.animation.finished.connect(self.stop)
        self.ease=QEasingCurve(QEasingCurve.OutCubic);self.start_offset=0.
        self.idle=QTimer(self);self.idle.setSingleShot(True);self.idle.timeout.connect(self.release)
        area.viewport().installEventFilter(self)

    def kick(self,distance):
        if not motion_allowed() or not self.area.isVisible():return
        overlay=self.overlay;self.animation.stop()
        if not overlay.isVisible():
            viewport=self.area.viewport();window=viewport.window()
            # Capture the composited background for transparent viewports.
            if window is not viewport and window.isVisible():
                rect=QRect(viewport.mapTo(window,QPoint()),viewport.size())
                overlay.snapshot=window.grab(rect)
            else:overlay.snapshot=viewport.grab()
            if overlay.snapshot.isNull():return
            overlay.edge_backgrounds=_bounce_edge_colors(self.area,overlay.snapshot)
            overlay.setGeometry(self.area.viewport().rect());overlay.show();overlay.raise_()
        # Resist progressively near the limit while retaining direction, so
        # reversing a gesture unwinds the stretch instead of jumping.
        overlay.offset=scroll_pull_offset(overlay.offset,-distance)
        overlay.update();self.idle.start(SCROLL_BOUNCE_IDLE_MS)

    def release(self):
        self.idle.stop()
        if not self.overlay.isVisible():return
        self.start_offset=self.overlay.offset
        self.animation.stop();self.animation.setStartValue(0.);self.animation.setEndValue(1.);self.animation.start()

    def _frame(self,value):
        progress=max(0.,min(1.,float(value)))
        self.overlay.offset=self.start_offset*(1-self.ease.valueForProgress(progress))
        self.overlay.update()

    def stop(self):
        self.idle.stop();self.animation.stop();self.overlay.hide();self.overlay.snapshot=None;self.overlay.offset=0.

    def eventFilter(self,watched,event):
        if event.type() in (QEvent.Hide,QEvent.Resize,QEvent.MouseButtonPress,QEvent.KeyPress,QEvent.TouchBegin):self.stop()
        return False


def _bounce_at_edge(area,distance):
    bar=area.verticalScrollBar()
    existing=getattr(area,'_flickdock_boundary_bounce',None)
    if existing is not None and existing.overlay.isVisible() and existing.overlay.offset*distance>0:
        existing.kick(distance)
        if existing.overlay.offset*distance<=0:existing.stop()
        return True
    if (not _at_scroll_edge(bar,distance) or _parent_can_scroll(area,distance)
            or (bar.maximum()<=bar.minimum() and not getattr(area,'_flickdock_edge_bounce',False))):return False
    bounce=getattr(area,'_flickdock_boundary_bounce',None)
    if bounce is None:bounce=area._flickdock_boundary_bounce=ScrollBoundaryBounce(area)
    bounce.kick(distance)
    return True


def _stop_bounce(area):
    bounce=getattr(area,'_flickdock_boundary_bounce',None)
    if bounce is not None:bounce.stop()


def _release_precision_bounce(area):
    area._flickdock_trackpad_edge=0
    bounce=getattr(area,'_flickdock_boundary_bounce',None)
    if bounce is not None and bounce.animation.state()!=bounce.animation.Running:bounce.release()


def _precision_bounce(area,distance,phase):
    if sys.platform!='darwin' or phase==Qt.ScrollPhase.NoScrollPhase:
        return _bounce_at_edge(area,distance)
    if phase==Qt.ScrollPhase.ScrollBegin:area._flickdock_trackpad_edge=0
    direction=1 if distance>0 else -1
    locked=getattr(area,'_flickdock_trackpad_edge',0)
    if not _at_scroll_edge(area.verticalScrollBar(),distance):
        area._flickdock_trackpad_edge=0
        if locked:
            _stop_bounce(area)
            return False
    elif phase==Qt.ScrollPhase.ScrollMomentum:
        _release_precision_bounce(area)
        return False
    elif locked==direction:
        return True
    if not _bounce_at_edge(area,distance):return False
    bounce=getattr(area,'_flickdock_boundary_bounce',None)
    if bounce is not None and abs(bounce.overlay.offset)>=MAC_TRACKPAD_PULL_PX:
        bounce.release()
        area._flickdock_trackpad_edge=direction
    return True


class InertialWheelScroll(QObject):
    """Ease wheel notches and present precision device input at frame cadence."""
    def __init__(self,area):
        super().__init__(area);self.area=area;self.bar=area.verticalScrollBar();self.target=self.bar.value()
        if isinstance(area,QAbstractItemView):area.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        # Let Qt merge these scroll repaints with its normal backing
        # store update. A synchronous flush on every Windows pulse can wait
        # on DWM twice for a single visible scroll step.
        self.defer_paint=bool(area.property('deferWheelPaint'))
        self.motion=DisplayAnimation(self,defer_paint=self.defer_paint)
        self.motion.setDuration(WHEEL_SCROLL_DURATION_MS)
        self.motion.setEasingCurve(QEasingCurve.OutCubic)
        self.motion.valueChanged.connect(lambda value:self.bar.setValue(round(value)))
        self.precision=FramePulse(self,follow_refresh_rate=True,defer_paint=self.defer_paint)
        self.precision.timeout.connect(self._precision_frame)
        self._precision_delta=0.
        self._precision_deadline=0.
        self.bar.sliderPressed.connect(self.stop)
        area.installEventFilter(self);area.viewport().installEventFilter(self);self.bar.installEventFilter(self)

    def eventFilter(self,watched,event):
        if event.type() in (QEvent.Hide,QEvent.MouseButtonPress,QEvent.KeyPress,QEvent.TouchBegin):self.stop()
        return False

    def stop(self):
        self.motion.stop()
        self.precision.stop()
        self._precision_delta=0.

    def _commit_precision(self):
        delta=round(self._precision_delta)
        self._precision_delta-=delta
        if delta:self.bar.setValue(self.bar.value()+delta)

    def _precision_frame(self):
        self._commit_precision()
        if time.perf_counter()>=self._precision_deadline:
            self.precision.stop()

    def _precision_scroll(self,distance,phase):
        if phase==Qt.ScrollPhase.ScrollBegin:self._precision_delta=0.
        if not round(self._precision_delta):
            if phase==Qt.ScrollPhase.ScrollMomentum and _at_scroll_edge(self.bar,distance):
                _release_precision_bounce(self.area)
                return False
            if _precision_bounce(self.area,distance,phase):return True
            if _at_scroll_edge(self.bar,distance):return False
            _stop_bounce(self.area)
        if not motion_allowed() or not self.area.isVisible():
            self.stop()
            self.bar.setValue(self.bar.value()+round(distance))
            return True
        # Windows can deliver several packets before the next display frame.
        # Keep the signed distance, including subpixel angle contributions.
        value=self.bar.value()
        self._precision_delta=max(self.bar.minimum()-value,
                                  min(self.bar.maximum()-value,self._precision_delta+distance))
        # Keep the display clock paced across the burst. Re-starting it for
        # each packet re-arms its immediate first tick and defeats coalescing.
        self._precision_deadline=time.perf_counter()+PRECISION_SCROLL_IDLE_SECONDS
        if not self.precision.isActive():self.precision.start()
        return True

    def _wheel_curve(self,current,target,continuing):
        if not continuing:return QEasingCurve(QEasingCurve.OutCubic)
        animation=self.motion
        elapsed=animation.currentTime()
        duration=animation.duration()
        curve=animation.easingCurve()
        left=max(0,elapsed-1)
        right=min(duration,elapsed+1)
        progress=curve.valueForProgress(right/duration)-curve.valueForProgress(left/duration)
        velocity=progress*(animation.endValue()-animation.startValue())/(right-left)
        slope=max(0.,min(WHEEL_RETARGET_MAX_SLOPE,velocity*duration/(target-current)))
        easing=QEasingCurve(QEasingCurve.BezierSpline)
        easing.addCubicBezierSegment(QPointF(WHEEL_RETARGET_HANDLE,WHEEL_RETARGET_HANDLE*slope),
                                     QPointF(.62,1.),QPointF(1.,1.))
        return easing

    def wheel(self,event):
        if event.modifiers() & (Qt.ControlModifier|Qt.ShiftModifier):return False
        phase=event.phase()
        if phase==Qt.ScrollPhase.ScrollEnd:
            if self.precision.isActive():
                self._commit_precision()
                self.precision.stop()
            self._precision_delta=0.
            _release_precision_bounce(self.area)
            return False
        pixels=event.pixelDelta();angles=event.angleDelta()
        delta=pixels if not pixels.isNull() else angles
        if not delta.y() or abs(delta.x())>abs(delta.y()):return False
        before=getattr(self.area,'_flickdock_before_scroll',None)
        if callable(before):before()
        frame_precision=sys.platform=='win32' and self.defer_paint
        fine_angle=frame_precision and (angles.y()%WHEEL_NOTCH or
                                        event.device().type()==QInputDevice.DeviceType.TouchPad)
        if pixels.y() or phase!=Qt.ScrollPhase.NoScrollPhase or fine_angle:
            if self.motion.state()!=self.motion.Stopped:self.motion.stop()
            if frame_precision:
                distance=-pixels.y() if pixels.y() else self._angle_distance(angles.y())
                if not self._precision_scroll(distance,phase):return False
                event.accept();return True
            distance=-delta.y()
            if _precision_bounce(self.area,distance,phase):event.accept();return True
            if phase==Qt.ScrollPhase.ScrollMomentum and sys.platform=='darwin' and _at_scroll_edge(self.bar,distance):return False
            _stop_bounce(self.area);return False
        if self.precision.isActive():
            self._commit_precision()
            self.precision.stop()
        self._precision_delta=0.
        distance=self._angle_distance(angles.y())
        bounce=getattr(self.area,'_flickdock_boundary_bounce',None)
        if bounce is not None and bounce.overlay.isVisible() and bounce.overlay.offset*distance>0:
            _bounce_at_edge(self.area,distance);event.accept();return True
        current=self.bar.value();pending=self.target-current
        continuing=self.motion.state()==self.motion.Running and pending*distance>0
        base=self.target if continuing else current
        target=max(self.bar.minimum(),min(self.bar.maximum(),round(base+distance)))
        if target==current:
            self.motion.stop()
            if _bounce_at_edge(self.area,distance):event.accept();return True
            return False
        if continuing and target==self.target:
            event.accept();return True
        _stop_bounce(self.area)
        self.target=target
        if motion_allowed() and self.area.isVisible():
            easing=self._wheel_curve(current,target,continuing)
            immediate=current
            if not continuing:immediate+=WHEEL_IMMEDIATE_STEP if target>current else -WHEEL_IMMEDIATE_STEP
            self.motion.setEasingCurve(easing)
            self.motion.setStartValue(float(immediate));self.motion.setEndValue(float(target));self.motion.start()
        else:
            self.motion.stop();self.bar.setValue(target)
        event.accept();return True

    def _angle_distance(self,angle):
        return -angle/WHEEL_NOTCH*max(1,QApplication.wheelScrollLines())*self.bar.singleStep()


class _SmoothScrollRouter(QObject):
    """Attach wheel momentum lazily to each application's scroll viewport."""
    def eventFilter(self,watched,event):
        kind=event.type()
        if kind!=QEvent.Wheel or not isinstance(watched,QWidget):return False
        area=watched if isinstance(watched,QAbstractScrollArea) else watched.parentWidget()
        while area is not None and not isinstance(area,QAbstractScrollArea):area=area.parentWidget()
        if area is None or watched not in (area,area.viewport(),area.verticalScrollBar()):return False
        # The settings document has its own anchor-aware wheel controller.
        if area.objectName()=='settingsScroll':return False
        controller=getattr(area,'_flickdock_wheel_scroll',None)
        if controller is None:
            controller=area._flickdock_wheel_scroll=InertialWheelScroll(area)
        return controller.wheel(event)


def install_smooth_scrolling(app):
    if not getattr(app,'_flickdock_scroll_router',None):
        app._flickdock_scroll_router=_SmoothScrollRouter(app)
        app.installEventFilter(app._flickdock_scroll_router)


class _CategoryDelegate(QStyledItemDelegate):
    def paint(self,painter,option,index):
        owner=self.parent();c=owner._colors();rect=QRectF(option.rect).adjusted(2,0,-2,-4)
        pill_r=rect.height()/2.0
        painter.save();painter.setRenderHint(QPainter.Antialiasing);painter.setClipRect(option.rect)
        if option.state & QStyle.State_MouseOver:
            paint_rounded_surface(painter,rect,pill_r,QColor(c['rail_item_hover']))
        if owner._marker_rect.intersects(QRectF(option.rect)):
            marker=owner._marker_rect.adjusted(2,0,-2,0)
            painter.save();painter.setOpacity(owner._marker_opacity)
            paint_rounded_surface(painter,marker,marker.height()/2.0,QColor(c['rail_active']));painter.restore()
        point=rect.center()
        active=owner._marker_rect.contains(point) and owner._marker_opacity>.55
        painter.setPen(QColor(c['rail_active_ink'] if active else c['rail_item_ink']));painter.setFont(option.font)
        text=option.fontMetrics.elidedText(str(index.data() or ''),Qt.ElideRight,max(1,round(rect.width()-24)))
        painter.drawText(rect.adjusted(14,0,-10,0),Qt.AlignLeft|Qt.AlignVCenter,text);painter.restore()


class AnimatedCategoryList(QListWidget):
    """Settings sidebar marker with the same interruptible navigation motion."""
    def __init__(self,parent=None):
        super().__init__(parent);self._marker_rect=QRectF();self._marker_target=QRectF()
        self._marker_opacity=1.;self._marker_start_opacity=1.;self._marker_warp=False;self._marker_theme='light'
        self._marker_animation=DisplayAnimation(self);self._marker_animation.setDuration(190)
        self._marker_animation.valueChanged.connect(self._marker_frame)
        self.setItemDelegate(_CategoryDelegate(self));self.currentRowChanged.connect(self._move_marker)
        self.viewport().installEventFilter(self);self.verticalScrollBar().valueChanged.connect(lambda *_:self._sync_marker())

    def _colors(self):
        from native_ui_common import colors
        return colors(self._marker_theme)

    def set_selection_theme(self,theme):self._marker_theme=theme;self.viewport().update()

    def setCurrentRow(self,row,*args):
        super().setCurrentRow(row,*args);self._move_marker(row)

    def _target_for(self,row):
        item=self.item(row)
        return QRectF(self.visualItemRect(item)).adjusted(0,0,0,-4) if item is not None else QRectF()

    def _move_marker(self,row):
        target=self._target_for(row)
        if target.isEmpty() or target==self._marker_target:return
        self._marker_target=target;self._marker_animation.stop()
        if self._marker_rect.isEmpty() or not self.isVisible() or not motion_allowed():
            self._marker_rect=target;self._marker_opacity=1.;self.viewport().update();return
        self._marker_start_opacity=self._marker_opacity
        self._marker_warp=abs(target.center().y()-self._marker_rect.center().y())>max(72.,target.height()*2.2)
        self._marker_animation.setEasingCurve(QEasingCurve.InOutCubic if self._marker_warp else QEasingCurve.OutCubic)
        self._marker_animation.setStartValue(QRectF(self._marker_rect));self._marker_animation.setEndValue(target);self._marker_animation.start()

    def _marker_frame(self,value):
        if not isinstance(value,QRectF):return
        previous=self._marker_rect
        self._marker_rect=QRectF(value);t=min(1.,max(0.,self._marker_animation.currentTime()/max(1,self._marker_animation.duration())))
        smooth=lambda x:x*x*(3-2*x)
        if self._marker_warp:self._marker_opacity=self._marker_start_opacity*(1-smooth(t*2)) if t<.5 else smooth((t-.5)*2)
        else:self._marker_opacity=self._marker_start_opacity+(1-self._marker_start_opacity)*smooth(t)
        self.viewport().update(previous.united(value).toAlignedRect().adjusted(-1,-1,1,1))

    def _sync_marker(self):
        target=self._target_for(self.currentRow())
        if target.isEmpty():return
        self._marker_animation.stop();self._marker_rect=self._marker_target=target;self._marker_opacity=1.;self.viewport().update()

    def eventFilter(self,watched,event):
        if watched is self.viewport() and event.type() in (QEvent.Resize,QEvent.Show):QTimer.singleShot(0,self._sync_marker)
        return super().eventFilter(watched,event)

    def hideEvent(self,event):
        self._marker_animation.stop();self._marker_rect=QRectF(self._marker_target);self._marker_opacity=1.
        super().hideEvent(event)


class SettingsNavigation(QObject):
    def __init__(self, dialog):
        super().__init__(dialog)
        self.dialog = dialog
        self.bar = dialog.scroll.verticalScrollBar()
        self.anchor = None
        dialog.scroll.setProperty('deferWheelPaint', True)
        self.motion = DisplayAnimation(self, defer_paint=True)
        self.motion.setDuration(SETTINGS_ANCHOR_DURATION_MS)
        self.motion.setEasingCurve(QEasingCurve.OutCubic)
        self.motion.valueChanged.connect(lambda value: self.bar.setValue(round(value)))
        self.motion.finished.connect(self.track)
        self.wheel_scroll=InertialWheelScroll(dialog.scroll)
        dialog.scroll._flickdock_before_scroll=self._stop_anchor
        self.bar.valueChanged.connect(self.track)
        self.bar.sliderPressed.connect(self._interrupt)
        dialog.scroll.viewport().installEventFilter(self)
        dialog.scroll.installEventFilter(self)
        self.bar.installEventFilter(self)
        dialog.installEventFilter(self)

    def go(self, index, *, animate=True):
        if not 0 <= index < len(self.dialog.setting_categories):
            return
        self.wheel_scroll.stop()
        _stop_bounce(self.dialog.scroll)
        section = self.dialog.setting_categories[index][1][0]
        if self.dialog._body_fit_timer.isActive():
            self.dialog._body_fit_timer.stop();self.dialog._fit_settings_body()
        self.dialog.body_layout.activate()
        target = min(self.bar.maximum(), max(0, section.y() - ANCHOR_TOP_INSET_PX))
        if self.anchor==(index,target) and self.motion.state()==self.motion.Running:return
        self.motion.stop()
        self.anchor = (index,target)
        if animate and motion_allowed() and self.dialog.isVisible():
            self.motion.setStartValue(float(self.bar.value()))
            self.motion.setEndValue(float(target))
            self.motion.start()
        else:
            self.bar.setValue(target)
            self.track()

    def track(self, *_):
        value = self.bar.value()
        if self.anchor is not None:
            index,target=self.anchor
            if self.motion.state()==self.motion.Running or abs(value-target)<=1:
                if self.dialog.category_list.currentRow()!=index:
                    with QSignalBlocker(self.dialog.category_list):self.dialog.category_list.setCurrentRow(index)
                return
            self.anchor=None
        index = 0
        for number, (_, sections) in enumerate(self.dialog.setting_categories):
            if sections[0].y() <= value + TRACKING_INSET_PX:
                index = number
        if self.bar.maximum() and value >= self.bar.maximum():
            index = len(self.dialog.setting_categories) - 1
        if self.dialog.category_list.currentRow()!=index:
            with QSignalBlocker(self.dialog.category_list):self.dialog.category_list.setCurrentRow(index)

    def eventFilter(self, watched, event):
        if event.type()==QEvent.Wheel and watched in (self.dialog.scroll,self.dialog.scroll.viewport(),self.bar):
            return self._wheel(event)
        if event.type() in (QEvent.TouchBegin, QEvent.MouseButtonPress, QEvent.KeyPress, QEvent.Hide):
            self._interrupt()
        return False

    def _wheel(self,event):
        return self.wheel_scroll.wheel(event)

    def _stop_anchor(self):
        if self.motion.state()!=self.motion.Stopped:self.motion.stop()
        self.anchor=None

    def _interrupt(self):
        self._stop_anchor()
        self.wheel_scroll.stop()
        _stop_bounce(self.dialog.scroll)
