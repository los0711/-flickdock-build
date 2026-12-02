"""Floating preview for opted-in translation of the foreground editor."""
from collections import OrderedDict
from dataclasses import replace
import logging
import sys
from time import monotonic

from PySide6.QtCore import QEasingCurve, QEvent, QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QFontMetrics, QPainter, QPainterPath, QPixmap, QRegion, QTextCharFormat, QTextCursor, QTextOption
from PySide6.QtWidgets import QApplication, QGraphicsOpacityEffect, QHBoxLayout, QLabel, QTextEdit, QVBoxLayout, QWidget

from display_frames import DisplayAnimation
from flickdock_motion import Spring
from live_translation_draft import LiveDraft
from live_translation_editor import EditorSelection, focused_editor, sample_pointer_position
from native_ui_common import RoundedScrollBar, colors, font_css_stack, paint_rounded_surface, qss_color, reduced_motion
from platform_native import (CocoaNonActivatingHost, keep_tool_visible_when_inactive,
                             native_input_available, mouse_buttons_mask)
from reference_widgets import PixelScrollTextEdit, ToolbarButton
from sync_files import DiskWork
from translation_alignment import SelectionAlignment
from translation_api import TranslationApi
from translation_document import text_to_editor_position
from translation_languages import TARGETS, content_language, quick_content_language
from translator_widgets import LanguageButton, LanguagePopup, TranslatorSurface, translator_action
from ui_transitions import CARD_REBOUND_SPRING
import ui_theme


LOG = logging.getLogger(__name__)
CARD_GAP = 10
CARD_WIDTH = 620
CARD_INITIAL_WIDTH = CARD_WIDTH // 2
CARD_FILL_OPACITY = .75
CARD_TRAVEL_MS = 155
CARD_OPEN_MS = 205
CARD_REFLOW_MS = 200
RESULT_FADE_MS = 155
RESULT_FADE_START = .60
CARD_CONTENT_REVEAL_START = .80
CARD_REBOUND_KEY = .94
CARD_REBOUND_PEAK_TIME = .72
CARD_REBOUND_FRACTION = .04
CARD_REBOUND_MAX_PX = 2
CARD_WIDTH_SAMPLE_CHARS = 256
CARD_TEXT_INSET = 34
CARD_MIN_HEIGHT = 38
CARD_MAX_HEIGHT = 116
FOOTER_HEIGHT = 42
EDITOR_TOOLBAR_HEIGHT = 64
EDITOR_TOOLBAR_SIDE_PADDING = 48


def fit_card(area, obstacle, size, preferred=None, *, gap=CARD_GAP):
    """Project the drag target onto a screen region with no editor overlap."""
    reserved = obstacle.adjusted(-gap, -gap, gap, gap).intersected(area)
    if reserved.isEmpty():
        return QRect()
    available = (
        QRect(area.left(), reserved.bottom() + 1, area.width(), area.bottom() - reserved.bottom()),
        QRect(area.left(), area.top(), area.width(), reserved.top() - area.top()),
        QRect(reserved.right() + 1, area.top(), area.right() - reserved.right(), area.height()),
        QRect(area.left(), area.top(), reserved.left() - area.left(), area.height()),
    )
    candidates = []
    for region in available:
        if region.width() < size.width() or region.height() < size.height():
            continue
        target = preferred or QPoint(obstacle.left(), obstacle.bottom() + gap + 1)
        point = QPoint(max(region.left(), min(target.x(), region.right() - size.width() + 1)),
                       max(region.top(), min(target.y(), region.bottom() - size.height() + 1)))
        candidates.append(((point - target).manhattanLength(), QRect(point, size)))
    return min(candidates, key=lambda item: item[0])[1] if candidates else QRect()


def _editor_geometry(bounds):
    rect = QRect(*bounds)
    screens = QApplication.screens()
    if sys.platform != 'win32':
        screen = QApplication.screenAt(rect.center())
        return rect, screen
    for screen in screens:
        logical = screen.geometry()
        scale = screen.devicePixelRatio()
        physical = QRect(logical.topLeft(), QSize(round(logical.width() * scale), round(logical.height() * scale)))
        if physical.contains(rect.center()):
            origin = logical.topLeft()
            result = QRect(origin + QPoint(round((rect.x() - origin.x()) / scale),
                                           round((rect.y() - origin.y()) / scale)),
                           QSize(round(rect.width() / scale), round(rect.height() / scale)))
            return result, screen
    return rect, None


def _rebound_rect(start, end):
    def edge(a, b):
        offset=(b-a)*CARD_REBOUND_FRACTION
        return b+max(-CARD_REBOUND_MAX_PX,min(CARD_REBOUND_MAX_PX,offset))

    return QRectF(QPointF(edge(start.left(),end.left()),edge(start.top(),end.top())),
                  QPointF(edge(start.right(),end.right()),edge(start.bottom(),end.bottom())))


def _card_rebound_curve():
    # The interpolated geometry reverses at the overshoot key. Arrive and
    # leave with zero velocity so the change of direction reads as one motion.
    curve = QEasingCurve(QEasingCurve.BezierSpline)
    curve.addCubicBezierSegment(QPointF(.20, .07), QPointF(.48, CARD_REBOUND_KEY),
                                QPointF(CARD_REBOUND_PEAK_TIME, CARD_REBOUND_KEY))
    curve.addCubicBezierSegment(QPointF(.82, CARD_REBOUND_KEY), QPointF(.91, 1.), QPointF(1., 1.))
    return curve


