"""Short, interruptible item exits; no data ownership or native window resize."""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from functools import lru_cache

from PySide6.QtCore import QEvent, QEasingCurve, QObject, QPoint, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontInfo, QFontMetricsF, QPainter, QPainterPath, QPen, QPixmap, QRegion
from PySide6.QtWidgets import QWidget
from shiboken6 import isValid
from ui_transitions import CARD_REBOUND_SPRING, spring_progress


def _curve(kind):
    curve=QEasingCurve(QEasingCurve.Type.BezierSpline)
    if kind=='out':curve.addCubicBezierSegment(QPointF(.23,1),QPointF(.32,1),QPointF(1,1))
    else:curve.addCubicBezierSegment(QPointF(.77,0),QPointF(.175,1),QPointF(1,1))
    return curve


class _SharedItemsOverlay(QWidget):
    """Paint the shared files above the viewport without compositing its subtree."""
    def __init__(self,owner):
        super().__init__(owner.scroll)
        self.owner=owner
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.hide()

    def sync_geometry(self):
        self.setGeometry(self.owner.scroll.viewport().geometry())
        self.raise_()

    def paintEvent(self,event):
        trace=getattr(self.window(),'_flickdock_frame_trace',None)
        started=time.perf_counter() if trace is not None else None
        painter=QPainter(self)
        self.owner.draw_mode(painter)
        painter.end()
        if started is not None:trace.paint('frame',(time.perf_counter()-started)*1000)


class _Exits(QWidget):
    def __init__(self,owner):
        # Remain visible for the final item's exit after the empty state hides
        # its scroll area. This is a transparent, input-pass-through sibling.
        super().__init__(owner.scroll.parentWidget())
        self.owner=owner
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.hide()

    def paintEvent(self,event):
        painter=QPainter(self)
        now=time.perf_counter()
        for pixmap,position,started,alpha in self.owner.ghosts:
            progress=min(1,max(0,(now-started)/self.owner.duration))
            painter.setOpacity(alpha*(1-self.owner.fade.valueForProgress(progress)))
            painter.drawPixmap(position,pixmap)
        painter.end()


@dataclass(frozen=True)
class SharedText:
    rect: QRectF
    text: str
    font: QFont
    ink: QColor
    align: float=0.
    elide: Qt.TextElideMode=Qt.ElideRight
    _pixels: int=field(init=False,repr=False,compare=False)

    def __post_init__(self):
        pixels=self.font.pixelSize()
        object.__setattr__(self,'_pixels',pixels if pixels>0 else QFontInfo(self.font).pixelSize())

    def between(self,other,t,offset):
        pixels=max(1,round(_between(self._pixels,other._pixels,t)))
        font=other.font if other.font.pixelSize()==pixels else _transition_font(other.font,pixels)
        return SharedText(_rect_between(self.rect,other.rect,t).translated(offset),other.text if t>=.5 else self.text,
                          font,_ink_between(self.ink,other.ink,t),_between(self.align,other.align,t),
                          other.elide if t>=.5 else self.elide)

    def paint(self,painter,available):
        rect=self.rect.intersected(available)
        if not self.text or rect.isEmpty():return
        metrics=_transition_metrics(self.font)
        # Font advances are fractional. Flooring the box first can elide a
        # complete string even at its exact destination width.
        value,width=_transition_text(self.font,self.text,math.ceil(rect.width()),self.elide)
        if width>rect.width():
            value,width=_transition_text(self.font,self.text,math.floor(rect.width()),self.elide)
        left=rect.left()+(rect.width()-width)*self.align
        baseline=self.rect.center().y()+(metrics.ascent()-metrics.descent())/2
        painter.setFont(self.font);painter.setPen(self.ink)
        painter.drawText(QPointF(left,baseline),value)


@lru_cache(maxsize=96)
def _transition_font(base,pixels):
    font=QFont(base)
    font.setPixelSize(pixels)
    return font