class _CardFlight(QWidget):
    """Move the entry block in a fixed, click-through window."""

    def __init__(self, card):
        super().__init__(card, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                         | Qt.WindowDoesNotAcceptFocus | Qt.WindowTransparentForInput)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        keep_tool_visible_when_inactive(self)
        self.surface = card.surface
        self.frame = QRectF()
        self.destination = QRectF()
        self.motion = DisplayAnimation(self, defer_paint=True)
        self.motion.setEasingCurve(_card_rebound_curve())
        self.motion.valueChanged.connect(self._move_block)

    def _move_block(self, frame):
        self.frame = frame
        self.update()

    def start(self, origin, destination, duration=CARD_TRAVEL_MS):
        self.destination = destination
        area=QRectF(self.parentWidget().anchor_area)
        peak=_rebound_rect(origin,destination)
        peak.moveLeft(max(area.left(),min(peak.left(),area.right()-peak.width())))
        peak.moveTop(max(area.top(),min(peak.top(),area.bottom()-peak.height())))
        canvas = origin.united(destination).united(peak).toAlignedRect().adjusted(-1, -1, 1, 1)
        self.setGeometry(canvas)
        dx,dy=-canvas.x(),-canvas.y()
        self.motion.setDuration(duration)
        self.motion.setStartValue(origin.translated(dx,dy))
        self.motion.setKeyValueAt(CARD_REBOUND_KEY,peak.translated(dx,dy))
        self.motion.setEndValue(destination.translated(dx,dy))
        self.show()
        self.motion.start()

    def retarget(self, destination):
        if destination != self.destination:
            origin = self.frame.translated(self.x(), self.y())
            remaining = self.motion.duration() - self.motion.currentTime()
            self.start(origin, destination, remaining)

    def stop(self):
        self.motion.stop()
        self.hide()

    def paintEvent(self, event):
        fill, stroke, radius = self.surface.surface_style()
        painter = QPainter(self)
        paint_rounded_surface(painter, self.frame, radius, qss_color(fill), qss_color(stroke))
        painter.end()


class _CardShape(QWidget):
    """Reveal a cached card without reflowing text or resizing the window each frame."""

    def __init__(self,parent):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.snapshot=None
        self.frame=QRectF()
        self.destination=QPoint()
        self.reveal_from=None
        self.hide()

    def paintEvent(self,event):
        if self.snapshot is None:return
        painter=QPainter(self)
        fill,stroke,radius=self.parentWidget().surface.surface_style()
        paint_rounded_surface(painter,self.frame,radius,qss_color(fill),qss_color(stroke))
        clip=QPainterPath()
        clip.addRoundedRect(self.frame,radius,radius)
        painter.setClipPath(clip)
        if self.reveal_from is not None:
            width=self.snapshot.deviceIndependentSize().width()
            reveal_start=self.reveal_from+(width-self.reveal_from)*CARD_CONTENT_REVEAL_START
            if width>reveal_start:
                painter.setOpacity(min(1.,max(0.,(self.frame.width()-reveal_start)/(width-reveal_start))))
        painter.drawPixmap(self.destination,self.snapshot)
        painter.end()