@lru_cache(maxsize=96)
def _transition_metrics(font):
    return QFontMetricsF(font)


@lru_cache(maxsize=512)
def _transition_text(font,text,width,mode):
    metrics=_transition_metrics(font)
    natural_width=metrics.horizontalAdvance(text)
    if natural_width<=width:return text,natural_width
    elided=metrics.elidedText(text,mode,width)
    return elided,metrics.horizontalAdvance(elided)


@dataclass(frozen=True)
class FileSelection:
    rect: QRectF
    fill: QColor
    edge: QColor
    tick: QColor

    def between(self,other,t,offset=QPointF()):
        return FileSelection(_rect_between(self.rect,other.rect,t).translated(offset),_selection_ink(self.fill,other.fill,t),
                             _selection_ink(self.edge,other.edge,t),_selection_ink(self.tick,other.tick,t))

    def paint(self,painter):
        from native_ui_common import paint_rounded_surface
        rect=self.rect
        paint_rounded_surface(painter,rect,rect.width()/2,self.fill,self.edge)
        if self.tick.alpha():
            painter.setPen(QPen(self.tick,1.6,Qt.SolidLine,Qt.RoundCap,Qt.RoundJoin))
            def point(x,y):return rect.topLeft()+QPointF(x*rect.width(),y*rect.height())
            painter.drawPolyline([point(.27,.49),point(.41,.66),point(.73,.33)])


@dataclass(frozen=True)
class FilePose:
    bounds: QRectF
    thumbnail: QRectF
    badge: QRectF
    art: object
    status: str
    transfer: object
    title: SharedText
    summary: SharedText
    stamp: SharedText
    fill: QColor
    stroke: QColor
    radius: float
    selection: FileSelection
    decorations: tuple=()

    def between(self,other,shape,horizontal,vertical,width,height,details):
        bounds=_rect_between(self.bounds,other.bounds,shape)
        origin=QPointF(_between(self.bounds.x(),other.bounds.x(),horizontal),
                       _between(self.bounds.y(),other.bounds.y(),vertical))
        delta=origin-bounds.topLeft()
        bounds=QRectF(origin.x(),origin.y(),max(1.,_between(self.bounds.width(),other.bounds.width(),width)),
                      max(1.,_between(self.bounds.height(),other.bounds.height(),height)))
        art=self.art if self.art.width()>=other.art.width() else other.art
        title=self.title.between(other.title,shape,delta)
        summary=self.summary.between(other.summary,shape,delta)
        stamp=self.stamp.between(other.stamp,shape,delta)
        selection=self.selection.between(other.selection,shape,delta)
        return FilePose(bounds,_rect_between(self.thumbnail,other.thumbnail,shape).translated(delta),
                        _rect_between(self.badge,other.badge,shape).translated(delta),art,other.status,other.transfer,
                        title,summary,stamp,_ink_between(self.fill,other.fill,shape),
                        _ink_between(self.stroke,other.stroke,shape),_between(self.radius,other.radius,shape),selection,
                        _faded(self.decorations,1-min(1.,shape*4),origin-self.bounds.topLeft())+
                        _faded(other.decorations,details,origin-other.bounds.topLeft()))

    def paint(self,painter,opacity,dy):
        from native_ui_common import paint_rounded_surface
        from reference_widgets import draw_status
        painter.save();painter.setOpacity(opacity);painter.translate(0,dy)
        paint_rounded_surface(painter,self.bounds,self.radius,self.fill,self.stroke)
        clip=QPainterPath();clip.addRoundedRect(self.bounds,self.radius,self.radius)
        painter.setClipPath(clip,Qt.IntersectClip)
        painter.drawPixmap(self.thumbnail,self.art,QRectF(self.art.rect()))
        draw_status(painter,self.badge,self.status,self.transfer)
        available=self.bounds.adjusted(8,0,-8,0)
        for part in (self.title,self.summary,self.stamp):
            part.paint(painter,available)
        self.selection.paint(painter)
        for rect,pixmap,alpha in self.decorations:
            painter.setOpacity(opacity*alpha)
            painter.drawPixmap(rect,pixmap,QRectF(pixmap.rect()))
        painter.restore()


def _between(a,b,t):return a+(b-a)*t


def _rect_between(a,b,t):
    return QRectF(_between(a.x(),b.x(),t),_between(a.y(),b.y(),t),
                  max(0.,_between(a.width(),b.width(),t)),max(0.,_between(a.height(),b.height(),t)))


def _ink_between(a,b,t):
    if a==b:return a
    t=max(0.,min(1.,t))
    return QColor.fromRgbF(*(_between(x,y,t) for x,y in zip(a.getRgbF(),b.getRgbF())))


def _selection_ink(a,b,t):
    # Interpolate premultiplied color so Qt.transparent does not inject black
    # into the moving circle, border or tick as it fades in or out.
    if a==b:return a
    t=max(0.,min(1.,t))
    start,end=a.getRgbF(),b.getRgbF()
    alpha=_between(start[3],end[3],t)
    if not alpha:return QColor(Qt.transparent)
    channels=[max(0.,min(1.,_between(x*start[3],y*end[3],t)/alpha)) for x,y in zip(start[:3],end[:3])]
    return QColor.fromRgbF(*channels,alpha)


def _faded(parts,fraction,delta):
    return tuple((rect.translated(delta),pixmap,alpha*fraction) for rect,pixmap,alpha in parts if alpha*fraction>.01)


def control_decoration(widget,viewport):
    if not widget.isVisible():return ()
    ratio=widget.devicePixelRatioF()
    pixmap=QPixmap(round(widget.width()*ratio),round(widget.height()*ratio))
    pixmap.setDevicePixelRatio(ratio);pixmap.fill(Qt.transparent)
    widget.render(pixmap,QPoint(),QRegion(),QWidget.DrawChildren)
    return ((QRectF(widget.mapTo(viewport,QPoint()),widget.size()),pixmap,1.),)