class LiveTranslationCard(QWidget):
    target_changed = Signal(str)
    insert_requested = Signal()
    sample_requested = Signal()
    arrived = Signal()

    def __init__(self, store, parent=None):
        flags = Qt.Tool | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus | Qt.WindowStaysOnTopHint
        super().__init__(parent, flags)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        if sys.platform == 'darwin':
            self.setAttribute(Qt.WA_MacAlwaysShowToolWindow)
        self._cocoa_card = sys.platform == 'darwin' and native_input_available()
        self._gap = 6 if self._cocoa_card else CARD_GAP
        self._hover_timer = QTimer(self, interval=24)
        self._hover_timer.timeout.connect(self._restore_hover)
        self.setObjectName('liveTranslationCard')
        self.resize(CARD_WIDTH, CARD_MIN_HEIGHT)
        self.setMinimumWidth(252)
        self.setAccessibleName('实时翻译')
        self.anchor_area = QRect()
        self.obstacle = QRect()
        self.anchor = QPoint()
        self.drag_offset = QPoint()
        self.goal = QRect()
        self._editor_rect = QRect()
        self._screen_frame = QRect()
        self._cocoa_host = None
        self.target = 'en'
        self.drag_origin = None
        self.deferred_hide = False
        self._measure_key = None
        self._body_height = 20
        self._base_height = CARD_MIN_HEIGHT
        self._base_width = CARD_INITIAL_WIDTH
        self._footer_open = False
        self._opening_shape = False
        self._flight = None
        self._picker_layout_pending = False
        self._last_bounds = None
        self.surface = TranslatorSurface(self, role='window_backdrop', radius=14, fill_opacity=CARD_FILL_OPACITY)
        self.content = QWidget(self.surface)
        body = QVBoxLayout(self.content)
        body.setContentsMargins(14, 8, 14, 9)
        body.setSpacing(3)
        self.handle = QLabel(self.content)
        self.handle.hide()
        self.handle.setCursor(Qt.SizeAllCursor)
        self.handle.installEventFilter(self)
        body.addWidget(self.handle)
        self.result = PixelScrollTextEdit(self.content)
        self.result.setVerticalScrollBar(RoundedScrollBar(Qt.Vertical, self.result))
        self.result.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.result.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.result.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.result.document().setDocumentMargin(0)
        self.result.setFrameShape(QTextEdit.NoFrame)
        self.result.setReadOnly(True)
        self.result.setMinimumHeight(18)
        self.result.setFocusPolicy(Qt.NoFocus)
        self.result.setTextInteractionFlags(Qt.NoTextInteraction)
        self._result_viewport = self.result.viewport()
        self._result_effect = QGraphicsOpacityEffect(self._result_viewport)
        self._result_effect.setEnabled(False)
        self._result_viewport.setGraphicsEffect(self._result_effect)
        self._result_motion = DisplayAnimation(self)
        self._result_motion.setDuration(RESULT_FADE_MS)
        self._result_motion.setEasingCurve(QEasingCurve.OutCubic)
        self._result_motion.setEndValue(1.)
        self._result_motion.valueChanged.connect(self._result_effect.setOpacity)
        self._result_motion.finished.connect(self._reset_result_motion)
        self._result_fade_pending = False
        self._result_viewport.setCursor(Qt.SizeAllCursor)
        self._result_viewport.installEventFilter(self)
        self.surface.installEventFilter(self)
        body.addWidget(self.result, 1)
        self.footer_clip = QWidget(self.surface)
        self.footer_clip.hide()
        self.footer = QWidget(self.footer_clip)
        footer = QHBoxLayout(self.footer)
        footer.setContentsMargins(14, 0, 14, 0)
        footer.setSpacing(6)
        self.language = LanguageButton(self.footer)
        self.language.setFocusPolicy(Qt.NoFocus)
        self.language.setAccessibleName('目标语言')
        footer.addWidget(self.language)
        self.sample = ToolbarButton('pipette-filled', self.footer)
        self.sample.setProperty('accentWhenActive', True)
        self.sample.setFocusPolicy(Qt.NoFocus)
        self.sample.setFixedSize(32, 32)
        self.sample.setCheckable(True)
        self.sample.setToolTip('从下一次划词识别目标语言')
        self.sample.setAccessibleName(self.sample.toolTip())
        footer.addWidget(self.sample)
        footer.addStretch(1)
        self.insert = translator_action('插入', 'return', self.footer, variant='primary')
        self.insert.setFixedHeight(32)
        self.insert.setFocusPolicy(Qt.NoFocus)
        footer.addWidget(self.insert)
        self.popup = LanguagePopup(store, None if self._cocoa_card else self)
        if self._cocoa_card:self.destroyed.connect(self.popup.deleteLater)
        self.popup.installEventFilter(self)
        self.popup.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        if self._cocoa_card:
            self.popup.setAttribute(Qt.WA_ShowWithoutActivating)
            self.popup.setAttribute(Qt.WA_MacAlwaysShowToolWindow)
        self.language.clicked.connect(self._choose_target)
        self.sample.clicked.connect(self.sample_requested)
        self.insert.clicked.connect(self.insert_requested)
        self.popup.selected.connect(self.target_changed)
        self.motion = Spring(self, {'y': 12., 'opacity': 0.}, self._frame)
        self.motion.settled.connect(self._settled)
        self.footer_motion = Spring(self, {'h': 0.}, self._layout_surface)
        self._shape_layer = _CardShape(self)
        self._shape_motion = DisplayAnimation(self)
        self._shape_motion.setEasingCurve(QEasingCurve.OutCubic)
        self._shape_motion.valueChanged.connect(self._shape_frame)
        self._shape_motion.finished.connect(self._finish_shape)
        self.theme = None
        self.set_target(self.target)
        self.refresh_theme()

    def refresh_theme(self):
        theme = ui_theme.current_theme()
        if theme == self.theme:
            return
        self.theme = theme
        palette = colors(theme)
        family = font_css_stack()
        self.surface.setProperty('uiTheme', theme)
        self.handle.setStyleSheet(f"color:{palette['secondary']};font:600 11px {family};")
        self.result.setStyleSheet(
            f"QTextEdit{{background:transparent;color:{palette['text']};border:0;font:400 13px {family};}}"
            "QScrollBar:vertical{width:6px;background:transparent;}"
            "QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{height:0;}"
            "QScrollBar::handle:vertical{min-height:18px;background:transparent;}"
        )
        self.surface.update()
        self.language.update()

    def set_target(self, code):
        self.target = code
        self.language.set_language(code)

    def set_result(self, text, *, translated):
        if text == self.result.toPlainText():
            return
        self._reset_result_motion()
        scroll = self.result.verticalScrollBar()
        position = scroll.value()
        self.result.setPlainText(text)
        scroll.setValue(position)
        if translated and self.isVisible() and not self._opening_shape and not reduced_motion():
            self._result_fade_pending = True
            self._result_effect.setOpacity(RESULT_FADE_START)
            self._result_effect.setEnabled(True)

    def _reset_result_motion(self):
        self._result_motion.stop()
        self._result_effect.setEnabled(False)
        self._result_fade_pending = False

    def _play_result_entrance(self):
        if self._result_fade_pending and self.surface.isVisible():
            self._result_fade_pending = False
            self._result_motion.setStartValue(self._result_effect.opacity())
            self._result_motion.start()

    def _card_height(self, width, text):
        room = max(1, width - CARD_TEXT_INSET)
        key = text, room, self.result.font().key()
        if key != self._measure_key:
            self._measure_key = key
            rect = QFontMetrics(self.result.font()).boundingRect(
                QRect(0, 0, room, 10000), Qt.TextWordWrap | Qt.TextWrapAnywhere, text)
            self._body_height = max(18, rect.height() + 4)
        status_height = 16 if not self.handle.isHidden() else 0
        return min(CARD_MAX_HEIGHT, max(CARD_MIN_HEIGHT, 17 + status_height + self._body_height))

    def set_bounds(self, bounds, source_text=''):
        self._last_bounds=(bounds,source_text)
        if self.popup.isVisible():
            self._picker_layout_pending = True
            return True
        editor, screen = _editor_geometry(bounds)
        if screen is None:
            self.withdraw(immediate=True)
            return False
        self._editor_rect = editor
        # UI accessibility often reports only the editable text rectangle.
        # Composer buttons can sit below it and extend past its right edge.
        obstacle = editor.adjusted(-EDITOR_TOOLBAR_SIDE_PADDING, 0,
                                   EDITOR_TOOLBAR_SIDE_PADDING, EDITOR_TOOLBAR_HEIGHT)
        self.obstacle = obstacle
        self.anchor = QPoint(editor.left(), obstacle.bottom() + self._gap + 1)
        self.anchor_area = screen.availableGeometry().adjusted(10, 10, -10, -10)
        width = min(CARD_WIDTH, self.anchor_area.width())
        result_text=self.result.toPlainText()
        ruler=QFontMetrics(self.result.font())
        lines=(source_text[:CARD_WIDTH_SAMPLE_CHARS]+'\n'+result_text[:CARD_WIDTH_SAMPLE_CHARS]).splitlines()
        wanted=max((ruler.horizontalAdvance(line) for line in lines),default=0)+CARD_TEXT_INSET
        previous=QRectF(self._shape_layer.frame if self._shape_motion.state()==self._shape_motion.Running
                        else self.surface.geometry())
        for candidate in dict.fromkeys((width, min(width, 430), 252)):
            if candidate < 252:
                continue
            card_width=min(candidate,max(CARD_INITIAL_WIDTH,wanted))
            sizing_text=result_text if len(result_text)>=len(source_text) else source_text
            base = self._card_height(card_width,sizing_text)
            size = QSize(candidate, CARD_MAX_HEIGHT + FOOTER_HEIGHT)
            preferred = self.anchor + self.drag_offset
            prefer_above = self.drag_offset.isNull() and editor.center().y() >= self.anchor_area.center().y()
            if prefer_above:
                preferred.setY(obstacle.top() - self._gap - size.height())
            goal = fit_card(self.anchor_area, obstacle, size, preferred, gap=self._gap)
            if goal.isEmpty() and base<CARD_MAX_HEIGHT:
                # A small screen can still fit a short result even when
                # there is no room to reserve the maximum expanded height.
                size.setHeight(base+FOOTER_HEIGHT)
                if prefer_above:
                    preferred.setY(obstacle.top()-self._gap-size.height())
                goal=fit_card(self.anchor_area,obstacle,size,preferred,gap=self._gap)
            if not goal.isEmpty():
                changed_size=(card_width,base)!=(self._base_width,self._base_height)
                self._base_width,self._base_height=card_width,base
                self.goal = goal
                if size != self.size():
                    self.resize(size)
                self._layout_surface(self.footer_motion.values)
                if self.is_arriving():
                    self._flight.retarget(self._opening_rect().translated(self.goal.x(),self.goal.y()))
                elif changed_size and self.isVisible() and not reduced_motion():
                    if self._opening_shape:
                        remaining=self._shape_motion.duration()-self._shape_motion.currentTime()
                        self._begin_shape(previous,remaining,reveal=True)
                    else:
                        self._begin_shape(previous,CARD_REFLOW_MS)
                return True
        self.withdraw(immediate=True)
        return False

    def _layout_surface(self, values):
        extent = max(0, min(FOOTER_HEIGHT, round(values['h'])))
        height = self._base_height + extent
        width=self._base_width
        self.content.setGeometry(0, 0, width, self._base_height)
        self.footer_clip.setGeometry(0, self._base_height, width, extent)
        self.footer.setGeometry(0, 4 + (FOOTER_HEIGHT - extent) // 5, width, 32)
        frame = QRect(0, self.height() - height if self._above_editor() else 0, width, height)
        if self.surface.geometry() != frame:
            self.surface.setGeometry(frame)
            # Keep the native host stable while the visible surface grows.
            self.setMask(QRegion(frame))
        self.footer_clip.setVisible(extent > 0)

    def _above_editor(self):
        return not self.goal.isEmpty() and self.goal.bottom()<self.obstacle.top()

    def _opening_rect(self):
        rect=self.surface.geometry()
        block=min(CARD_MIN_HEIGHT,rect.width(),rect.height())
        y=rect.bottom()-block+1 if self._above_editor() else rect.top()
        return QRectF(rect.left(),y,block,block)

    def is_arriving(self):
        return self._flight is not None and self._flight.motion.state()==DisplayAnimation.Running

    def _start_flight(self):
        destination=self._opening_rect().translated(self.goal.x(),self.goal.y())
        editor=QRectF(self._editor_rect)
        x=max(editor.left(),min(destination.x(),editor.right()-destination.width()))
        y=max(editor.top(),min(destination.y(),editor.bottom()-destination.height()))
        origin=QRectF(x,y,destination.width(),destination.height())
        if self._flight is None:
            self._flight=_CardFlight(self)
            self._flight.motion.finished.connect(self._arrive)
        self._flight.start(origin,destination)

    def _arrive(self):
        self._opening_shape=True
        self._begin_shape(self._opening_rect(),CARD_OPEN_MS,reveal=True)
        self._show_card()
        self.arrived.emit()
        self._flight.stop()

    def _shape_frame(self,frame):
        self._shape_layer.frame=frame
        self._shape_layer.update()

    def _begin_shape(self,start,duration,*,reveal=False):
        final=QRectF(self.surface.geometry())
        if start==final or final.isEmpty():
            self._finish_shape()
            return
        if self._result_motion.state()==DisplayAnimation.Running:
            self._result_motion.stop()
            self._result_fade_pending=True
        self._shape_motion.stop()
        layer=self._shape_layer
        self.content.layout().activate()
        if not self.footer_clip.isHidden():
            self.footer.layout().activate()
        scale=self.surface.devicePixelRatioF()
        layer.snapshot=QPixmap((self.surface.size()*scale))
        layer.snapshot.setDevicePixelRatio(scale)
        layer.snapshot.fill(Qt.transparent)
        self.content.render(layer.snapshot,self.content.pos(),QRegion(),QWidget.DrawChildren)
        if not self.footer_clip.isHidden():
            self.footer_clip.render(layer.snapshot,self.footer_clip.pos(),QRegion(),QWidget.DrawChildren)
        layer.destination=self.surface.pos()
        layer.reveal_from=CARD_MIN_HEIGHT if reveal else None
        layer.setGeometry(self.rect())
        self.surface.hide()
        layer.show();layer.raise_()
        # The mouse hit area settles once with the transition, not every frame.
        self.setMask(QRegion((start|final).toAlignedRect()))
        self._shape_motion.setDuration(duration)
        self._shape_motion.setStartValue(start)
        self._shape_motion.setEndValue(final)
        self._shape_motion.start()

    def _clear_shape(self):
        self._shape_motion.stop()
        self._shape_layer.hide()
        self._shape_layer.snapshot=None
        self.surface.show()
        self.setMask(QRegion(self.surface.geometry()))
        self._play_result_entrance()

    def _finish_shape(self):
        self._clear_shape()
        if self._opening_shape:
            self._opening_shape=False
            self._restore_hover()

    def _set_footer(self, expanded):
        if self._footer_open == expanded:
            return
        if expanded and self._shape_motion.state()==self._shape_motion.Running:
            self._opening_shape=False
            self._clear_shape()
        self._footer_open = expanded
        target = {'h': float(FOOTER_HEIGHT if expanded else 0)}
        if reduced_motion():
            self.footer_motion.jump(target)
        else:
            self.footer_motion.animate(target, response=.195, damping=.92)

    def enterEvent(self, event):
        super().enterEvent(event)
        if not self._opening_shape:
            self._set_footer(True)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        if self.drag_origin is None and not self.popup.isVisible():
            self._set_footer(False)

    def _restore_hover(self):
        if self.isVisible() and not self.deferred_hide and self.drag_origin is None and not self.popup.isVisible():
            inside=self.surface.geometry().contains(QCursor.pos()-self.screen_frame().topLeft())
            if self._cocoa_host is not None:self._cocoa_host.accept_pointer(inside)
            if not self._opening_shape:
                self._set_footer(inside)

    def present(self):
        appearing = self.deferred_hide or not self.isVisible()
        self.deferred_hide = False
        self.refresh_theme()
        if not self.isVisible():
            if self.is_arriving():
                return
            if not reduced_motion():
                self._start_flight()
                return
            self._show_card()
            if self._last_bounds is not None:
                self.set_bounds(*self._last_bounds)
        if appearing and self.motion.values['opacity']<1 and not reduced_motion():
            self.motion.animate_physical({'y': 0., 'opacity': 1.}, *CARD_REBOUND_SPRING)
        self._place(self.motion.values['y'])
        self._play_result_entrance()

    def _show_card(self):
        if self._cocoa_card and self._cocoa_host is None:
            self._cocoa_host = CocoaNonActivatingHost(self)
        self.motion.jump({'y': 0., 'opacity': 1.})
        self._place(0)
        self.show()
        if self._cocoa_host is not None:
            self._cocoa_host.show()
            self._hover_timer.start()
            self._restore_hover()
        else:
            self.raise_()

    def withdraw(self, *, immediate=False):
        if self.is_arriving():
            self._flight.stop()
        self.popup.hide()
        self._hover_timer.stop()
        self.drag_origin = None
        if not self.isVisible():
            return
        if immediate:
            self.motion.stop()
            self.hide()
            self._footer_open = False
            self.footer_motion.jump({'h': 0.})
        elif not self.deferred_hide:
            self.deferred_hide = True
            self.motion.animate_physical({'y': 8., 'opacity': 0.}, 280, 22)

    def _settled(self):
        if self.deferred_hide:
            self.hide()

    def closeEvent(self, event):
        if self._flight is not None:
            self._flight.stop()
        super().closeEvent(event)

    def hideEvent(self, event):
        self._hover_timer.stop()
        self._reset_result_motion()
        self._picker_layout_pending = False
        if self._shape_motion.state()==self._shape_motion.Running:
            self._clear_shape()
        self._opening_shape=False
        if self._cocoa_host is not None:self._cocoa_host.hide()
        super().hideEvent(event)

    def _frame(self, values):
        self._place(values['y'])
        alpha=max(0.,min(1.,values['opacity']))
        if self._cocoa_host is not None:self._cocoa_host.opacity(alpha)
        else:self.setWindowOpacity(alpha)

    def screen_frame(self):
        return QRect(self._screen_frame) if self._cocoa_host is not None else self.geometry()

    def screen_point(self, child, point):
        if self._cocoa_host is None:
            return child.mapToGlobal(point)
        return self.screen_frame().topLeft()+child.mapTo(self,point)

    def _place(self, offset):
        if self.goal.isEmpty():
            return
        above = self.goal.bottom() <= self.obstacle.top()
        requested = self.goal.topLeft() + QPoint(0, round(-offset if above else offset))
        # Keep the placement anchor across drag/focus updates and use the
        # unobstructed side picked for this editor.
        frame = fit_card(self.anchor_area, self.obstacle, self.size(), requested, gap=self._gap)
        if frame.isEmpty():return
        if self._cocoa_host is not None:
            self._screen_frame = frame
            self._cocoa_host.place(frame)
        elif self.pos() != frame.topLeft():
            self.move(frame.topLeft())

    def eventFilter(self, source, event):
        if source is getattr(self, 'popup', None) and event.type() == QEvent.Hide:
            QTimer.singleShot(0, self, self._resume_after_picker)
        if source is self.handle or source is self.surface or source is getattr(self, '_result_viewport', None):
            if event.type() == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
                self.drag_origin = event.globalPosition().toPoint() - self.screen_frame().topLeft()
                return True
            if self.drag_origin is not None and event.type() == QEvent.MouseMove:
                requested = event.globalPosition().toPoint() - self.drag_origin
                self.drag_offset = requested - self.anchor
                goal = fit_card(self.anchor_area, self.obstacle, self.size(), requested, gap=self._gap)
                if not goal.isEmpty():
                    self.goal = goal
                    self._layout_surface(self.footer_motion.values)
                    self._place(0)
                return True
            if event.type() == QEvent.MouseButtonRelease and self.drag_origin is not None:
                self.drag_origin = None
                self._restore_hover()
                return True
        return super().eventFilter(source, event)

    def _resume_after_picker(self):
        if self.popup.isVisible() or not self.isVisible() or self.deferred_hide:
            return
        if self._picker_layout_pending:
            self._picker_layout_pending = False
            if self.set_bounds(*self._last_bounds):
                self._place(self.motion.values['y'])
        self._restore_hover()

    def _choose_target(self):
        if self.popup.isVisible():
            self.popup.hide()
        else:
            self.popup.configure(self.target, allow_auto=False)
            for list_height in (222, 154, 104):
                self.popup.list.setFixedHeight(list_height)
                self.popup.adjustSize()
                anchor_rect = QRect(self.screen_point(self.language,QPoint()),self.language.size())
                x=anchor_rect.left()-8
                candidates=[]
                for y in (anchor_rect.top()-self.popup.height()-4,anchor_rect.bottom()+5):
                    preferred=QPoint(x,y)
                    frame=fit_card(self.anchor_area,self.obstacle,self.popup.size(),preferred,gap=self._gap)
                    if not frame.isEmpty() and not frame.intersects(anchor_rect):
                        candidates.append(((frame.topLeft()-preferred).manhattanLength(),frame))
                if candidates:
                    _,frame=min(candidates,key=lambda item:item[0])
                    self.popup.popup_below(self.language, position=frame.topLeft(), passive_parent=self._cocoa_host,
                                           anchor_rect=anchor_rect, inline_motion=True)
                    self.popup.search.setFocus()
                    break

    def highlight(self, _side, ranges, context, _status):
        selections = []
        text = self.result.toPlainText()
        palette = colors(ui_theme.current_theme())
        for spans, opacity in ((context, 46), (ranges, 94)):
            for begin, end in spans:
                cursor = self.result.textCursor()
                cursor.setPosition(text_to_editor_position(text, min(begin, len(text))))
                cursor.setPosition(text_to_editor_position(text, min(end, len(text))), QTextCursor.KeepAnchor)
                fill = QColor(palette['action'])
                fill.setAlpha(opacity)
                formatting = QTextCharFormat()
                formatting.setBackground(fill)
                item = QTextEdit.ExtraSelection()
                item.cursor, item.format = cursor, formatting
                selections.append(item)
        self.result.setExtraSelections(selections)
        focus = ranges or context
        if focus:
            self.reveal(focus[0][0])

    def reveal(self, offset):
        if self.result.verticalScrollBar().maximum() <= 0:
            return
        text = self.result.toPlainText()
        cursor = self.result.textCursor()
        cursor.setPosition(text_to_editor_position(text, max(0, min(offset, len(text)))))
        self.result.setTextCursor(cursor)
        self.result.ensureCursorVisible()


class LiveEditorTranslation(QObject):
    stopped = Signal()
    POLL_MS = 55
    IDLE_POLL_MS = 140
    STABLE_OBSERVATIONS = 4
    SAMPLE_POLL_MS = 24
    SAMPLE_RESULT_SECONDS = 1.2
    PROBE_TIMEOUT_MS = 850
    RETAINED_EDITORS = 6

    def __init__(self, transport, store, parent=None, *, probe=focused_editor, rules=dict):
        super().__init__(parent)
        self.probe = probe
        self.rules = rules
        self.card = LiveTranslationCard(store)
        self.draft = LiveDraft(TranslationApi(transport, self, interactive=True), self)
        self.alignment = SelectionAlignment(self.draft.document, TranslationApi(transport, self), self,
                                            document_api=TranslationApi(transport, self))
        self.alignment.presentation.connect(self.card.highlight)
        self.draft.changed.connect(self._render)
        self.card.target_changed.connect(self._choose_language)
        self.card.sample_requested.connect(self._toggle_sample)
        self.card.insert_requested.connect(self._insert)
        self.card.arrived.connect(self._apply_current_selection)
        # A cancelled native focus read may still be waiting on another app.
        # Keep one slot for explicit insertion or language detection.
        self.pool = QThreadPool(self, maxThreadCount=2)
        self.poll = QTimer(self, interval=self.POLL_MS)
        self.poll.timeout.connect(self._poll)
        self._stable_observations = 0
        self._probe_timeout = QTimer(self, singleShot=True, interval=self.PROBE_TIMEOUT_MS)
        self._probe_timeout.timeout.connect(self._probe_expired)
        self.editor = None
        self.retained = OrderedDict()
        self.job = None
        self.insertion = None
        self._applied_selection = None
        self._edit_anchor = 0
        self._language_focus_grace = 0.
        self._sample_active = False
        self._sample_pressed = False
        self._sample_until = 0.
        self._sample_point = None
        self._sample_gesture = 0
        self._sample_watch = 0
        self._sample_message = ''
        self._sample_feedback = QTimer(self, singleShot=True, interval=1700)
        self._sample_feedback.timeout.connect(lambda: self._sample_status(''))
        self._manual_language = False
        self._default_target = 'en'
        self._submitting = False
        self._running = False

    @property
    def running(self):
        return self._running

    def start(self, target):
        if self._running:
            return
        self._running = True
        self._default_target = target
        self._manual_language = False
        self.draft.set_target(target)
        self.card.set_target(target)
        self.poll.start()
        self._poll()

    def stop(self):
        if not self._running:
            return
        self._running = False
        self.poll.stop()
        self._discard_probe()
        if self.insertion is not None:
            self.insertion.cancel.set()
        self.editor = None
        self.retained.clear()
        self._language_focus_grace = 0.
        self._submitting = False
        self._cancel_sample()
        self._sample_feedback.stop()
        self._sample_message = ''
        self.draft.reset()
        self.alignment.prepare('', '')
        self.alignment.cancel()
        self.card.withdraw(immediate=True)
        self.stopped.emit()

    def _discard_probe(self):
        self._probe_timeout.stop()
        job,self.job=self.job,None
        if job is not None:
            job.cancel.set()

    def _probe_expired(self):
        LOG.debug('Focused translation probe exceeded its deadline')
        self._discard_probe()

    def _track_probe_activity(self,changed):
        if changed:
            self._stable_observations=0
        elif self._stable_observations<self.STABLE_OBSERVATIONS:
            self._stable_observations+=1
        interval=self.IDLE_POLL_MS if self._stable_observations>=self.STABLE_OBSERVATIONS else self.POLL_MS
        if self.poll.interval()!=interval:self.poll.setInterval(interval)

    def _poll(self):
        sampling = self._sample_active
        checking_empty = False
        if sampling:
            if mouse_buttons_mask() & 1:
                if not self._sample_pressed or self._sample_until:
                    self._sample_gesture += 1
                    self._sample_pressed = True
                    self._sample_until = 0.
                    self._sample_point = None
                    self._discard_probe()
                return
            if self._sample_pressed:
                now = monotonic()
                if not self._sample_until:
                    self._sample_point = sample_pointer_position()
                    self._sample_until = now + self.SAMPLE_RESULT_SECONDS
                elif now >= self._sample_until and self.job is None:
                    self._sample_pressed = False
                    self._sample_until = 0.
                    self._sample_point = None
                    self._sample_status('没有读到选区，请再划一次')
                    return
            else:
                self._sample_watch = (self._sample_watch + 1) % 4
                if self._sample_watch:
                    return
                sampling = False
                checking_empty = True
        if self.job is not None or self._submitting or self.card.popup.isVisible():
            return
        point = self._sample_point or True
        gesture = self._sample_gesture
        job = DiskWork(lambda cancel: self.probe(cancel, sample=True, at_pointer=point) if sampling else self.probe(cancel))
        job.signals.done.connect(
            lambda value, error: self._observed(value, error, sampling, checking_empty, job=job, gesture=gesture),
            Qt.QueuedConnection)
        # A timed-out native call can still be returning on its worker. Keep
        # at most the existing two in flight and never queue stale snapshots.
        if self.pool.tryStart(job):
            self.job = job
            self._probe_timeout.start()

    def _observed(self, value, error, sampling, checking_empty=False, *, job, gesture):
        if job is not self.job:
            return
        self.job = None
        self._probe_timeout.stop()
        if job.cancel.is_set() or not self._running or self.card.popup.isVisible():
            return
        if error is not None:
            LOG.debug('Focused translation probe failed: %s', type(error).__name__)
            value = None
        if checking_empty:
            if (self._sample_active and value is not None and self.editor is not None
                    and value.identity == self.editor.identity and not value.text.strip()):
                self.editor = value
                self._cancel_sample()
                self.draft.edit('')
            return
        if sampling:
            if self._sample_active and gesture == self._sample_gesture:
                self._observed_sample(value)
            return
        lost_editor = self.editor is not None and (value is None or value.identity != self.editor.identity)
        if lost_editor and self._language_focus_grace:
            now = monotonic()
            if self.draft.loading:
                self._language_focus_grace = now + 1.25
            if now < self._language_focus_grace:
                return
        previous, self.editor = self.editor, value
        self._track_probe_activity(value!=previous)
        if value is None and previous is None:
            return
        if value is None or previous is None or value.identity != previous.identity:
            self._change_editor(previous, value)
            return
        if value == previous:
            if self.card.isVisible() or self.card.is_arriving():
                self.card.refresh_theme()
                self._apply_observed_selection(value)
                return
            if not value.text.strip():
                return
        if value.text != previous.text:
            self._language_focus_grace = 0.
            self._applied_selection = None
            self.alignment.cancel()
            self._edit_anchor = self._last_edit_position(previous.text, value.text)
            submitted_boundary = (bool(value.text) and value.text.startswith(previous.text)
                                  and value.text[-1] in '。！？!?;；\n.')
            self._queue_draft(value.text, immediate=submitted_boundary)
        self._render()

    def _queue_draft(self, text, *, immediate=False):
        if not self._manual_language and text.strip():
            source = quick_content_language(text)
            target = self.rules().get(source, self._default_target)
            if target in TARGETS and target != self.draft.target:
                self.card.set_target(target)
                self.draft.set_target(target, source=text)
                return
        self.draft.edit(text, immediate=immediate)

    @staticmethod
    def _last_edit_position(before, after):
        # Native providers may expose the text without exposing the caret.
        # The unchanged suffix anchors a mid-document edit without jumping
        # to the end of the whole translation.
        prefix = 0
        for old, new in zip(before, after):
            if old != new:
                break
            prefix += 1
        suffix = 0
        limit = min(len(before), len(after)) - prefix
        while suffix < limit and before[-suffix - 1] == after[-suffix - 1]:
            suffix += 1
        return len(after) - suffix

    def _change_editor(self, previous, value):
        self._applied_selection = None
        self._edit_anchor = len(value.text) if value is not None else 0
        self._language_focus_grace = 0.
        if value is not None and (previous is None or previous.identity != value.identity):
            self.card.drag_offset = QPoint()
        self._cancel_sample()
        self.alignment.cancel()
        if previous is not None and previous.text.strip() and (self.draft.document.target or self._manual_language):
            self.retained.pop(previous.identity, None)
            self.retained[previous.identity] = (
                self.draft.document, self.draft.target, self.draft.result_target, self._manual_language)
            if len(self.retained) > self.RETAINED_EDITORS:
                self.retained.popitem(last=False)
        cached = self.retained.pop(value.identity, None) if value is not None else None
        if cached is not None and value.text.strip():
            document, target, result_target, self._manual_language = cached
            self.card.set_target(target)
            self.draft.restore(document, target, result_target, value.text)
        else:
            self.draft.reset()
            if value is not None and value.text.strip():
                source = quick_content_language(value.text)
                target = (self.draft.target if self._manual_language
                          else self.rules().get(source, self._default_target))
                if source is not None and source != target:
                    self._queue_draft(value.text, immediate=True)

    def _toggle_sample(self):
        if self.card.sample.isChecked() and self.editor is not None:
            self._sample_active = True
            self._discard_probe()
            self._sample_feedback.stop()
            self.poll.setInterval(self.SAMPLE_POLL_MS)
            self.card.insert.setEnabled(False)
            self._render()
        else:
            self._cancel_sample()
            self._render()

    def _observed_sample(self, value):
        if not mouse_buttons_mask() & 1 and isinstance(value, EditorSelection) and value.text.strip():
            self._sample_language(value.text)

    def _sample_status(self, text):
        self._sample_message = text
        self._render()

    def _cancel_sample(self):
        self._sample_active = False
        self._sample_pressed = False
        self._sample_until = 0.
        self._sample_point = None
        self._sample_watch = 0
        self._sample_gesture += 1
        self._sample_message = ''
        self._track_probe_activity(True)
        self.card.sample.setChecked(False)

    def _sample_language(self, text):
        self._cancel_sample()
        if not text.strip():
            return
        self._submitting = True
        job = DiskWork(lambda cancel: None if cancel.is_set() else content_language(text))
        self.insertion = job

        def detected(code, error):
            if self.insertion is not job:
                return
            self.insertion = None
            self._submitting = False
            if self._running and not job.cancel.is_set():
                if error is None and code in TARGETS:
                    self._choose_language(code)
                else:
                    self._sample_status('未识别选中文字的语言')
                    self._sample_feedback.start()

        job.signals.done.connect(detected, Qt.QueuedConnection)
        if not self.pool.tryStart(job):
            self.insertion = None
            self._submitting = False
            self._sample_status('正在等待系统读取，请稍后再划词')
            self._sample_feedback.start()

    def _choose_language(self, code):
        self._manual_language = True
        self._cancel_sample()
        self._applied_selection = None
        self._language_focus_grace = monotonic() + 1.25
        self.alignment.cancel()
        self.card.result.setExtraSelections([])
        self.card.set_target(code)
        self.draft.set_target(code)
        self._render()

    def _render(self):
        observed = self.editor
        if not self._running or observed is None or not observed.text.strip() or not self.draft.text.strip():
            self.alignment.prepare('', '')
            self.card.withdraw(immediate=True)
            return
        self.alignment.document = self.draft.document
        language = quick_content_language(observed.text) or 'auto'
        self.alignment.prepare(observed.text, self.draft.result, language, self.draft.target)
        text = self.draft.result or self.draft.error
        self.card.set_result(text, translated=bool(self.draft.result))
        if self.card.handle.text() != self._sample_message:
            self.card.handle.setText(self._sample_message)
        self.card.handle.setVisible(bool(self._sample_message))
        if not self.card.set_bounds(observed.bounds,observed.text):
            return
        self.card.insert.setEnabled(
            self.draft.ready and self.draft.text == observed.text and not self._submitting and not self._sample_active)
        self.card.present()
        self._apply_observed_selection(observed)

    def _apply_current_selection(self):
        if self.editor is not None:
            self._apply_observed_selection(self.editor)

    def _apply_observed_selection(self, observed):
        if not self.card.isVisible():
            return
        selection = observed.selection or (self._edit_anchor, self._edit_anchor)
        aligns_visible_text = selection[0] != selection[1] and self.draft.result_target == self.draft.target
        if (self.draft.ready or aligns_visible_text) and not mouse_buttons_mask() & 1:
            key = selection, observed.text, self.draft.result
            if key != self._applied_selection:
                self._applied_selection = key
                begin, end = selection
                document = self.draft.document
                self.alignment.document = document
                self.alignment.select('source', begin, end, observed.text, self.draft.result)
                if begin == end:
                    self._follow_caret(document, end)

    def _follow_caret(self, document, offset):
        if document.source == document.target:
            self.card.reveal(offset)
            return
        for start, end, target_start, target_end in document.spans:
            if offset <= end:
                self.card.reveal(target_end if offset > start else target_start)
                return
        self.card.reveal(len(document.target))

    def _insert(self):
        if (not self.draft.ready or self.editor is None or self.draft.text != self.editor.text
                or self._submitting or self._sample_active):
            return
        self._discard_probe()
        self._submitting = True
        expected, text = self.editor, self.draft.result
        job = DiskWork(lambda cancel: self.probe(cancel, expected=expected, insertion=text))
        self.insertion = job

        def inserted(ok, error):
            if self.insertion is not job:
                return
            self.insertion = None
            self._submitting = False
            if not self._running or job.cancel.is_set():
                return
            if ok:
                self.editor = replace(expected, text=text)
                self.draft.reset()
            else:
                from clipboard_history_native import MacPasteResult
                message = ok.value if isinstance(ok, MacPasteResult) else '无法替换，请回到原输入框'
                self._sample_status(message)
                self._sample_feedback.start()
                if error is not None:
                    LOG.debug('Live translation insertion failed: %s', type(error).__name__)

        job.signals.done.connect(inserted, Qt.QueuedConnection)
        if not self.pool.tryStart(job):
            self.insertion = None
            self._submitting = False
            self._sample_status('正在等待系统读取，请稍后再插入')
            self._sample_feedback.start()