class ItemTransitions(QObject):
    duration=.2
    MODE_DURATION=.64
    MODE_TILE_LIMIT=16
    settled=Signal()

    def __init__(self,scroll,body):
        super().__init__(body)
        self.scroll,self.body=scroll,body
        self.fade=_curve('out');self.move=_curve('move')
        self.ghosts=[];self.moves={};self.generation=0
        self.entry_started=None;self.entry_pending=False
        self.mode_from={};self.mode_to={};self.mode='view'
        self.layout_pending=False
        self.overlay=_Exits(self)
        self.shared_overlay=_SharedItemsOverlay(self)
        body.destroyed.connect(self.overlay.deleteLater)
        body.destroyed.connect(self.shared_overlay.deleteLater)
        from display_frames import FramePulse
        self.timer=FramePulse(self,follow_refresh_rate=True);self.timer.timeout.connect(self._tick)
        # The app-level wheel router can consume a wheel event before the
        # viewport filter sees it. Stop entrance effects before that first step.
        self.scroll._flickdock_before_scroll=self.finish
        # Scroll is an immediate user operation. Never drag old pixels along
        # with it, or animate to positions from a previous viewport size.
        scroll.verticalScrollBar().valueChanged.connect(self._scrolled)
        scroll.horizontalScrollBar().valueChanged.connect(self._scrolled)
        scroll.viewport().installEventFilter(self)
        scroll.verticalScrollBar().sliderPressed.connect(self.finish)
        scroll.horizontalScrollBar().sliderPressed.connect(self.finish)

    def eventFilter(self,watched,event):
        if event.type() in (QEvent.Wheel,QEvent.KeyPress,QEvent.TouchBegin):self.finish()
        elif event.type() in (QEvent.Resize,QEvent.Move) and not self.shared_overlay.isHidden():
            self.shared_overlay.sync_geometry()
        return super().eventFilter(watched,event)

    def _scrolled(self,*_):
        if not self.layout_pending and not self.entry_pending:self.finish()

    def capture(self,widgets):
        self.generation+=1
        self.layout_pending=True
        positions={ref:QPoint(widget.pos()) for ref,widget in widgets.items() if isValid(widget)}
        # A second edit starts at each row's CURRENT painted position.
        self._finish_entrances()
        self.moves.clear()
        return positions

    def _visible_tiles(self,widgets):
        viewport=self.scroll.viewport()
        tiles={}
        for ref,widget in widgets.items():
            if not isValid(widget) or not widget.isVisible():continue
            rect=QRectF(widget.rect().translated(widget.mapTo(viewport,QPoint())))
            if not rect.intersects(QRectF(viewport.rect())):continue
            tiles[ref]=widget.transition_pose(viewport)
            if len(tiles)>=self.MODE_TILE_LIMIT:break
        return tiles

    def capture_view_mode(self,widgets):
        if not self.mode_from:return self._visible_tiles(widgets)
        # Preserve the painted positions when the toggle is reversed mid-flight.
        return {ref:pose for ref,pose,opacity,_ in self._mode_frames() if opacity>=.5}

    def prepare_entrance(self,*,enabled,mode_source=None,mode='view'):
        from ui_transitions import motion_allowed
        if not enabled or not motion_allowed():return False
        self.mode_from=mode_source or {}
        self.mode_to={}
        self.mode=mode
        self.entry_pending=True;self.entry_started=None
        self.shared_overlay.sync_geometry()
        self.shared_overlay.show()
        return True

    def enter(self,widgets=None):
        if not self.entry_pending:return
        self.mode_to=self._visible_tiles(widgets or {})
        self.entry_pending=False;self.entry_started=time.perf_counter();self.timer.start()

    def _shared_motion(self):
        return bool(self.mode_from) and self.mode in ('view','sort')

    def _mode_frames(self):
        if self.entry_started is None:
            for ref,pose in self.mode_from.items():yield ref,pose,1.,0.
            return
        t=max(0.,time.perf_counter()-self.entry_started)
        if not self._shared_motion():
            fraction=self.fade.valueForProgress(min(1.,t/self.duration))
            for ref,pose in self.mode_to.items():
                yield ref,pose,.45+.55*fraction,4*(1-fraction)
            return
        def shape_at(delay):
            return max(0.,min(1.04,spring_progress(max(0.,t-delay),240,21)))
        def move_at(delay):
            return spring_progress(max(0.,t-delay),300,26)
        position=spring_progress(t,300,26)
        detail=max(0.,min(1.,spring_progress(max(0.,t-.16),260,28)))
        arrival=max(0.,min(1.,spring_progress(t,300,30)))
        sorting=self.mode=='sort'
        if sorting:
            shift=spring_progress(t,*CARD_REBOUND_SPRING)
        else:
            # A list-to-grid or grid-to-list frame is shared by all files.
            to_grid=(shape_at(.075),move_at(.02),move_at(.18),shape_at(0),shape_at(.145))
            to_list=(shape_at(.085),move_at(.15),move_at(0),shape_at(.17),shape_at(0))
        for ref in dict.fromkeys((*self.mode_from,*self.mode_to)):
            old=self.mode_from.get(ref);new=self.mode_to.get(ref)
            if old and new:
                if sorting:
                    detail=1. if old.bounds==new.bounds else arrival
                    yield ref,old.between(new,arrival,shift,shift,1.,1.,detail),1.,0.
                    continue
                # Move the compact footprint before widening long rows.
                # Collapsing list widths early leaves room for neighboring cards.
                easing=to_grid if new.bounds.width()<=old.bounds.width() else to_list
                yield ref,old.between(new,*easing,detail),1.,0.
            elif old:yield ref,old,1.-arrival,10*position
            elif new:yield ref,new,arrival,10*(1-position)

    def draw_mode(self,painter):
        from native_ui_common import qss_color
        import ui_theme
        painter.fillRect(self.scroll.viewport().rect(),qss_color(ui_theme.color('card')))
        painter.save()
        painter.setRenderHints(QPainter.Antialiasing|QPainter.SmoothPixmapTransform)
        for _,pose,opacity,offset in self._mode_frames():
            pose.paint(painter,opacity,offset)
        painter.restore()

    def _finish_entrances(self):
        self.entry_started=None;self.entry_pending=False
        self.mode_from={};self.mode_to={}
        if not self.shared_overlay.isHidden():self.shared_overlay.hide()

    def remove(self,widgets,*,enabled):
        from ui_transitions import motion_allowed
        enabled=enabled and motion_allowed()
        if not enabled:
            self.finish();return
        viewport=self.scroll.viewport()
        now=time.perf_counter()
        for widget in widgets:
            if not isValid(widget) or not widget.isVisible():continue
            position=widget.mapTo(viewport,QPoint())
            if not viewport.rect().intersects(widget.rect().translated(position)):continue
            self.ghosts.append((widget.grab(),position,now,1.0))
        if self.ghosts:
            self.overlay.setGeometry(viewport.rect().translated(viewport.mapTo(self.overlay.parentWidget(),QPoint())))
            self.overlay.show();self.overlay.raise_()
            self.timer.start()

    def reflow(self,widgets,positions,*,enabled):
        from ui_transitions import motion_allowed
        enabled=enabled and motion_allowed()
        generation=self.generation
        def begin():
            if not isValid(self) or generation!=self.generation:return
            self.layout_pending=False
            if not enabled:self.finish();return
            now=time.perf_counter()
            moved=0
            for ref,widget in widgets.items():
                if ref not in positions or not isValid(widget):continue
                origin=positions[ref];target=QPoint(widget.pos())
                if origin!=target:
                    widget.move(origin)
                    self.moves[ref]=(widget,origin,target,now)
                    moved+=1
            if moved:
                layout=self.body.layout()
                if layout is not None:layout.setEnabled(False)
                self.duration=.22
                self.timer.start()
            elif not self.ghosts:self.finish()
        QTimer.singleShot(0,self,begin)

    def _tick(self):
        now=time.perf_counter()
        if self.entry_started is not None:
            duration=self.MODE_DURATION if self._shared_motion() else self.duration
            progress=min(1,max(0,(now-self.entry_started)/duration))
            if progress>=1:self._finish_entrances()
            else:self.shared_overlay.update()
        for ref,(widget,origin,target,started) in tuple(self.moves.items()):
            if not isValid(widget):self.moves.pop(ref,None);continue
            progress=min(1,max(0,(now-started)/self.duration))
            fraction=self.move.valueForProgress(progress)
            widget.move(QPoint(round(origin.x()+(target.x()-origin.x())*fraction),
                               round(origin.y()+(target.y()-origin.y())*fraction)))
            if progress>=1:self.moves.pop(ref,None)
        self.ghosts=[ghost for ghost in self.ghosts if now-ghost[2]<self.duration]
        if self.ghosts:self.overlay.update()
        else:self.overlay.hide()
        if not self.moves and not self.ghosts and self.entry_started is None:
            layout=self.body.layout() if isValid(self.body) else None
            if layout is not None and not layout.isEnabled():layout.setEnabled(True)
            self.timer.stop();self.settled.emit()

    def finish(self,*_):
        self.generation+=1
        self.layout_pending=False
        running=self.timer.isActive() or self.entry_pending or self.entry_started is not None or bool(self.moves or self.ghosts)
        for widget,origin,target,started in self.moves.values():
            if isValid(widget):widget.move(target)
        layout=self.body.layout() if isValid(self.body) else None
        if layout is not None and not layout.isEnabled():layout.setEnabled(True)
        self.moves.clear();self.ghosts.clear();self._finish_entrances();self.timer.stop();self.overlay.hide()
        if running:self.settled.emit()
